"""Durable, host-side research campaign orchestration (no direct model calls)."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import threading
import time

from .agent_planner import is_transient_planner_error
from .functional_validation import normalize_allowed_paths
from .repository_workspace import resolve_repository_workspace
from .remote_jobs import JOB_ID, REQUEST_FIELDS, _atomic_json, _relative
from .run_store import TaskStoreError

ENV_CAMPAIGN = "REVERSE_AGENT_RESEARCH_CAMPAIGN"
OWNER_WINDOW_MODE = "OWNER_WINDOW"  # control_store.OWNER_WINDOW_MODE
ADMIT_RETRY_SECONDS = 300
LOG = logging.getLogger(__name__)
FINAL = {"STOPPED", "COMPLETED", "EXPIRED", "PAUSED_FAILING"}
ROUND_FINAL = {"DONE", "FAILED", "INTERRUPTED"}
BLOCKED_TASK_STATES = {"FAILED", "BLOCKED", "CANCELLED"}
INTEGRABLE_TASK_STATES = {"READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE"}
RESULTS_ATTRIBUTES = b"* -text\n"  # imported evidence is never end-of-line converted
COMMIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "Nerelan research",
    "GIT_COMMITTER_NAME": "Nerelan research",
    "GIT_AUTHOR_EMAIL": "research@nerelan.invalid",
    "GIT_COMMITTER_EMAIL": "research@nerelan.invalid",
}


def load_campaign(path):
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,100}", config["campaign_id"]):
        raise ValueError("invalid campaign_id")
    zero_allowed = {"max_rounds", "max_hours", "max_consecutive_failed_rounds"}
    for name, default in (("max_rounds", 12), ("max_hours", 72),
                          ("max_consecutive_failed_rounds", 2), ("poll_seconds", 30),
                          ("max_job_wait_hours", 24), ("max_resume_wait_minutes", 60)):
        value = config.setdefault(name, default)
        in_range = (0 <= value < float("inf")) if name in zero_allowed else (0 < value < float("inf"))
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not in_range:
            raise ValueError(name + (" must be non-negative and finite" if name in zero_allowed else " must be positive and finite"))
        if name in {"max_rounds", "max_consecutive_failed_rounds"} and type(value) is not int:
            raise ValueError(name + " must be an integer")
    for name in ("objective", "repository", "state_dir", "executor_kind"):
        if not isinstance(config.get(name), str) or not config[name].strip():
            raise ValueError(name + " required")
    # "" pins nothing: each task is routed over the host's whole model pool.
    if not isinstance(config.setdefault("binding_ref", ""), str):
        raise ValueError("binding_ref must be a string")
    if type(config.get("push", False)) is not bool:
        raise ValueError("push must be boolean")
    if type(config.setdefault("freeze_local_source", False)) is not bool:
        raise ValueError("freeze_local_source must be boolean")
    if config["freeze_local_source"] and config.get("push", False):
        raise ValueError("frozen local research source requires push=false")
    if type(config.setdefault("allow_campaign_done", True)) is not bool:
        raise ValueError("allow_campaign_done must be boolean")
    brief = config.setdefault("round_brief", None)
    if brief is not None and not isinstance(brief, str):
        raise ValueError("round_brief must be a string or null")
    for name, default in (("stop_file", "CAMPAIGN_DONE.md"), ("log_file", "RESEARCH_LOG.md")):
        value = config.setdefault(name, default)
        if value is not None and value != "":
            try:
                _relative(value)
            except ValueError as exc:
                raise ValueError(f"{name}: {exc}") from exc
    if type(config.setdefault("require_write_scope", False)) is not bool:
        raise ValueError("require_write_scope must be boolean")
    return config


class ResearchLoop:
    """One tick advances one durable phase; external work is always reconciled first.

    Only one host may own a campaign. The OS lock also excludes manual/test ticks
    from a second instance; it is released automatically after process death.
    """

    def __init__(self, campaign, *, goal_service, planner, broker_root=None, remote_profile=None,
                 repo_dir=None, clock=time.time, admit=None):
        self.config = load_campaign(campaign)
        # Owner continuous runs launch only Goals admitted into them (#1939); the
        # host supplies admit(goal_id, window_id), also binding expected_revision
        # when the campaign checks the plan's write scope.
        self.admit = admit
        self.repo = resolve_repository_workspace(
            self.config["repository"], source_dir=repo_dir).repo_dir
        self.goals, self.planner, self.clock = goal_service, planner, clock
        self.allowed_root = remote_profile.allowed_root if remote_profile is not None else "wjc"
        self.broker_root = Path(broker_root) if broker_root is not None else None
        self.root = Path(self.config["state_dir"]) / self.config["campaign_id"]
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "state.json"
        self._stop = threading.Event()
        self._thread = None
        self._mutex = threading.Lock()

    def _git(self, *args, check=True, env=None):
        result = subprocess.run(["git", "-C", str(self.repo), *args],
                                capture_output=True, text=True, encoding="utf-8", errors="replace",
                                check=False, stdin=subprocess.DEVNULL, timeout=120, env=env)
        if check and result.returncode:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        return result

    def _commit_env(self, extra=None):
        env = dict(os.environ, **COMMIT_IDENTITY, GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull)
        if extra:
            env.update(extra)
        return env

    def _save(self, record, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_json(path, record)

    @staticmethod
    def _task_outcomes(record):
        """Report the frozen task statuses, refined only by recorded merge evidence."""
        outcomes = {}
        for task in record["tasks"]:
            task_id = task["task_id"]
            outcome = task["status"]
            merge = record["integrations"].get(task_id)
            if merge is not None:
                if "error" in merge:
                    outcome = "INTEGRATION_FAILED"
                else:
                    outcome = "INTEGRATED" if merge["integrated"] else "UNCHANGED"
            outcomes[task.get("plan_task_id") or task_id] = outcome
        return outcomes

    @staticmethod
    def _task_detail(record):
        outcomes = record.get("task_outcomes", {})
        return "; tasks " + ", ".join(f"{key}={outcomes[key]}" for key in sorted(outcomes)) if outcomes else ""

    def _event(self, record, state, detail, path):
        if "tasks" in record and (state in {"GOAL_DONE", "INTEGRATED"} or state in ROUND_FINAL):
            record["task_outcomes"] = self._task_outcomes(record)
            detail += self._task_detail(record)
        record["state"] = state
        record.setdefault("history", []).append(
            {"state": state, "at": self.clock(), "detail": detail})
        self._save(record, path)

    def _record_stopped_round(self, campaign, stop):
        # The goal itself is left to its window, never cancelled here; record
        # that the bound was hit while it was still in flight.
        path = self.root / "rounds" / f"{campaign['round']}.json"
        if not path.exists():
            return
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["state"] in ROUND_FINAL:
            return
        goal_id = record.get("goal_id")
        running = goal_id and self.goals.timeline_snapshot(goal_id)["status"] in {
            "DRAFT", "PLANNED", "APPROVED", "RUNNING"}
        detail = f"campaign {stop.lower()} while goal still running" if running else f"campaign {stop.lower()}"
        record.setdefault("history", []).append(
            {"state": record["state"], "at": self.clock(), "detail": detail})
        self._save(record, path)

    @staticmethod
    def _model_wait(reason, decision):
        causes = sorted({str(row.get("cause") or row.get("filter"))
                         for row in decision.get("excluded_candidates", ()) if isinstance(row, dict)})
        due = [row.get("retry_at") for row in (decision, *decision.get("excluded_candidates", ()))
               if isinstance(row, dict)]
        due = [value for value in due if type(value) in (int, float) and 0 < value < 1e11]
        when = time.strftime("; earliest retry %Y-%m-%dT%H:%MZ", time.gmtime(min(due))) if due else ""
        return f"waiting for a model: {reason} ({', '.join(causes) or 'no candidates'}){when}"

    def _reject_unscoped_plan(self, record, goal, path):
        # GoalService has already derived validate_task for reviews. Like
        # freeze_contract, only checked execute_task steps require implementation.
        unscoped = []
        for task in goal["tasks"]:
            if task.get("capability", "execute_task") != "execute_task" or not task.get("validation_checks"):
                continue
            try:
                paths = normalize_allowed_paths(task.get("allowed_paths", ()))
            except TaskStoreError:
                paths = ()  # An invalid stored scope cannot authorize a write either.
            if not paths:
                unscoped.append(task["id"])
        if not unscoped:
            return False
        # Keep the PLANNED artifact and planner usage intact. A prior admission
        # attempt, if any, remains separate evidence in the round.
        record["goal_failed"] = True
        record["plan_rejection"] = {
            "phase": record["state"], "reason": "research_write_scope_required",
            "goal_id": goal["id"], "goal_revision": goal["revision"],
            "artifact_digest": goal["artifact_digest"], "plan_task_ids": unscoped,
        }
        self._event(record, "FAILED", "research_write_scope_required: missing or invalid allowed_paths for "
                    + ", ".join(unscoped), path)
        return True

    def _owner_window_admit(self, record, goal, window, path):
        """Join an Owner continuous run through its admission, never by a bare launch (#1939).

        Returns True once the Goal is running there. A refusal is a wait, retried
        every ADMIT_RETRY_SECONDS; only a Goal approved outside that admission,
        which no Owner window will ever launch, ends the round.
        """
        if goal["status"] == "APPROVED":
            record["goal_failed"] = True
            self._event(record, "FAILED", "goal approved outside owner window admission; "
                        "an owner window launches only goals it admits", path)
            return False
        if goal["status"] != "PLANNED":
            return True
        if self.clock() < float(record.get("admit_retry_after", 0)):
            return False
        previous = record.get("admission", {})
        admission = {"goal_id": goal["id"], "goal_revision": goal["revision"], "window_id": window.id}
        record["admission"] = admission
        reason = ""
        if self.admit is None or not getattr(window, "continuous", False):
            reason = "owner window is not a continuous run this host can admit into"
        else:
            started_at = self.clock()
            admission.update(state="IN_PROGRESS", started_at=started_at)
            # Keep only the current attempt's timing. Periodic retries do not grow history.
            if "started_at" not in previous:
                self._event(record, "PLANNING", "owner window admission started", path)
            else:
                self._save(record, path)
            try:
                if self.config["require_write_scope"]:
                    self.admit(goal["id"], window.id, expected_revision=goal["revision"])
                else:
                    self.admit(goal["id"], window.id)
            except TaskStoreError as exc:
                reason = str(exc)
            finished_at = self.clock()
            admission.update(finished_at=finished_at, elapsed_seconds=max(0, finished_at - started_at))
        if not reason:
            admission["state"] = "RETURNED"
            record.pop("admit_retry_after", None)
            self._save(record, path)
            return True
        admission.update(state="WAITING", reason=reason[:300])
        record["admit_retry_after"] = self.clock() + ADMIT_RETRY_SECONDS
        detail = f"waiting for owner window admission: {admission['reason']}"
        if record["history"][-1]["detail"] != detail:
            self._event(record, "PLANNING", detail, path)
        else:
            self._save(record, path)
        return False

    @staticmethod
    def _admission_confirmed(admission, goal):
        return (
            goal["id"] == admission["goal_id"]
            and goal["revision"] == admission["goal_revision"]
            and goal.get("window_id") == admission["window_id"]
            and goal["status"] in {"RUNNING", "BLOCKED", "COMPLETED"}
            and any(link.get("task_id") and link.get("goal_revision") == goal["revision"]
                    for link in goal.get("task_links", ()))
        )

    def start(self):
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="research-loop", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def _run(self):
        from .remote_jobs import _BrokerLock
        try:
            # Keep ownership while asynchronous planning/execution is in flight,
            # so a second host cannot invoke its own planner for the same Goal.
            with _BrokerLock(self.root / "loop.lock"):
                while not self._stop.is_set():
                    try:
                        with self._mutex:
                            self._tick()
                    except Exception:
                        LOG.exception("research campaign tick failed")
                    self._stop.wait(self.config["poll_seconds"])
        except OSError:
            LOG.exception("research campaign already owned by another host")

    def tick(self):
        # Reuse the broker's portable OS lock, not its job submission machinery.
        from .remote_jobs import _BrokerLock
        with self._mutex:
            with _BrokerLock(self.root / "loop.lock"):
                self._tick()

    def _tick(self):
        if self._stop.is_set():
            return
        if self.state_path.exists():
            campaign = json.loads(self.state_path.read_text(encoding="utf-8"))
            if campaign["repository"] != self.config["repository"]:
                raise ValueError("persisted campaign repository mismatch")
        else:
            branch = self._git("symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
            branch = branch.stdout.strip().removeprefix("origin/")
            if not branch:
                # Offline repositories need a known local default, never the task branch.
                branch = next((b for b in ("main", "master") if self._git(
                    "show-ref", "--verify", "refs/heads/" + b, check=False).returncode == 0), "")
            if not branch:
                raise ValueError("research default branch unavailable")
            campaign = {"campaign_id": self.config["campaign_id"], "repository": self.config["repository"],
                        "started_at": self.clock(), "round": 1, "failed_rounds": 0, "branch": branch,
                        "history": []}
            self._event(campaign, "RUNNING", "campaign started", self.state_path)
        if campaign["state"] in FINAL:
            return
        n = campaign["round"]
        path = self.root / "rounds" / f"{n}.json"
        stop = self._campaign_end(campaign)
        if not stop:
            local_source = self.config["freeze_local_source"] or campaign.get("freeze_local_source", False)
            source_hold = self._active_source_hold(campaign) if local_source else ""
            if source_hold:
                if campaign.get("local_source_hold") != source_hold:
                    campaign["local_source_hold"] = source_hold
                    self._event(campaign, campaign["state"], source_hold, self.state_path)
                return
            previous_hold = campaign.pop("local_source_hold", None)
            if local_source and not campaign.get("freeze_local_source"):
                # The same campaign may never push a branch containing its local-only history.
                campaign["freeze_local_source"] = True
                self._save(campaign, self.state_path)
            elif previous_hold:
                self._save(campaign, self.state_path)
            # Only a live campaign can settle the queued steps its failed rounds left behind.
            self._settle_failed_rounds(campaign)
            stop = self._campaign_end(campaign, between_rounds=not path.exists())
        if self._stop.is_set():
            return
        if stop == "COMPLETED":
            stop_file = self.config["stop_file"]
            detail = "round limit"
            if self.config["allow_campaign_done"] and stop_file:
                detail += f" or {stop_file}"
            self._event(campaign, stop, detail, self.state_path)
            return
        if stop:
            self._record_stopped_round(campaign, stop)
            self._event(campaign, stop, "campaign bound reached", self.state_path)
            return
        local_source = campaign.get("freeze_local_source", False)
        if not path.exists():
            if self.clock() < float(campaign.get("next_round_after", 0)):
                return
            if self._prior_round_holds(campaign, n):
                return
            record = {"number": n, "campaign_id": self.config["campaign_id"],
                      "history": [], "integrations": {}, "imports": {}, "jobs": []}
            previous = self.root / "rounds" / f"{n - 1}.json"
            interrupted = previous.exists() and json.loads(previous.read_text(encoding="utf-8"))["state"] == "INTERRUPTED"
            record["objective"] = self._objective(n, interrupted)
            if local_source:
                source = self._git("rev-parse", "--verify", f"refs/heads/{campaign['branch']}^{{commit}}", check=False)
                if source.returncode or not re.fullmatch(r"[0-9a-f]{40}", source.stdout.strip()):
                    self._event(record, "FAILED", "research_goal_source_unavailable", path)
                    return
                record["source_commit"] = source.stdout.strip()
            self._event(record, "CREATING", "round reserved", path)
        else:
            record = json.loads(path.read_text(encoding="utf-8"))
        state = record["state"]
        if self._defer_stale_snapshot(campaign, record, path, local_source=local_source):
            return
        if self._stop.is_set() or self._campaign_end(campaign):
            return
        if state in ROUND_FINAL:
            # Campaign update and round completion are separate atomic files.
            failed = record.get("goal_failed", False) or not any(
                v.get("integrated") for v in record["integrations"].values())
            campaign["failed_rounds"] = campaign["failed_rounds"] + 1 if failed else 0
            campaign["round"] = n + 1
            max_failed = self.config["max_consecutive_failed_rounds"]
            if max_failed == 0:
                if failed:
                    delay = min(60 * (2 ** min(campaign["failed_rounds"] - 1, 5)), 1800)
                    campaign["next_round_after"] = self.clock() + delay
                else:
                    campaign.pop("next_round_after", None)
                next_state = "RUNNING"
            else:
                next_state = "PAUSED_FAILING" if campaign["failed_rounds"] >= max_failed else "RUNNING"
            self._event(campaign, next_state, f"round {n} {state}" + self._task_detail(record), self.state_path)
            return
        if state == "PLANNING":
            # Launch can commit in SQLite just before the phase file is replaced.
            # Its recovery must not require the old window still to be active.
            goal = self.goals.timeline_snapshot(record["goal_id"])
            if goal["status"] not in {"DRAFT", "PLANNED", "APPROVED"}:
                previous_hold = campaign.pop("prior_round_hold", None)
                admission = record.get("admission", {})
                if admission.get("state") in {"IN_PROGRESS", "RETURNED"} and admission.get("goal_id") == goal["id"]:
                    # Recovery observes the linked Goal. The old call may have left no finish time.
                    exact = self._admission_confirmed(admission, goal)
                    admission.update(state="RECONCILED" if exact else "UNCONFIRMED", recovered_at=self.clock())
                if campaign["state"] == "PAUSED_NO_WINDOW":
                    self._event(campaign, "RUNNING", "existing goal already launched", self.state_path)
                elif previous_hold is not None:
                    self._save(campaign, self.state_path)
                self._event(record, "LAUNCHED", "recovered existing goal launch", path)
                return
        window = self.goals.control_store.active_window()
        if window is not None and self.config["repository"] not in window.repositories:
            window = next((other for other in self.goals.control_store.active_windows()
                           if self.config["repository"] in other.repositories), None)
        if state in {"CREATING", "PLANNING"} and window is None:
            if campaign["state"] != "PAUSED_NO_WINDOW":
                self._event(campaign, "PAUSED_NO_WINDOW", "no active research window", self.state_path)
            return
        if campaign["state"] == "PAUSED_NO_WINDOW" and window is not None:
            self._event(campaign, "RUNNING", "active window available", self.state_path)
        if state == "CREATING":
            if self._prior_round_holds(campaign, n):
                return
            if self._stop.is_set() or self._campaign_end(campaign):
                return
            request = {key: self.config[key] for key in ("repository", "executor_kind", "binding_ref")}
            request["objective"] = record["objective"]
            source = record.get("source_commit")
            if source is not None or local_source or callable(
                    getattr(self.goals.control_store, "create_research_goal", None)):
                try:
                    goal = self.goals.control_store.create_research_goal(
                        campaign_id=self.config["campaign_id"], round_number=n,
                        base_commit=(source or "") if local_source else source,
                        can_reserve=lambda: not self._stop.is_set() and not self._campaign_end(campaign),
                        **request,
                    )
                except TaskStoreError as exc:
                    if str(exc) in {"research_campaign_dispatch_busy", "research_campaign_dispatch_closed"}:
                        return
                    if str(exc) not in {"research_goal_source_invalid", "research_goal_source_conflict",
                                        "goal_idempotency_key_reused_with_different_request"}:
                        raise
                    self._event(record, "FAILED", str(exc), path)
                    return
            else:
                goal = self.goals.create({**request, "title": f"{self.config['campaign_id']} round {n}",
                    "orchestration_mode": "agent_team", "idempotency_key": f"{self.config['campaign_id']}-round-{n}"})
            record["goal_id"] = goal.id
            self._event(record, "PLANNING", "goal created or recovered", path)
        elif state == "PLANNING":
            if local_source and not record.get("source_commit"):
                self._event(record, "FAILED", "research_goal_source_unbound", path)
                return
            if record.get("source_commit"):
                goal_id = record["goal_id"]
                if not self._round_source_matches(n, record):
                    self._event(record, "FAILED", "research_goal_source_conflict", path)
                    return
                try:
                    self.goals.research_source_base(self.goals.control_store.get_goal(goal_id))
                except TaskStoreError as exc:
                    self._event(record, "FAILED", str(exc), path)
                    return
            else:
                bind_dispatch = getattr(self.goals.control_store, "bind_legacy_research_dispatch", None)
                if callable(bind_dispatch):
                    try:
                        bind_dispatch(record["goal_id"], self.config["campaign_id"], self.config["repository"], n)
                    except TaskStoreError as exc:
                        self._event(record, "FAILED", str(exc), path)
                        return
            goal = self.goals.timeline_snapshot(record["goal_id"])
            if goal["status"] == "DRAFT":
                status = self.planner.status(goal["id"])
                if status["status"] == "NONE":
                    # A restart can lose the in-memory failure between settlement and this tick.
                    # Recover only definitive plan rejections, never infer an outcome for a live call.
                    usage = getattr(self.goals.control_store, "list_goal_planning_usage", None)
                    rows = usage(goal["id"]) if callable(usage) else ()
                    latest = next((row for row in reversed(rows) if row["goal_revision"] == goal["revision"]), None)
                    if latest and latest["status"] == "FAILED" and latest["error"] in {
                        "artifact_input_requires_functional_checks", "artifact_input_not_dependency",
                        "invalid_task_kind", "invalid_functional_allowed_paths",
                    }:
                        status = {"status": "FAILED", "error": latest["error"]}
                if status["status"] == "FAILED":
                    err = str(status.get("error") or "planning failed")
                    if status.get("transient") is True or is_transient_planner_error(err):
                        seen = status.get("finished_at") or err
                        if record.get("planner_wait_seen") != seen:
                            attempts = int(record.get("planner_wait_attempts", 0)) + 1
                            delay = min(60 * (2 ** min(attempts - 1, 5)), 1800)
                            record["planner_wait_attempts"] = attempts
                            record["planner_wait_seen"] = seen
                            record["planner_retry_after"] = self.clock() + delay
                            when = time.strftime("; earliest retry %Y-%m-%dT%H:%MZ",
                                                 time.gmtime(record["planner_retry_after"]))
                            detail = f"waiting for planner retry: {err}{when}"
                            if record["history"][-1]["detail"].split("; ")[0] != detail.split("; ")[0]:
                                self._event(record, "PLANNING", detail, path)
                            else:
                                self._save(record, path)
                            return
                        if self.clock() < float(record.get("planner_retry_after", 0)):
                            return
                    else:
                        record["goal_failed"] = True
                        self._event(record, "FAILED", err, path)
                        return
                if status["status"] != "RUNNING":
                    if self._prior_round_holds(campaign, n):
                        return
                    retried = status["status"] == "FAILED"
                    try:
                        self.planner.start(
                            goal["id"], expected_revision=goal["revision"],
                            can_dispatch=lambda: not self._stop.is_set() and not self._campaign_end(campaign),
                        )
                    except TaskStoreError as exc:
                        if str(exc) in {"research_campaign_dispatch_closed", "planning_dispatch_paused"}:
                            return
                        decision = getattr(exc, "decision", None)
                        if not isinstance(decision, dict):
                            if str(exc) in {"no_runnable_model", "pinned_model_unavailable", "model_control_unavailable"}:
                                decision = {}
                            else:
                                raise
                        # No model may plan now (quota, pacing, availability): a wait, not a
                        # failure. Say why and until when, once, and look again next tick.
                        detail = self._model_wait(str(exc), decision)
                        # A moving retry time alone is not a new reason.
                        if record["history"][-1]["detail"].split("; ")[0] != detail.split("; ")[0]:
                            self._event(record, "PLANNING", detail, path)
                    else:
                        if retried:
                            record.pop("planner_wait_seen", None)
                            self._save(record, path)
                return
            if self._prior_round_holds(campaign, n):
                return
            if self._stop.is_set() or self._campaign_end(campaign):
                return
            if (self.config["require_write_scope"] and goal["status"] == "PLANNED"
                    and self._reject_unscoped_plan(record, goal, path)):
                return
            for key in ("planner_wait_attempts", "planner_wait_seen", "planner_retry_after"):
                record.pop(key, None)
            if getattr(window, "confirmation_mode", "") == OWNER_WINDOW_MODE:
                if not self._owner_window_admit(record, goal, window, path):
                    return
                goal = self.goals.timeline_snapshot(goal["id"])
                admission = record.get("admission", {})
                if admission.get("state") == "RETURNED":
                    admission["state"] = "ADMITTED" if self._admission_confirmed(admission, goal) else "UNCONFIRMED"
                    self._save(record, path)
            elif goal["status"] == "PLANNED":
                self.goals.approve(goal["id"], expected_revision=goal["revision"])
                goal = self.goals.timeline_snapshot(goal["id"])
            if goal["status"] == "APPROVED":
                if self._stop.is_set() or self._campaign_end(campaign):
                    return
                try:
                    self.goals.launch(
                        goal["id"], expected_revision=goal["revision"], window_id=window.id,
                        can_launch=lambda: not self._stop.is_set() and not self._campaign_end(campaign),
                    )
                except TaskStoreError as exc:
                    if str(exc) in {"research_campaign_dispatch_busy", "research_campaign_dispatch_closed"}:
                        return
                    raise
            detail = ("owner window admission unconfirmed" if record.get("admission", {}).get("state") == "UNCONFIRMED"
                      else "goal launch reconciled")
            self._event(record, "LAUNCHED", detail, path)
        elif state == "LAUNCHED":
            goal = self.goals.timeline_snapshot(record["goal_id"])
            tasks = goal.get("task_links", [])
            terminal = {"READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE", "FAILED", "BLOCKED", "CANCELLED", "INTERRUPTED"}
            # GoalService reports BLOCKED as soon as one task fails. Let any
            # already-running siblings finish before freezing their commits.
            statuses = {task["status"] for task in tasks}
            if statuses & {"PREPARING_WORKSPACE", "RUNNING", "RUNNING_FIXTURE", "VALIDATING"}:
                return
            goal_terminal = goal["status"] in {"COMPLETED", "FAILED", "BLOCKED", "CANCELLED", "INTERRUPTED"}
            # GoalService keeps RUNNING through a rejected review's repair and
            # re-review, even when the repaired author has already validated.
            if not goal_terminal and (
                    not statuses or statuses - terminal or statuses & BLOCKED_TASK_STATES):
                return
            if not goal_terminal and self._awaiting_resume(record, tasks, window, path):
                return
            if goal["status"] == "BLOCKED" and self._awaiting_resource(record, tasks, window, path):
                return
            record["tasks"] = [dict(t) for t in tasks]
            # The round owns exactly these steps, at this Goal revision (#1964).
            record["goal_revision"] = goal.get("revision")
            for task in record["tasks"]:
                # The exact round identity travels with the step it froze (#1964).
                task["round"] = n
                task["round_goal_id"] = record["goal_id"]
                task["round_goal_revision"] = record["goal_revision"]
            for task in record["tasks"]:
                if task["status"] in INTEGRABLE_TASK_STATES:
                    try:
                        task["commit_sha"] = self._task_commit(task)
                    except (OSError, ValueError, TaskStoreError, subprocess.TimeoutExpired) as exc:
                        task["commit_sha"] = ""
                        task["commit_error"] = str(exc)
            record["interrupted"] = goal["status"] == "INTERRUPTED" or any(t["status"] == "INTERRUPTED" for t in tasks)
            record["goal_status_at_snapshot"] = goal["status"]
            record["goal_failed"] = goal["status"] != "COMPLETED"
            self._event(record, "GOAL_DONE", "terminal task evidence captured", path)
        elif state == "GOAL_DONE":
            self._integrate(campaign, record, path)
        elif state == "INTEGRATED":
            orphaned = self._orphaned_jobs(n, record)
            if orphaned:
                record["orphaned_jobs"] = orphaned
            self._event(record, "WAITING_JOBS", "waiting for broker collections" + (
                "; orphaned: " + ", ".join(orphaned) if orphaned else ""), path)
        elif state == "WAITING_JOBS":
            if not self.broker_root:
                if record["jobs"]:
                    for job in record["jobs"]:
                        if job not in record["imports"]:
                            record["imports"][job] = {"error": "NO_BROKER"}
                self._save(record, path)
                self._import(campaign, record, path)
                return
            record.setdefault("waiting_since", self.clock())
            expired = self.clock() - record["waiting_since"] >= self.config["max_job_wait_hours"] * 3600
            observed = {}
            ready = {}
            for job in record["jobs"]:
                if record["imports"].get(job, {}).get("error") == "STALE_RECEIPT":
                    observed[job], ready[job] = "STALE_RECEIPT", True
                    continue
                try:
                    self._committed_digest(record, job)
                except (OSError, ValueError, TypeError, subprocess.SubprocessError):
                    record["imports"][job] = {"error": "STALE_RECEIPT"}
                    observed[job], ready[job] = "STALE_RECEIPT", True
                    continue
                source = self.broker_root / job
                if not (source / "receipt.json").exists():
                    observed[job] = "NO_RECEIPT"
                    ready[job] = False
                    continue
                try:
                    receipt = json.loads((source / "receipt.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    receipt = None
                if not self._bound_receipt(record, job, receipt):
                    observed[job] = "STALE_RECEIPT"
                    ready[job] = True
                    continue
                observed[job] = receipt["state"]
                # Ready means the result was actually collected, or the job was
                # rejected with nothing to collect. LOST/TIMED_OUT/FAILED leave
                # collection pending until the broker actually collects a result.
                ready[job] = (receipt["state"] in {"RESULT_COLLECTED", "REJECTED"} or
                              receipt["state"] == "FAILED" and (source / "manifest.json").exists())
            if observed != record.get("job_states"):
                record["job_states"] = observed
                self._event(record, "WAITING_JOBS", json.dumps(observed, sort_keys=True), path)
            if expired:
                for job in record["jobs"]:
                    if not ready[job] and job not in record["imports"]:
                        record["imports"][job] = {"error": "JOB_WAIT_EXPIRED"}
                self._save(record, path)
                self._import(campaign, record, path)
            elif all(ready.values()):
                self._import(campaign, record, path)
        elif state == "RESULTS_IMPORTED":
            if (self.config.get("push") and not local_source
                    and not record.get("source_commit") and not record.get("push_attempted")):
                record["push_attempted"] = True
                record["push"] = {"detail": "attempt reserved; outcome unknown until recorded"}
                self._save(record, path)  # At most one attempt, even after a crash.
                try:
                    result = self._git("push", "origin", campaign["branch"], check=False)
                    record["push"] = {"returncode": result.returncode, "detail": result.stderr[-2000:]}
                except (OSError, subprocess.TimeoutExpired) as exc:
                    record["push"] = {"error": str(exc)}
            outcome = ("INTERRUPTED" if record.get("interrupted") else
                       "FAILED" if record.get("goal_failed") else "DONE")
            self._event(record, outcome, "round finished", path)
            self._settle_failed_round_queue(campaign, record, path)

    def _defer_stale_snapshot(self, campaign, record, path, *, local_source):
        """Prevent the captured phase from advancing when its snapshot is stale."""
        phase = record["state"]
        before_integration = phase == "GOAL_DONE"
        if not before_integration and phase not in {"INTEGRATED", "WAITING_JOBS", "RESULTS_IMPORTED", "FAILED"}:
            return False
        if record.get("integrations") != {} or record.get("merging"):
            return False
        snapshot_fields = ("goal_revision", "goal_status_at_snapshot", "goal_failed", "interrupted", "tasks",
                           "task_outcomes")
        if not before_integration:
            # A failed frozen local round can pass these phases with no branch,
            # broker, or publication effects. Keep every effect-bearing round
            # and every already advanced campaign cursor on its original path.
            source = record.get("source_commit")
            if not (local_source and source and record.get("goal_failed") and record.get("tasks")
                    and record.get("request_commit") == source and record.get("import_base", source) == source
                    and not any(record.get(name) for name in (
                        "merge_sha", "jobs", "imports", "orphaned_jobs", "push_attempted", "push",
                        "research_log_updated", "queue_settlement"))
                    and self._round_source_matches(record["number"], record)):
                return False
            snapshot_fields += ("request_commit", "research_log_present", "waiting_since",
                                "job_states", "import_base", "import_pending")
        goal = self.goals.timeline_snapshot(record["goal_id"])
        if not self._terminal_snapshot_changed(record, goal):
            return False
        with ExitStack() as custody:
            if not before_integration and self.broker_root is not None:
                from .remote_jobs import _BrokerLock
                try:
                    custody.enter_context(_BrokerLock(self.broker_root / ".broker.lock"))
                except OSError:
                    return True  # Broker owns receipt custody; recheck on the next tick.
                if self._orphaned_jobs(record["number"], record):
                    return False
            # Observe local Git last. The broker lock covers receipts, and
            # neither this observation nor reopening writes to Git.
            if not before_integration and (
                self._git("branch", "--show-current").stdout.strip() != campaign["branch"]
                or self._git("rev-parse", "HEAD").stdout.strip() != source
            ):
                return False
            if self._stop.is_set() or self._campaign_end(campaign):
                return True
            snapshot = {key: record.pop(key) for key in snapshot_fields if key in record}
            snapshot["phase"] = phase
            record.setdefault("superseded_task_snapshots", []).append(snapshot)
            detail = ("Goal task evidence changed before integration" if before_integration
                      else "Goal task evidence changed after empty integration")
            self._event(record, "LAUNCHED", detail, path)
            return True

    @staticmethod
    def _terminal_snapshot_changed(record, goal):
        def slot(task):
            return task.get("plan_task_id") or task["task_id"]
        current = {slot(task): task for task in goal.get("task_links", [])}
        # Legacy files may have frozen an apparently terminal task set
        # even though its Goal was still waiting for a fresh review.
        if (goal["status"] == "RUNNING"
                and any(task["status"] in BLOCKED_TASK_STATES for task in current.values())):
            return True
        if (record.get("goal_revision") != goal.get("revision")
                or record.get("goal_status_at_snapshot", goal["status"]) != goal["status"]
                or record.get("goal_failed") != (goal["status"] != "COMPLETED")):
            return True
        # Preserve the recorded scope of a failed round. An added slot or a
        # queued sibling that starts later was never an integration candidate.
        for frozen in record["tasks"]:
            task = current.get(slot(frozen))
            integrable = frozen["status"] in INTEGRABLE_TASK_STATES
            if task is None:
                if integrable:
                    return True
                continue
            if task["task_id"] != frozen["task_id"]:
                return True
            if integrable and task["status"] not in INTEGRABLE_TASK_STATES:
                return True
        return False

    def _awaiting_resume(self, record, tasks, window, path):
        """An INTERRUPTED task the coordinator can still resume keeps its round open (#1320).

        Ending the round would freeze its work, and any experiment it already
        requested, outside integration. Waiting is bounded by the window (active,
        resume_task capability, retry budget) and by max_resume_wait_minutes.
        """
        interrupted = [t["task_id"] for t in tasks if t["status"] == "INTERRUPTED"]
        resumable = (window is not None and "resume_task" in getattr(window, "capabilities", ())
                     and getattr(window, "retries_used", 0) < getattr(window, "max_retries", 0))
        if not interrupted or not resumable:
            return False
        since = record.setdefault("resume_wait_since", self.clock())
        if self.clock() - since >= self.config["max_resume_wait_minutes"] * 60:
            return False
        if record.get("resume_waiting") != interrupted:
            record["resume_waiting"] = interrupted
            self._event(record, "LAUNCHED", "waiting for resume of " + ", ".join(interrupted), path)
        return True

    def _awaiting_resource(self, record, tasks, window, path):
        """A goal BLOCKED solely on transient quota/resource availability stays waiting, not failed."""
        if window is None or not tasks:
            return False
        stopped = [t for t in tasks if t.get("status") in {"FAILED", "BLOCKED"}]
        if not stopped:
            return False
        causes = []
        for task in stopped:
            failure = task.get("failure") if isinstance(task.get("failure"), dict) else {}
            classification = str(failure.get("classification") or "")
            raw_detail = str(failure.get("detail") or "")
            parsed = None
            if raw_detail.startswith("{"):
                try:
                    parsed = json.loads(raw_detail)
                except ValueError:
                    parsed = None
            if isinstance(parsed, dict) and parsed.get("temporary_resource_blocked") is False:
                return False
            is_temp = (
                (isinstance(parsed, dict) and parsed.get("temporary_resource_blocked") is True)
                or classification in {
                    "no_runnable_model", "pinned_model_unavailable", "api_error_429",
                    "quota_exhausted", "provider_quota_limit", "provider_overloaded",
                }
            )
            if not is_temp:
                return False
            causes.append(f"{task.get('task_id')}:{classification or 'resource_wait'}")
        if record.get("resource_waiting") != causes:
            record["resource_waiting"] = causes
            self._event(record, "LAUNCHED", "waiting for resources: " + ", ".join(causes), path)
        return True

    def _active_source_hold(self, campaign):
        # An earlier Goal may already have inherited publication authority. Refuse
        # the opt-in before resuming it rather than changing its historical scope.
        number = campaign["round"]
        path = self.root / "rounds" / f"{number}.json"
        if not path.exists():
            return ""
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["state"] in ROUND_FINAL:
            return ""
        if not re.fullmatch(r"[0-9a-f]{40}", str(record.get("source_commit") or "")):
            return "research_goal_source_unbound"
        if record["state"] != "CREATING" and not self._round_source_matches(number, record):
            return "research_goal_source_conflict"
        return ""

    def _round_source_matches(self, number, record):
        goal_id = record.get("goal_id")
        return bool(goal_id) and self.goals.control_store.research_goal_source(goal_id) == {
            "campaign_id": self.config["campaign_id"], "round_number": number,
            "repository": self.config["repository"], "base_commit": record["source_commit"],
        }

    def _campaign_end(self, campaign, *, between_rounds=False):
        if (self.root / "STOP").exists():
            return "STOPPED"
        hours = self.config["max_hours"]
        if hours > 0 and self.clock() - campaign["started_at"] >= hours * 3600:
            return "EXPIRED"
        # A marker merged by this round must not interrupt its results import.
        if between_rounds:
            stop_file = self.config["stop_file"]
            if 0 < self.config["max_rounds"] < campaign["round"]:
                return "COMPLETED"
            if (self.config["allow_campaign_done"] and stop_file
                    and self._git("cat-file", "-e", f"{campaign['branch']}:{stop_file}", check=False).returncode == 0):
                return "COMPLETED"
        return ""

    def _prior_round_holds(self, campaign, number):
        """Pause only new work while an earlier round of this campaign still runs."""
        hold = self.goals.control_store.prior_research_work(
            campaign_id=self.config["campaign_id"], repository=self.config["repository"],
            before_round=number,
        )
        if hold != campaign.get("prior_round_hold"):
            if hold is None:
                campaign.pop("prior_round_hold", None)
            else:
                campaign["prior_round_hold"] = hold
            self._save(campaign, self.state_path)
        return hold is not None

    def _settle_failed_rounds(self, campaign):
        """Settle every terminal failed round this campaign owns (#1964).

        A campaign keeps the rounds it already finished, and a failed round
        keeps its queued steps.  Each round settles only the steps it recorded
        itself, and only when the Goal behind it belongs to this campaign, so
        a stale or unrelated round file settles nothing.
        """
        rounds = self.root / "rounds"
        if not rounds.is_dir():
            return
        for path in sorted(rounds.glob("*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict) or record.get("state") != "FAILED":
                continue
            if str(record.get("number")) != path.stem:
                # A record that does not match its round file settles nothing.
                continue
            self._settle_failed_round_queue(campaign, record, path)

    @staticmethod
    def _round_goal_revision(record, tasks):
        """The Goal revision this round's steps belong to, or None when unknown."""
        revision = record.get("goal_revision")
        if revision is not None:
            return revision
        revisions = {link.get("goal_revision") for link in tasks
                     if isinstance(link, dict) and link.get("goal_revision") is not None}
        return revisions.pop() if len(revisions) == 1 else None

    @staticmethod
    def _never_started_state(read, task_id):
        """The TaskStore's own answer: only a QUEUED task is a never-started step."""
        try:
            task = read(task_id, event_limit=0)
        except TaskStoreError:
            return "task_not_found"
        status = str(getattr(task, "status", "") or "")
        if status != "QUEUED":
            return "not_queued:" + (status or "unknown")
        return "QUEUED"

    def _settle_failed_round_queue(self, campaign, record, path):
        """Settle the steps a terminal failed round leaves queued, never started (#1964).

        A failed round keeps its Goal, and the Goal keeps its steps: they are
        durable history that must stay attributable to it.  A step that never
        started would nevertheless wait in the queue forever, so it is
        cancelled through the TaskStore queue-only contract, which leaves
        attempts, usage, receipts and artifacts alone.

        Only the steps this round itself recorded are settled, and only at this
        round's Goal revision: a step of another Goal, another revision or a
        later attempt is never touched.  The TaskStore owns the task's truth,
        not the frozen link status, so a held, unfinished or ambiguous step is
        preserved.

        The intent is written ahead of the cancellation and the outcome is read
        back from the TaskStore, so a host that dies between the two still
        reports exactly what the store did.
        """
        if record.get("state") != "FAILED" or self._stop.is_set() or self._campaign_end(campaign):
            return
        round_number = record.get("number")
        goal_id = str(record.get("goal_id") or "")
        tasks = record.get("tasks")
        if not goal_id or not isinstance(tasks, list) or not tasks:
            # The round never froze step evidence: there is nothing to settle.
            return
        revision = self._round_goal_revision(record, tasks)
        if revision is None:
            # The round's Goal revision is unknown: every step stays as it is.
            return
        if (type(round_number) is not int or round_number < 1 or path.stem != str(round_number)
                or record.get("campaign_id", self.config["campaign_id"]) != self.config["campaign_id"]):
            return
        store = getattr(self.goals, "store", None)
        cancel = getattr(store, "cancel_queued_task", None)
        read = getattr(store, "get_task", None)
        lock = getattr(store, "_lock", None)
        if not callable(cancel) or not callable(read) or lock is None:
            # Verify Goal ownership with the same mutex the control and task stores use.
            return
        with lock:
            current_slots = None
            if self._round_owns_goal(record, round_number, goal_id, revision):
                current_slots = self._settleable_task_slots(goal_id, revision, tasks)
            self._settle_owned_failed_round(record, path, store, cancel, read, round_number,
                                            goal_id, revision, tasks, current_slots, campaign)

    def _settleable_task_slots(self, goal_id, revision, frozen_tasks):
        """A replacement attempt reopens the Goal's task graph, even at the same revision."""
        try:
            live = self.goals.control_store.list_goal_tasks(goal_id)
        except (TaskStoreError, LookupError):
            return None
        recorded_links = [(row["plan_task_id"], row["task_id"]) for row in frozen_tasks
                          if isinstance(row, dict) and row.get("plan_task_id")
                          and row.get("task_id") and row.get("goal_revision") in (None, revision)]
        slots = dict(recorded_links)
        if len(slots) != len(recorded_links) or len(set(slots.values())) != len(recorded_links):
            return None
        if any(row.get("goal_revision") != revision
               or (row.get("plan_task_id") in slots
                   and row.get("task_id") != slots[row["plan_task_id"]])
               for row in live):
            return None
        return {row["task_id"]: row["plan_task_id"] for row in live if row.get("plan_task_id")}

    def _settle_owned_failed_round(self, record, path, store, cancel, read, round_number,
                                   goal_id, revision, tasks, current_slots, campaign):
        ledger = self._load_settlement_ledger()
        settled = ledger["tasks"]
        view = {"campaign_id": self.config["campaign_id"], "round": round_number,
                "goal_id": goal_id, "goal_revision": revision,
                "cancelled": {}, "preserved": {}, "unresolved": {}}
        existing = record.get("queue_settlement")
        if current_slots is None and isinstance(existing, dict):
            for name in ("cancelled", "preserved", "unresolved"):
                saved = existing.get(name)
                if isinstance(saved, dict):
                    view[name].update(saved)
        def scope_matches():
            # Recheck the authoritative plan in the same SQLite write as cancellation.
            return (self._round_owns_goal(record, round_number, goal_id, revision)
                    and self._settleable_task_slots(goal_id, revision, tasks) == current_slots
                    and not self._stop.is_set() and not self._campaign_end(campaign))

        touched = False
        for link in tasks:
            if not isinstance(link, dict):
                continue
            task_id = str(link.get("task_id") or "")
            if not task_id:
                continue
            key = self._settlement_key(round_number, goal_id, revision, task_id)
            entry = settled.get(key)
            if current_slots is None and not isinstance(entry, dict):
                continue  # A stale Goal can attest an earlier effect, but cannot start a cancellation.
            touched = True
            if not isinstance(entry, dict):
                prior = next((row for row in settled.values()
                              if isinstance(row, dict) and row.get("task_id") == task_id
                              and row.get("status") in {"PENDING", "CANCELLED"}), None)
                if prior is not None:
                    view["preserved"][task_id] = self._settlement_view(
                        round_number, goal_id, revision,
                        "settled_by_round:%s" % prior.get("round"))
                    continue
            if isinstance(entry, dict) and entry.get("status") == "PENDING":
                resolved = self._resolve_pending_step(store, entry)
                if (resolved is None and current_slots is not None
                        and current_slots.get(task_id) == link.get("plan_task_id")
                        and link.get("plan_task_id")):
                    # No cancellation event and the current slot is still eligible.
                    entry = None
                else:
                    entry = resolved or {**entry, "reason": "current_round_link_unavailable"}
                    if settled[key] != entry:
                        settled[key] = entry
                        self._save_settlement_ledger(ledger)
            if not isinstance(entry, dict):
                entry = self._settle_step(store, cancel, read, ledger, settled,
                                          task_id, round_number, goal_id, revision, link, key,
                                          current_slots, scope_matches)
            for bucket in ("cancelled", "preserved", "unresolved"):
                view[bucket].pop(task_id, None)
            if entry.get("status") == "CANCELLED":
                view["cancelled"][task_id] = self._settlement_view(
                    round_number, goal_id, revision, entry.get("reason"))
            elif entry.get("status") == "PENDING":
                view["unresolved"][task_id] = self._settlement_view(
                    round_number, goal_id, revision, entry.get("reason"))
            else:
                view["preserved"][task_id] = self._settlement_view(
                    round_number, goal_id, revision, entry.get("reason"))
        if touched and record.get("queue_settlement") != view:
            record["queue_settlement"] = view
            try:
                self._save(record, path)
            except OSError:
                # The ledger keeps the truth: the next tick rebuilds this view.
                LOG.warning("research round settlement not recorded in %s", path)

    @staticmethod
    def _settlement_key(round_number, goal_id, revision, task_id):
        return json.dumps((round_number, goal_id, revision, task_id), separators=(",", ":"))

    def _settle_step(self, store, cancel, read, ledger, settled, task_id,
                     round_number, goal_id, revision, link, key, current_slots, scope_matches):
        """Settle one never-started step, or say why the step stays queued."""
        identity = {"task_id": task_id, "round": round_number, "goal_id": goal_id,
                    "goal_revision": revision}
        link_revision = link.get("goal_revision")
        if link_revision is not None and link_revision != revision:
            # A step of another Goal revision is not this round's step.
            return {**identity, "status": "PRESERVED",
                    "reason": "other_goal_revision:" + str(link_revision)}
        owner = self._step_owner_goal(task_id)
        if owner != goal_id:
            # A step of another Goal is not this round's step.
            return {**identity, "status": "PRESERVED",
                    "reason": "other_goal:" + (owner or "unlinked")}
        plan_task_id = link.get("plan_task_id")
        if not plan_task_id or current_slots.get(task_id) != plan_task_id:
            return {**identity, "status": "PRESERVED", "reason": "current_round_link_missing"}
        state = self._never_started_state(read, task_id)
        if state != "QUEUED":
            # A held, unfinished or unknown step is not a never-started step.
            return {**identity, "status": "PRESERVED", "reason": state}
        # Write the intent ahead of the cancellation: a host that dies between
        # the two finds what the TaskStore really did.
        operation_input = json.dumps(
            (self.config["campaign_id"], round_number, goal_id, revision, plan_task_id, task_id),
            separators=(",", ":"),
        ).encode("utf-8")
        operation_id = "research-queue-cancel:" + hashlib.sha256(operation_input).hexdigest()
        intent = {**identity, "plan_task_id": plan_task_id, "operation_id": operation_id,
                  "status": "PENDING", "reason": ""}
        settled[key] = intent
        if not self._save_settlement_ledger(ledger):
            del settled[key]
            # Without a durable intent the cancellation is not attempted.
            return {**identity, "status": "PRESERVED", "reason": "cancellation_not_durable"}
        try:
            outcome = cancel(task_id, scope_check=scope_matches, operation_id=operation_id)
        except TaskStoreError as exc:
            # Post-commit readback can raise even when the queue change is durable.
            resolved = self._resolve_pending_step(store, intent)
            if resolved is None:
                resolved = {**intent, "status": "PRESERVED", "reason": "queue_cancel_failed:" + str(exc)}
            settled[key] = resolved
            self._save_settlement_ledger(ledger)
            return resolved
        result = str(getattr(outcome, "status", "") or "")
        reason = str(getattr(outcome, "reason_code", "") or "")
        if result == "APPLIED":
            intent.update(status="CANCELLED", reason=reason or result)
        elif result == "ALREADY_APPLIED":
            resolved = self._resolve_pending_step(store, intent)
            intent.update(resolved or {"reason": "queue_cancellation_evidence_unavailable"})
        else:
            # An ambiguous state preserves the task.
            intent.update(status="PRESERVED", reason=reason or result or "queue_cancel_unavailable")
        self._save_settlement_ledger(ledger)
        return intent

    def _resolve_pending_step(self, store, entry):
        """The TaskStore's own truth about a cancellation this host may have made."""
        task_id = str(entry.get("task_id") or "")
        if not task_id:
            return None
        events = getattr(store, "get_events", None)
        if callable(events):
            try:
                cancellation_events = [event for event in events(task_id)
                                       if event.type == "QUEUE_CANCELLED"]
                operation_id = entry.get("operation_id")
                if operation_id and any(event.metadata.get("operation_id") == operation_id
                                        for event in cancellation_events):
                    return {**entry, "status": "CANCELLED", "reason": "QUEUED_UNCLAIMED"}
                if cancellation_events:
                    return {**entry, "status": "PRESERVED", "reason": "queue_cancellation_not_attributed"}
            except (TaskStoreError, LookupError):
                return {**entry, "reason": "queue_cancellation_evidence_unavailable"}
        else:
            return {**entry, "reason": "queue_cancellation_evidence_unavailable"}
        try:
            task = store.get_task(task_id, event_limit=0)
        except (TaskStoreError, LookupError):
            return {**entry, "reason": "queue_cancellation_task_unavailable"}
        status = str(getattr(task, "status", "") or "")
        if status == "CANCELLED":
            return {**entry, "reason": "queue_cancellation_event_missing"}
        if status != "QUEUED":
            return {**entry, "status": "PRESERVED", "reason": "not_queued:" + (status or "unknown")}
        # The cancellation never happened: the step is still queued.
        return None

    @staticmethod
    def _settlement_view(round_number, goal_id, revision, reason):
        """One settled step, attributed to the exact round that settled it."""
        return {"round": round_number, "goal_id": goal_id, "goal_revision": revision,
                "reason": str(reason or "")}

    def _step_owner_goal(self, task_id):
        """The Goal that owns a step, or "" when the ownership cannot be shown."""
        control = getattr(self.goals, "control_store", None)
        owner = getattr(control, "goal_id_for_task", None)
        if not callable(owner):
            return ""
        try:
            return str(owner(task_id) or "")
        except TaskStoreError:
            return ""

    def _settlement_ledger_path(self):
        return self.root / "queue_settlement.json"

    def _load_settlement_ledger(self):
        """The campaign's ledger: which round settled which step, and how."""
        try:
            data = json.loads(self._settlement_ledger_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        tasks = data.get("tasks")
        if not isinstance(tasks, dict):
            tasks = {}
        return {"campaign_id": self.config["campaign_id"], "tasks": tasks}

    def _save_settlement_ledger(self, ledger):
        """Persist the ledger; a failed write leaves no durable intent behind."""
        try:
            self._save(ledger, self._settlement_ledger_path())
        except (OSError, TypeError, ValueError):
            return False
        return True

    def _round_owns_goal(self, record, round_number, goal_id, revision):
        """Only a Goal this campaign created for this round may be settled.

        A stale or unrelated round file must never cancel a step it does not
        own, so the Goal behind the round is checked against the campaign.
        """
        recorded = record.get("campaign_id")
        if recorded is not None and str(recorded) != self.config["campaign_id"]:
            return False
        goal = self._campaign_goal(goal_id)
        if goal is None or goal.get("revision") != revision or goal.get("status") != "BLOCKED":
            return False
        expected = f"{self.config['campaign_id']}-round-{round_number}"
        if str(goal.get("idempotency_key") or "") != expected:
            return False
        if str(goal.get("repository") or "") != self.config["repository"]:
            return False
        return True

    def _campaign_goal(self, goal_id):
        """The Goal record behind a round, or None when it cannot be read."""
        control = getattr(self.goals, "control_store", None)
        getter = getattr(control, "get_goal", None)
        if callable(getter):
            try:
                goal = getter(goal_id)
            except TaskStoreError:
                return None
            return {"id": str(getattr(goal, "id", "") or ""),
                    "idempotency_key": str(getattr(goal, "idempotency_key", "") or ""),
                    "repository": str(getattr(goal, "repository", "") or ""),
                    "revision": getattr(goal, "revision", None),
                    "status": getattr(goal, "status", None)}
        try:
            goal = self.goals.timeline_snapshot(goal_id)
        except (TaskStoreError, KeyError):
            return None
        if not isinstance(goal, dict):
            return None
        return {"id": str(goal.get("id") or ""),
                "idempotency_key": str(goal.get("idempotency_key") or ""),
                "repository": str(goal.get("repository") or ""),
                "revision": goal.get("revision"), "status": goal.get("status")}

    def _orphaned_jobs(self, n, record):
        """Broker runs with this round's prefix whose request was never integrated (#1320).

        Their results stay unimported: evidence must be bound to a committed request.
        """
        if not self.broker_root or not self.broker_root.exists():
            return []
        prefix = self._job_prefix(n)
        return sorted(p.parent.name for p in self.broker_root.glob(prefix + "*/receipt.json")
                      if p.parent.name not in record["jobs"])

    def _job_prefix(self, n):
        identity = self.config["campaign_id"]
        normalized = re.sub(r"[^a-z0-9-]+", "-", identity.lower()).strip("-") or "campaign"
        slug = normalized if normalized == identity and len(normalized) <= 20 else (
            normalized[:11].rstrip("-") + "-" + hashlib.sha256(identity.encode()).hexdigest()[:8])
        return f"{slug}-r{n}-"

    def _committed_digest(self, record, job, *, filtered=False):
        """Broker-compatible digest of the committed request.

        filtered=True reads each blob through the repository's own checkout
        filters (eol/autocrlf): the bytes a checkout of this commit reproduces,
        which is what the broker hashed in the task worktree on a CRLF host.
        """
        commit = record.get("request_commit", "")
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError("missing committed request boundary")
        directory = f".nerelan-remote/outbox/{job}/"
        def blob(name):
            spec = commit + ":" + directory + name
            mode = self._git("ls-tree", commit, "--", directory + name).stdout.split()
            if not mode or mode[0] not in {"100644", "100755"}:
                raise ValueError("request is not a regular committed file")
            result = subprocess.run(["git", "-C", str(self.repo), "cat-file",
                                     *(["--filters"] if filtered else ["blob"]), spec],
                                    capture_output=True, check=True, timeout=120)
            return result.stdout
        raw = blob("job.json")
        request = json.loads(raw)
        if len(raw) > 65536 or not isinstance(request, dict) or not isinstance(request.get("files"), list):
            raise ValueError("malformed committed request")
        if (set(request) != {"job_id", "command", "files", "outputs", "max_wall_seconds", "gpu", "purpose"}
                or request["job_id"] != job or not JOB_ID.fullmatch(job)
                or not isinstance(request["command"], str) or not 1 <= len(request["command"]) <= 4000
                or "\x00" in request["command"] or type(request["gpu"]) is not bool
                or not isinstance(request["purpose"], str)
                or type(request["max_wall_seconds"]) not in {int, float}
                or not 0 < request["max_wall_seconds"] < float("inf")
                or not isinstance(request["outputs"], list)):
            raise ValueError("malformed committed request")
        for names in (request["files"], request["outputs"]):
            validated = [_relative(name) for name in names]
            if len(set(validated)) != len(validated):
                raise ValueError("duplicate request path")
        hashes = {}
        for name in request["files"]:
            name = _relative(name)
            if name in hashes:
                raise ValueError("duplicate request path")
            hashes[name] = hashlib.sha256(blob(name)).hexdigest()
        return hashlib.sha256(raw + json.dumps(hashes, sort_keys=True).encode()).hexdigest()

    def _bound_receipt(self, record, job, receipt):
        try:
            digest = receipt.get("request_digest") if isinstance(receipt, dict) else None
            # Git for Windows normalizes CRLF on commit, so exact blob bytes can differ from
            # the worktree bytes the broker hashed; either is a deterministic view of the commit.
            if not digest or digest not in {self._committed_digest(record, job),
                                            self._committed_digest(record, job, filtered=True)}:
                raise ValueError("receipt does not match committed request")
            return True
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            record["imports"][job] = {**record["imports"].get(job, {}), "error": "STALE_RECEIPT"}
            return False

    def _job_request_guide(self, n):
        """The broker's request contract, so agents never have to guess or invent a schema."""
        example = {"job_id": self._job_prefix(n) + "baseline", "command": "python3 run.py --seed 0",
                   "files": ["run.py"], "outputs": ["results/*.json"], "max_wall_seconds": 900,
                   "gpu": False, "purpose": "One sentence on what this run measures"}
        return ("Job request format: put the input files in that outbox directory, then write job.json LAST "
                f"with exactly these fields ({', '.join(REQUEST_FIELDS)}), for example "
                f"{json.dumps(example)}. files are paths relative to the outbox directory; the command runs "
                "in the job's own server directory with those files; outputs are relative glob patterns "
                "collected after the run; gpu false hides all GPUs. A job id is never run twice: use a new id "
                "for every attempt and never edit a submitted request. Collected results appear in "
                "results/<job_id>/ for a later round, not in this one. ")

    def _research_brief(self, n):
        log_file = self.config["log_file"]
        stop_file = self.config["stop_file"]
        log = (f"Read {log_file}, results/ and earlier rounds in the repository. "
               f"Append a section for this round to {log_file}: hypothesis, what was run, "
               "what the results show, what's next; state uncertainty. " if log_file else "")
        stop = ""
        if not self.config["allow_campaign_done"]:
            stop = ("This is a continuous multi-direction campaign: "
                    + (f"do not write {stop_file} to end the loop; " if stop_file else "")
                    + "if one direction fails or stalls, park it with exact evidence"
                    + (f" in {log_file}" if log_file else "") + " and advance other eligible directions. ")
        elif stop_file:
            stop = f"Write {stop_file} with justification when the objective is met or cannot be met. "
        return (log + "Request remote experiments "
                f"only through .nerelan-remote/outbox/<job_id>/job.json; prefix job ids {self._job_prefix(n)}. "
                + self._job_request_guide(n)
                + f"All server research directories, experiment files and raw data MUST live under ~/{self.allowed_root}; "
                "write outputs, temporary files and caches inside the broker job directory. "
                + stop + "Successful CLI execution is not functional or scientific acceptance.")

    def _objective(self, n, interrupted):
        previous = self.root / "rounds" / f"{n - 1}.json"
        stale, orphaned = [], []
        if previous.exists():
            earlier = json.loads(previous.read_text(encoding="utf-8"))
            stale = [job for job, entry in earlier.get("imports", {}).items()
                     if entry.get("error") == "STALE_RECEIPT"]
            orphaned = earlier.get("orphaned_jobs", [])
        # Attempts that integrated nothing are not research rounds: counting them
        # let six infrastructure failures exhaust a 3-round objective, and the
        # agent closed jev-agent-security-002 with nothing run (2026-11-26).
        completed = 0
        for k in range(1, n):
            path = self.root / "rounds" / f"{k}.json"
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                if not record.get("goal_failed") and any(
                        v.get("integrated") for v in record.get("integrations", {}).values()):
                    completed += 1
            except (OSError, ValueError, AttributeError, TypeError):
                continue  # missing or unreadable evidence never counts as a completed round

        brief = self.config["round_brief"]
        label = "Research round" if brief is None else "Round"
        return (f"{self.config['objective']}\n\n{label} {completed + 1} (attempt {n}; "
                f"{completed} earlier round(s) integrated work, {n - 1 - completed} earlier attempt(s) "
                "produced nothing and do not count as rounds).\n"
                + ("The previous round was INTERRUPTED; nothing was automatically replayed.\n" if interrupted else "")
                + ("STALE_RECEIPT jobs: " + ", ".join(stale) + "; use new job ids for these experiments.\n" if stale else "")
                + ("ORPHANED jobs (they ran, but their request was never integrated, so no results were "
                   "imported): " + ", ".join(orphaned) + "; request these experiments again with new job ids.\n"
                   if orphaned else "")
                + ("For every execute_task with non-empty validation_checks, declare non-empty allowed_paths "
                   "covering only that task's intended writes. Omit allowed_paths for reviews and unchecked tasks.\n"
                   if self.config["require_write_scope"] else "")
                + (self._research_brief(n) if brief is None else brief))

    def _checkout(self, campaign, record=None):
        self._self_heal(campaign)
        if self._git("status", "--porcelain").stdout.strip():
            raise RuntimeError("research repository has existing work; integration paused")
        self._git("switch", campaign["branch"])

    def _self_heal(self, campaign=None):
        # A crash can leave the loop's own uncommitted import temporaries or a
        # partially written results/<job_id>/ behind, which would otherwise block
        # every future checkout. Remove only files the round records prove the
        # loop itself created, only when they are not committed, and only when
        # their bytes still match the hash recorded before the first copy.
        owned = {}
        for round_path in sorted(self.root.glob("rounds/*.json")):
            try:
                record = json.loads(round_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            for job, entry in record.get("imports", {}).items():
                files = entry.get("files") if isinstance(entry, dict) else None
                if not isinstance(files, dict) or not isinstance(job, str) or not JOB_ID.fullmatch(job):
                    continue
                for name, digest in files.items():
                    if isinstance(name, str) and isinstance(digest, str):
                        owned.setdefault(job, {})[name] = digest
        cleanup = []
        changed = []
        for job, names in owned.items():
            for name, digest in names.items():
                try:
                    name = _relative(name)
                except ValueError:
                    continue
                dest = self.repo / "results" / job / name
                for candidate in (dest, dest.with_name("." + dest.name + ".nerelan-import")):
                    rel = candidate.relative_to(self.repo).as_posix()
                    if self._git("cat-file", "-e", "HEAD:" + rel, check=False).returncode == 0:
                        continue
                    if not candidate.exists() and not candidate.is_symlink():
                        continue
                    relative = candidate.relative_to(self.repo)
                    if (any((self.repo / parent).is_symlink() for parent in relative.parents)
                            or candidate.is_symlink() or not candidate.is_file()):
                        changed.append(rel)
                        continue
                    try:
                        current = hashlib.sha256(candidate.read_bytes()).hexdigest()
                    except OSError:
                        changed.append(rel)
                        continue
                    if current != digest:
                        changed.append(rel)
                        continue
                    cleanup.append((rel, candidate))
        if changed:
            reason = ("owned result evidence changed; import recovery paused: modified paths: "
                      + ", ".join(sorted(set(changed))))
            if campaign is None and self.state_path.exists():
                try:
                    campaign = json.loads(self.state_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    campaign = None
            if campaign is not None:
                self._event(campaign, "PAUSED_FAILING", reason, self.state_path)
            raise RuntimeError(reason)
        for rel, candidate in cleanup:
            if self._git("ls-files", "--error-unmatch", "--", rel, check=False).returncode == 0:
                self._git("reset", "-q", "--", rel)
            candidate.unlink()

    def _task_commit(self, link):
        if "commit_sha" in link:
            return link["commit_sha"]
        sha = (link.get("publication") or {}).get("commit_sha", "")
        if sha:
            return sha
        # Agent-team handoffs retain accepted trees as commits without pushing.
        from .artifact_handoff import _load_evidence, ACCEPTED_CATEGORY
        task = self.goals.store.get_task(link["task_id"])
        accepted = _load_evidence(task, ACCEPTED_CATEGORY, task.execution_id)
        if accepted:
            return accepted["commit"]
        observation = self.goals.store.get_latest_durable_run_observation(task.id)
        if observation is not None:
            run = self.goals.store._get_durable_run(observation.run_id)
            if (run.worktree_path and run.execution_id == task.execution_id
                    and run.accepted_checkpoint == "POST_VALIDATION"):
                return self._retain_task_snapshot(task, run)
        return ""

    def _retain_task_snapshot(self, task, run):
        # Native executors deliberately do not commit. Reuse the established
        # temporary-index snapshot, keeping their real HEAD/index untouched.
        from reverse_agent.executor_neutral.core import _snapshot_workspace
        from .functional_validation import git_output
        root = resolve_repository_workspace(task.repository, source_dir=run.worktree_path).repo_dir
        common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
        if git_output(root, *common) != self._git(*common).stdout.strip():
            raise ValueError("task worktree uses a different object store")
        head = git_output(root, "rev-parse", "HEAD")
        if git_output(root, "merge-base", run.repository_base_sha, head) != run.repository_base_sha:
            raise ValueError("task snapshot is outside its approved base")
        _, tree, _, hygiene = _snapshot_workspace(root, run.repository_base_sha)
        if hygiene["exit_code"] != 0:
            raise ValueError("task snapshot failed git diff --check")
        if git_output(root, "rev-parse", head + "^{tree}") == tree:
            return head
        if any(not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", value)
               for value in (task.id, task.execution_id)):
            raise ValueError("invalid task snapshot identity")
        # Content-addressed and deterministic across a crash before journaling.
        env = {key: value for key, value in os.environ.items() if key in {
            "PATH", "Path", "SystemRoot", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR"}}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_AUTHOR_NAME="Nerelan research", GIT_COMMITTER_NAME="Nerelan research",
                   GIT_AUTHOR_EMAIL="research@nerelan.invalid", GIT_COMMITTER_EMAIL="research@nerelan.invalid",
                   GIT_AUTHOR_DATE="2000-01-01T00:00:00+00:00", GIT_COMMITTER_DATE="2000-01-01T00:00:00+00:00")
        sha = self._git("-c", "commit.gpgSign=false",
                        "commit-tree", tree, "-p", head, "-m",
                        f"Research task {task.id}: {task.execution_id}", env=env).stdout.strip()
        campaign_ref = hashlib.sha256(self.config["campaign_id"].encode()).hexdigest()
        ref = f"refs/nerelan/research/{campaign_ref}/{task.id}/{task.execution_id}"
        existing = self._git("rev-parse", "--verify", ref, check=False).stdout.strip()
        if existing and existing != sha:
            raise ValueError("task snapshot changed after retention")
        if not existing:
            self._git("update-ref", ref, sha, "0" * 40)
        return sha

    def _integrate(self, campaign, record, path):
        log_file = self.config["log_file"]
        if record.get("merging"):
            task_id = record["merging"]
            merge_head = self._git("rev-parse", "--verify", "MERGE_HEAD", check=False).stdout.strip()
            if (merge_head == record.get("merge_sha") and
                    self._git("rev-parse", "HEAD").stdout.strip() == record.get("base_" + task_id) and
                    self._git("branch", "--show-current").stdout.strip() == campaign["branch"]):
                self._git("merge", "--abort")
                record["integrations"][record.pop("merging")] = {"error": "interrupted conflicting merge"}
                self._save(record, path)
        self._checkout(campaign, record)
        for task in record.get("tasks", []):
            if self._stop.is_set():
                return
            task_id = task["task_id"]
            if task_id in record["integrations"] or task["status"] not in INTEGRABLE_TASK_STATES:
                continue
            sha = self._task_commit(task)
            if not re.fullmatch(r"[0-9a-f]{40}", sha):
                record["integrations"][task_id] = {"error": task.get("commit_error", "completed task has no commit evidence")}
                self._save(record, path)
                continue
            # Persist the boundary before merging, so a crash can rediscover added jobs.
            key = "base_" + task_id
            record.setdefault(key, self._git("rev-parse", "HEAD").stdout.strip())
            record["merging"] = task_id
            record["merge_sha"] = sha
            self._save(record, path)
            ancestor = self._git("merge-base", "--is-ancestor", sha, "HEAD", check=False).returncode == 0
            result = None if ancestor else self._git("merge", "--no-ff", "-m",
                f"round {record['number']}: {task_id}", sha, check=False, env=self._commit_env())
            if result is not None and result.returncode:
                if self._git("rev-parse", "--verify", "MERGE_HEAD", check=False).returncode == 0:
                    self._git("merge", "--abort")
                record["integrations"][task_id] = {"error": result.stderr[-2000:] or result.stdout[-2000:]}
            else:
                if log_file and log_file in self._git("diff", "--name-only", "-z", record[key], "HEAD").stdout.split("\0"):
                    record["research_log_updated"] = True
                changed = self._git("diff", "--diff-filter=A", "--name-only", record[key], "HEAD").stdout.splitlines()
                for name in changed:
                    parts = PurePosixPath(name).parts
                    if len(parts) == 4 and parts[:2] == (".nerelan-remote", "outbox") and parts[3] == "job.json":
                        if parts[2].startswith(self._job_prefix(record["number"])) and JOB_ID.fullmatch(parts[2]):
                            record["jobs"] = sorted(set(record["jobs"]) | {parts[2]})
                record["integrations"][task_id] = {"integrated": record[key] != self._git("rev-parse", "HEAD").stdout.strip(), "sha": sha}
            record.pop("merging", None)
            record.pop("merge_sha", None)
            self._save(record, path)
        record.pop("merging", None)
        record["request_commit"] = self._git("rev-parse", "HEAD").stdout.strip()
        log_detail = ""
        if log_file:
            record["research_log_present"] = self._git("cat-file", "-e", f"HEAD:{log_file}", check=False).returncode == 0
            if not record.get("research_log_updated"):
                log_detail = f"; {log_file} was not updated"
        self._event(record, "INTEGRATED", "local task merges finished" + log_detail, path)

    def _import(self, campaign, record, path):
        message = f"round {record['number']}: results"
        if not record.get("import_pending"):
            self._checkout(campaign, record)
            record["import_pending"] = True
            record["import_base"] = self._git("rev-parse", "HEAD").stdout.strip()
            self._save(record, path)
        elif self._git("branch", "--show-current").stdout.strip() != campaign["branch"]:
            raise RuntimeError("research branch changed during import")
        # Reconcile the exact commit boundary, rather than trusting a message alone.
        head = self._git("rev-parse", "HEAD").stdout.strip()
        if head != record["import_base"]:
            if (self._git("log", "-1", "--format=%s").stdout.strip() != message or
                    self._git("rev-parse", "HEAD^").stdout.strip() != record["import_base"]):
                raise RuntimeError("research head changed during import")
            self._event(record, "RESULTS_IMPORTED", "recovered results commit", path)
            return
        paths = []
        for job in record["jobs"]:
            if self._stop.is_set():
                return
            if record["imports"].get(job, {}).get("error"):
                continue
            source = self.broker_root / job
            try:
                receipt = json.loads((source / "receipt.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                receipt = None
            if not self._bound_receipt(record, job, receipt):
                continue
            target = self.repo / "results" / job
            job_paths = []
            try:
                snapshot = self.root / "rounds" / f"{record['number']}-imports" / job
                entry = record["imports"].get(job)
                if entry is None:
                    if target.exists() or target.is_symlink():
                        raise ValueError("result destination already exists")
                    receipt = json.loads((source / "receipt.json").read_text(encoding="utf-8"))
                    if not self._bound_receipt(record, job, receipt):
                        continue
                    files = {"receipt.json": None}
                    if receipt["state"] != "REJECTED":
                        if not (source / "manifest.json").exists():
                            raise ValueError("collection manifest missing")
                        manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
                        files["manifest.json"] = None
                        for item in manifest["files"]:
                            name = _relative(item["path"])
                            if name not in {"stdout.log", "stderr.log"} and not name.startswith("outputs/"):
                                raise ValueError("unexpected manifest path")
                            if PurePosixPath(name).name.endswith(".nerelan-import"):
                                raise ValueError("reserved import temporary filename")
                            if name in files:
                                raise ValueError("duplicate manifest path")
                            files[name] = item
                    hashes = {}
                    # Freeze and verify every file before touching the repository.
                    for name, item in files.items():
                        candidate = source / name
                        if candidate.is_symlink() or any(p.is_symlink() for p in candidate.parents):
                            raise ValueError("symlink in result")
                        data = candidate.read_bytes()
                        digest = hashlib.sha256(data).hexdigest()
                        if item is not None and (digest != item["sha256"] or len(data) != item["size"]):
                            raise ValueError("manifest mismatch: " + name)
                        dest = snapshot / name
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(data)
                        hashes[name] = digest
                    entry = record["imports"][job] = {"files": hashes}
                    self._save(record, path)  # Ownership recorded before first destination write.
                frozen_receipt = json.loads((snapshot / "receipt.json").read_bytes())
                if not self._bound_receipt(record, job, frozen_receipt):
                    continue
                for name, digest in entry["files"].items():
                    dest = target / name
                    if dest.is_symlink() or any(p.is_symlink() for p in dest.parents):
                        raise ValueError("symlink in destination")
                    data = (snapshot / name).read_bytes()
                    if hashlib.sha256(data).hexdigest() != digest:
                        raise ValueError("snapshot mismatch")
                    if dest.exists() and hashlib.sha256(dest.read_bytes()).hexdigest() != digest:
                        raise ValueError("result destination changed")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if not dest.exists():
                        temporary = dest.with_name("." + dest.name + ".nerelan-import")
                        if temporary.is_symlink():
                            raise ValueError("symlink in import temporary file")
                        # This name is reserved beneath an initially absent job
                        # directory, after durable ownership of its files is saved.
                        with temporary.open("wb") as stream:
                            stream.write(data)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(temporary, dest)
                    if hashlib.sha256(dest.read_bytes()).hexdigest() != digest:
                        raise ValueError("copied manifest mismatch")
                    job_paths.append(dest.relative_to(self.repo).as_posix())
                entry["imported"] = True
                paths.extend(job_paths)
            except (OSError, ValueError, KeyError) as exc:
                record["imports"][job] = {**record["imports"].get(job, {}), "error": str(exc)}
        if paths:
            # Evidence must stay byte-exact in every checkout: under core.autocrlf (Git for
            # Windows' default) task worktrees otherwise receive CRLF copies that no longer
            # match their manifests. Written before `git add` so it also governs this add.
            attributes = self.repo / "results" / ".gitattributes"
            if attributes.is_symlink():
                raise RuntimeError("results/.gitattributes is a symlink; results commit paused")
            if not attributes.exists():
                attributes.write_bytes(RESULTS_ATTRIBUTES)
            elif attributes.read_bytes() != RESULTS_ATTRIBUTES:
                raise RuntimeError("results/.gitattributes would alter evidence bytes; results commit paused")
            if self._git("cat-file", "-e", "HEAD:results/.gitattributes", check=False).returncode:
                paths.append("results/.gitattributes")
            self._git("add", "-f", "--", *paths)
            staged = self._git("diff", "--cached", "--name-only").stdout.splitlines()
            if set(staged) != set(paths):
                raise RuntimeError("unrelated staged files; results commit paused")
            self._save(record, path)
            self._git("commit", "-m", message, env=self._commit_env())
        self._event(record, "RESULTS_IMPORTED", "broker evidence import finished", path)


class MultiResearchLoop:
    """Coordinate multiple ResearchLoop instances for distinct repositories."""

    def __init__(self, loops):
        self.loops = list(loops)
        repos = [loop.config["repository"] for loop in self.loops]
        if len(set(repos)) != len(repos):
            raise ValueError("duplicate repository across configured research campaigns")
        # Goal idempotency keys and broker job ids derive from campaign_id alone, so two
        # campaigns sharing it would collide even with distinct state directories.
        ids = [loop.config["campaign_id"] for loop in self.loops]
        prefixes = [loop._job_prefix(1) for loop in self.loops]
        if len(set(ids)) != len(ids) or len(set(prefixes)) != len(prefixes):
            raise ValueError("duplicate campaign_id or job prefix across configured research campaigns")

    def start(self):
        for loop in self.loops:
            loop.start()

    def stop(self):
        for loop in reversed(self.loops):
            loop.stop()

    def tick(self):
        for loop in self.loops:
            loop.tick()


def configured_loop(*, goal_service, planner, broker=None, admit=None):
    raw = os.environ.get(ENV_CAMPAIGN, "")
    paths = [item.strip() for item in raw.split(os.pathsep) if item.strip()]
    if not paths:
        return None
    profile = broker.profile if broker else None
    loops = [
        ResearchLoop(path, goal_service=goal_service, planner=planner, remote_profile=profile,
                     broker_root=profile.local_root if profile else None, admit=admit)
        for path in paths
    ]
    return loops[0] if len(loops) == 1 else MultiResearchLoop(loops)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["status"])
    parser.add_argument("--campaign", required=True)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    config = load_campaign(args.campaign)
    root = Path(config["state_dir"]) / config["campaign_id"]
    state = json.loads((root / "state.json").read_text(encoding="utf-8")) if (root / "state.json").exists() else {"state": "NOT_STARTED"}
    if "round" in state:
        current = root / "rounds" / f"{state['round']}.json"
        if current.exists():
            state["current_round"] = json.loads(current.read_text(encoding="utf-8"))
    if args.json:
        print(json.dumps(state, indent=2))
    else:
        print(state["state"], "round", state.get("round", "-"),
              state.get("current_round", {}).get("state", ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
