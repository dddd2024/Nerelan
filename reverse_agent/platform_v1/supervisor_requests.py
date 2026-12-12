"""Supervisor requests served by the running host (Owner decision 2026-11-10).

A supervising agent on the Owner's machine can ask the running host to draft Goals
from one sentence, run the Owner-window preflight, and activate a window, without
the launcher's client session and without a terminal:

    python -m reverse_agent.platform_v1.supervisor_requests --state-dir DIR draft \
        --text "#1411 #1412" --repository owner/repo --preset day
    python -m reverse_agent.platform_v1.supervisor_requests --state-dir DIR preflight \
        --preset day --goal G1 --goal G2
    python -m reverse_agent.platform_v1.supervisor_requests --state-dir DIR activate \
        --preset day --goal G1 --goal G2 --card-digest <from preflight>
    python -m reverse_agent.platform_v1.supervisor_requests --state-dir DIR admit \
        --preset day --goal G1 --goal G2

With a continuous preset, ``--separate-run`` (on both) opens a run beside the active
ones and ``--append-to-window W1`` names the run to join; neither joins a matching run.

``admit`` (#1893) is ``preflight`` and ``activate`` in one request: the host computes
the scope and route preview once, digest-confirms it and admits. ``preflight`` stays
for read-only inspection.

Owner decision 2026-11-14 lets an external agent operate the host as the Owner can in
the client, behind the same switch:

    python -m reverse_agent.platform_v1.supervisor_requests --state-dir DIR status [--goal G1]
    python -m reverse_agent.platform_v1.supervisor_requests --state-dir DIR stop_window \
        --window W1 --reason "why"
    python -m reverse_agent.platform_v1.supervisor_requests --state-dir DIR retry_step \
        --goal G1 --step implement --revision 3 [--binding B]
    python -m reverse_agent.platform_v1.supervisor_requests --state-dir DIR reconcile_operation \
        --operation op-1 --reason "process gone, no reply saved" [--requested-by NAME]
    python -m reverse_agent.platform_v1.supervisor_requests --state-dir DIR reconcile_publication \
        --task T1 [--goal G1] [--window W1] --reason "why" [--requested-by NAME]

``status`` only reads (like the client, it may mark an overdue window expired). ``stop_window`` is the client's stop (it also revokes standing
renewal). ``retry_step`` is the Owner retry of decision 2026-11-12 A, with its rules:
only inside the Goal's active window, never past its bounds.

``reconcile_publication`` settles one archived PENDING publication receipt whose
retained artifact already landed on its remote goal branch. It reads that branch and
moves the receipt only: it never pushes, never opens or alters a Draft PR and never
changes a Goal or Task outcome.

The command writes ``<id>.request.json`` into ``supervisor_requests/`` beside the task
store and waits for ``<id>.result.json``. The host removes a request before acting on
it, so a request runs at most once.

What it is and is not:

- Off unless the Owner's ``owner_window_settings.json`` says
  ``"supervisor_activation": true``. The host reads that when it starts: turning it
  on needs a host restart, turning it off works at once. Strict ``terminal``
  confirmation refuses activation.
- Bounds are never in the request. A request names a preset; the host computes the
  window from it, so a supervisor gets the trial/day/week bounds (as the Owner's
  ``owner_window_presets.json`` may have changed them) or nothing.
- Activation runs the same admission as the confirmation card: the digest of the
  preflight must match the scope read now, one atomic commit, one receipt per Goal.
  The receipt records that a supervisor asked, and who it said it was.
- It authenticates nobody. Any process running as this OS user can write the file;
  the Owner accepted that when turning the setting on.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from typing import Any

from .autonomy import window_to_dict
from .run_store import TaskStoreError

LOG = logging.getLogger(__name__)
DIRECTORY = "supervisor_requests"
POLL_SECONDS = 3.0
MAX_REQUEST_BYTES = 64 * 1024
MAX_REQUESTS_PER_POLL = 20
KEPT_RESULTS = 50
TAKEN_GRACE_SECONDS = 900.0
_ID = re.compile(r"[a-z0-9]{8,32}")
_REQUEST, _RESULT = ".request.json", ".result.json"
_FIELDS = {
    # binding_ref (optional, Owner 2026-12-09): pin every task of the drafted Goals to one route.
    "draft": {"action", "text", "repository", "preset", "binding_ref"},
    "preflight": {"action", "goal_ids", "preset", "separate_run", "append_to_window"},
    "activate": {"action", "goal_ids", "preset", "card_digest", "requested_by", "separate_run", "append_to_window"},
    # #1893: one-request admission; the host computes scope and route preview once.
    "admit": {"action", "goal_ids", "preset", "requested_by", "separate_run", "append_to_window"},
    # Owner decision 2026-11-14: an external agent may also read state, stop a window
    # and retry a stopped step, as the Owner can in the client.
    "status": {"action", "goal_id"},
    "stop_window": {"action", "window_id", "reason"},
    "pause_dispatch": {"action", "reason"},
    "resume_dispatch": {"action"},
    "retry_step": {"action", "goal_id", "step", "revision", "binding_ref"},
    # #1597: settle one PENDING external operation evidence cannot settle, recording who and why.
    "reconcile_operation": {"action", "operation_id", "reason", "requested_by"},
    # Settle one archived PENDING publication receipt whose artifact already
    # landed on its remote goal branch: receipt-only, never a push or a PR.
    "reconcile_publication": {"action", "task_id", "goal_id", "window_id", "reason", "requested_by"},
}
# #1881: these can take minutes (route preview, admission). The watcher thread runs
# them one at a time on a worker so status, stop and retry requests are not queued
# behind them.
SLOW_ACTIONS = frozenset({"draft", "preflight", "activate", "admit", "reconcile_publication"})
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
STATUS_GOALS = 20


def _write_atomic(path: Path, document: Any) -> None:
    temporary = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        temporary.write_text(json.dumps(document, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


class SupervisorRequests:
    """Polls the request directory and answers each request once."""

    def __init__(self, host: Any, *, poll_seconds: float = POLL_SECONDS) -> None:
        self._host = host
        self._poll_seconds = poll_seconds
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._enabled_at_start: bool | None = None
        self._worker: threading.Thread | None = None

    def directory(self) -> Path | None:
        state_path = getattr(self._host._store, "_state_path", None)
        return Path(state_path).parent / DIRECTORY if state_path else None

    def _latched(self) -> bool:
        """The Owner's switch as it was when this watcher first looked (host start).

        A task running later as the same OS user cannot turn the feature on by
        editing the settings file; the live check in the admission can still turn it off.
        """
        if self._enabled_at_start is None:
            try:
                self._enabled_at_start = self._host._owner_window_admission.supervisor_enabled()
            except TaskStoreError:
                self._enabled_at_start = False
        return self._enabled_at_start

    def enabled_at_start(self) -> bool:
        """True only if the switch was on when this watcher latched it at host start.

        Never latches by itself: a caller that runs before start() is refused.
        """
        return self._enabled_at_start is True

    def start(self) -> None:
        if self._thread is not None or self.directory() is None:
            return
        self._latched()
        # One event per thread: a thread that outlived stop() can never be revived by a later start().
        self._stop = stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(stop,), name="supervisor-requests", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        stop, self._stop = self._stop, None
        thread, self._thread = self._thread, None
        if stop is not None:
            stop.set()
        if thread is not None:
            thread.join(timeout=5)
        worker = self._worker
        if worker is not None:
            # A slow request already taken still writes its answer; wait briefly for it.
            worker.join(timeout=5)

    def _run(self, stop: threading.Event) -> None:
        while not stop.wait(self._poll_seconds):
            try:
                self.poll_once(background=True)
            except Exception:  # noqa: BLE001 - the watcher must outlive one bad poll
                LOG.exception("supervisor request poll failed")

    def poll_once(self, *, background: bool = False) -> int:
        """Answer the waiting requests; returns how many were answered in this call.

        With ``background`` (the watcher thread), a slow request is handed to one
        worker thread and answered when it finishes; while that worker is busy the
        next slow request stays in the directory for a later poll (#1881).
        """
        directory = self.directory()
        if directory is None or not directory.is_dir():
            return 0
        answered = taken = 0
        for path in sorted(directory.glob(f"*{_REQUEST}")):
            if taken >= MAX_REQUESTS_PER_POLL:
                break
            name = path.name[:-len(_REQUEST)]
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                raw = path.read_bytes() if path.stat().st_size <= MAX_REQUEST_BYTES else None
                slow = background and _ID.fullmatch(name) is not None and _action(raw) in SLOW_ACTIONS
                if slow and self._worker is not None and self._worker.is_alive():
                    continue  # one slow request at a time; this one waits in place
                path.unlink()  # before acting: a request runs at most once
            except OSError:
                continue
            taken += 1
            if not _ID.fullmatch(name):
                continue
            if slow:
                self._worker = threading.Thread(target=self._respond, args=(directory, name, raw),
                                                name="supervisor-requests-slow", daemon=True)
                self._worker.start()
                continue
            answered += self._respond(directory, name, raw)
        return answered

    def _respond(self, directory: Path, name: str, raw: bytes | None) -> int:
        answer = self._answer(raw)
        try:
            _write_atomic(directory / f"{name}{_RESULT}", answer)
        except OSError:
            # The action may already have happened (a window may be active): say so in the log.
            LOG.exception("supervisor request %s: result not written; outcome ok=%s action=%s",
                          name, answer.get("ok"), answer.get("action"))
            return 0
        self._prune(directory)
        return 1

    @staticmethod
    def _prune(directory: Path) -> None:
        dated = []
        for item in directory.glob(f"*{_RESULT}"):
            try:
                dated.append((item.stat().st_mtime, item))
            except OSError:
                continue
        for _, stale in sorted(dated, key=lambda pair: pair[0])[:-KEPT_RESULTS]:
            try:
                stale.unlink()
            except OSError:
                pass

    def _answer(self, raw: bytes | None) -> dict[str, Any]:
        action = ""
        try:
            if raw is None:
                raise TaskStoreError("supervisor_request_too_large")
            try:
                payload = json.loads(raw.decode("utf-8-sig"))
            except (ValueError, UnicodeDecodeError, RecursionError) as exc:
                raise TaskStoreError("supervisor_request_invalid") from exc
            if (not isinstance(payload, dict) or not isinstance(payload.get("action"), str)
                    or payload["action"] not in _FIELDS):
                raise TaskStoreError("supervisor_request_invalid")
            action = payload["action"]
            if set(payload) - _FIELDS[action]:
                raise TaskStoreError("supervisor_request_invalid")
            admission = self._host._owner_window_admission
            if not self._latched() or not admission.supervisor_enabled():
                raise TaskStoreError("owner_window_supervisor_activation_disabled")
            if action == "draft":
                text, repository, preset, binding_ref = (payload.get(key, "") for key in
                                                         ("text", "repository", "preset", "binding_ref"))
                if not all(isinstance(value, str) for value in (text, repository, preset, binding_ref)):
                    raise TaskStoreError("supervisor_request_invalid")
                result = self._host._quick_start().draft(text, repository, preset=preset,
                                                         pin=self._pin(binding_ref) if binding_ref else None)
            elif action == "preflight":
                goal_ids = payload.get("goal_ids")
                result = admission.preflight(goal_ids, **admission.supervisor_request(goal_ids, payload.get("preset")),
                                             **_run_choice(payload))
            elif action == "activate":
                result = window_to_dict(admission.admit_from_supervisor(
                    payload.get("goal_ids"), preset=payload.get("preset"),
                    card_digest=payload.get("card_digest"), requested_by=payload.get("requested_by", ""),
                    **_run_choice(payload)))
            elif action == "admit":
                result = window_to_dict(admission.admit_once_from_supervisor(
                    payload.get("goal_ids"), preset=payload.get("preset"),
                    requested_by=payload.get("requested_by", ""), **_run_choice(payload)))
            elif action == "status":
                result = self._status(payload.get("goal_id", ""))
            elif action == "stop_window":
                window_id, reason = payload.get("window_id"), payload.get("reason", "")
                if not _ref(window_id) or not isinstance(reason, str):
                    raise TaskStoreError("supervisor_request_invalid")
                label = _printable(reason)[:160]
                result = window_to_dict(self._host._control_store.stop_window(
                    window_id, reason="supervisor_stopped" + (f": {label}" if label else "")))
            elif action == "pause_dispatch":
                reason = payload.get("reason", "")
                if not isinstance(reason, str):
                    raise TaskStoreError("supervisor_request_invalid")
                coordinator = getattr(self._host, "_coordinator", None)
                if coordinator is None:
                    raise TaskStoreError("coordinator_unavailable")
                self._host._control_store.set_planning_paused(True)
                coordinator.stop(timeout=0.0)
                result = {**self._dispatch_status(coordinator), **({"reason": _printable(reason)[:160]} if _printable(reason) else {})}
            elif action == "reconcile_operation":
                operation_id, reason = payload.get("operation_id"), payload.get("reason", "")
                requested_by = payload.get("requested_by", "")
                if not (_ref(operation_id) and isinstance(reason, str) and isinstance(requested_by, str)):
                    raise TaskStoreError("supervisor_request_invalid")
                result = self._host._goal_service.owner_reconcile_operation(
                    operation_id, reason=_printable(reason), requested_by=_printable(requested_by))
            elif action == "reconcile_publication":
                task_id = payload.get("task_id")
                goal_id, window_id = payload.get("goal_id", ""), payload.get("window_id", "")
                reason, requested_by = payload.get("reason", ""), payload.get("requested_by", "")
                if not (_ref(task_id) and isinstance(goal_id, str) and isinstance(window_id, str)
                        and isinstance(reason, str) and isinstance(requested_by, str)):
                    raise TaskStoreError("supervisor_request_invalid")
                publication = getattr(self._host, "_publication_controller", None)
                if publication is None:
                    raise TaskStoreError("publication_controller_unavailable")
                result = publication.reconcile_pending_publication(
                    task_id, goal_id=goal_id, window_id=window_id,
                    requested_by=_printable(requested_by), reason=_printable(reason))
            elif action == "resume_dispatch":
                coordinator = getattr(self._host, "_coordinator", None)
                if coordinator is None:
                    raise TaskStoreError("coordinator_unavailable")
                coordinator.start()
                if coordinator.status()["lifecycle"] in {"RUNNING", "RECOVERING"}:
                    self._host._control_store.set_planning_paused(False)
                result = self._dispatch_status(coordinator)
            else:
                goal_id, step = payload.get("goal_id"), payload.get("step")
                revision, binding_ref = payload.get("revision"), payload.get("binding_ref", "")
                if not (_ref(goal_id) and _ref(step) and type(revision) is int and isinstance(binding_ref, str)
                        and (not binding_ref or _ref(binding_ref))):
                    raise TaskStoreError("supervisor_request_invalid")
                goals = self._host._goal_service
                goals.owner_retry(goal_id, step, expected_revision=revision, binding_ref=binding_ref)
                result = self._goal_summary(goals.control_store.get_goal(goal_id))
            return {"ok": True, "action": action, "result": result}
        except TaskStoreError as exc:
            return {"ok": False, "action": action, "error": str(exc)}
        except Exception:  # noqa: BLE001 - reported as a fixed code, details in the host log
            LOG.exception("supervisor request failed (action=%s)", action)
            return {"ok": False, "action": action, "error": "supervisor_request_failed"}


    def _goal_summary(self, goal: Any) -> dict[str, Any]:
        """What a supervisor needs to act on a Goal: its state, revision and each step's current task.

        Steps are the current revision's links; a retry rewrites a link in place, so tries are
        counted from the escalation history of that revision.
        """
        control = self._host._control_store
        retries: dict[str, int] = {}
        for item in control.list_task_escalations(goal.id):
            if item.get("goal_revision") == goal.revision:
                key = str(item.get("plan_task_id"))
                retries[key] = retries.get(key, 0) + 1
        steps = {}
        review_outlook = None
        for row in control.list_goal_tasks(goal.id):
            events = control.task_store.get_events(row["task_id"])
            selected = next((event.metadata for event in reversed(events) if event.type == "MODEL_SELECTED"
                             and (event.metadata.get("binding_ref") or event.metadata.get("review_outlook"))), {})
            outlook = selected.get("review_outlook")
            if outlook and (review_outlook is None or
                    {"ready": 0, "held": 1, "none": 2}.get(outlook.get("state"), 0) >
                    {"ready": 0, "held": 1, "none": 2}.get(review_outlook.get("state"), 0)):
                review_outlook = outlook
            steps[str(row["plan_task_id"])] = {
                "step": str(row["plan_task_id"]), "task_id": row["task_id"], "status": row["status"],
                "failure": row["failure_classification"] or "", "tries": 1 + retries.get(str(row["plan_task_id"]), 0),
                **({"review_outlook": outlook} if outlook else {})}
        planned = [str(item.get("id")) for item in goal.tasks if isinstance(item, dict)]
        result = {"id": goal.id, "title": goal.title, "status": goal.status, "revision": goal.revision,
                  "window_id": goal.window_id or "", "updated_at": goal.updated_at,
                  "steps": [steps.get(step, {"step": step, "status": "NOT_STARTED", "tries": 0}) for step in planned]
                  + [entry for key, entry in steps.items() if key not in planned]}
        if review_outlook:
            result["review_outlook"] = review_outlook
        return result

    def _pin(self, binding_ref: str) -> tuple[str, str]:
        """(executor_kind, binding_ref) for a pinned draft: an enabled binding of a task executor.

        Admission still decides whether the route may run (runnable, quota, paid_api excluded).
        """
        if not _ref(binding_ref):
            raise TaskStoreError("supervisor_request_invalid")
        try:
            binding = self._host._store.get_binding_public(binding_ref)
        except (KeyError, ValueError) as exc:
            raise TaskStoreError("supervisor_draft_binding_unknown") from exc
        executor = str(binding.get("executor_id") or "")
        if not binding.get("enabled", True) or executor not in {"opencode", "codex", "claude_code"}:
            raise TaskStoreError("supervisor_draft_binding_not_usable")
        return executor, binding_ref

    def _dispatch_status(self, coordinator: Any) -> dict[str, Any]:
        status = {**coordinator.status(), **self._host._control_store.planning_dispatch_status()}
        # Maintenance callers already wait for STOPPED. The coordinator thread
        # can finish before an independently admitted planning job settles.
        if status["planning_paused"] and status["inflight_planner_count"] and status["lifecycle"] == "STOPPED":
            status["lifecycle"] = "DRAINING"
        return status

    def _status(self, goal_id: Any) -> dict[str, Any]:
        """Read-only: the active windows and the recent Goals, or one Goal with its retry options."""
        control = self._host._control_store
        active = [window_to_dict(window) for window in control.active_windows()]
        windows = {"active_window": active[-1] if active else None, "active_windows": active}
        coordinator = getattr(self._host, "_coordinator", None)
        coord_status = self._dispatch_status(coordinator) if coordinator is not None else None
        monitor = getattr(self._host, "_pool_monitor", None)
        read_offer_watch = getattr(monitor, "cached_public_offer_watch", None)
        offer_watch = (read_offer_watch() if callable(read_offer_watch)
                       else {"state": "UNKNOWN", "checked_at": None, "leads": []})
        runtime = {"coordinator": coord_status, "codex_offer_watch": offer_watch}
        if goal_id:
            if not _ref(goal_id):
                raise TaskStoreError("supervisor_request_invalid")
            goal = control.get_goal(goal_id)
            return {**windows, **runtime,
                    "goal": self._goal_summary(goal), "retry": self._host._goal_service.retry_options(goal.id)}
        goals = control.list_goals(limit=STATUS_GOALS)
        return {**windows, **runtime, "goals": [self._goal_summary(goal) for goal in goals]}


def _run_choice(payload: dict[str, Any]) -> dict[str, Any]:
    """Which continuous run the Goals go to: a separate one, a named one, or (neither) the default."""
    separate_run, append_to_window = payload.get("separate_run", False), payload.get("append_to_window", "")
    if type(separate_run) is not bool or append_to_window != "" and not _ref(append_to_window):
        raise TaskStoreError("supervisor_request_invalid")
    return {"separate_run": separate_run, "append_to_window": append_to_window}


def _action(raw: bytes | None) -> Any:
    """The request's action, or None when it cannot be read; ``_answer`` reports why."""
    try:
        payload = json.loads(raw.decode("utf-8-sig")) if raw is not None else None
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    action = payload.get("action") if isinstance(payload, dict) else None
    return action if isinstance(action, str) else None


def _ref(value: Any) -> bool:
    return isinstance(value, str) and bool(_REF.fullmatch(value))


def _printable(text: str) -> str:
    return "".join(char for char in text if char.isprintable()).strip()


def submit(state_dir: str | Path, payload: dict[str, Any], *, wait_seconds: float = 300.0,
           poll_seconds: float = 1.0, taken_grace_seconds: float = TAKEN_GRACE_SECONDS) -> dict[str, Any]:
    """Write one request beside the task store and wait for the host's answer.

    If nothing answers in time the request is withdrawn. If the host has already
    taken it, it may still act: this keeps waiting for a bounded grace period and,
    failing that, says the outcome is pending and where the result will appear,
    never that nothing happened.
    """
    root = Path(state_dir)
    if not root.is_dir():
        return {"ok": False, "action": payload.get("action", ""), "error": "supervisor_state_dir_missing"}
    directory = root / DIRECTORY
    directory.mkdir(exist_ok=True)
    name = secrets.token_hex(8)
    request, result = directory / f"{name}{_REQUEST}", directory / f"{name}{_RESULT}"
    _write_atomic(request, payload)

    def answer() -> dict[str, Any] | None:
        try:
            document = json.loads(result.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(document, dict):
            return {"ok": False, "error": "supervisor_result_invalid", "request_id": name}
        return {**document, "request_id": name}

    def wait(seconds: float) -> dict[str, Any] | None:
        deadline = time.monotonic() + seconds
        while True:
            found = answer()
            if found is not None or time.monotonic() >= deadline:
                return found
            time.sleep(poll_seconds)

    found = wait(wait_seconds)
    if found is not None:
        return found
    try:
        request.unlink()
        withdrawn = True
    except FileNotFoundError:
        withdrawn = False  # the host took it and may be acting on it now
    except OSError:
        if request.exists():  # still waiting and we could not remove it: it may run later
            return {"ok": False, "action": payload.get("action", ""), "request_id": name,
                    "error": "supervisor_request_not_withdrawn", "request_path": str(request)}
        withdrawn = False
    if withdrawn:
        return answer() or {"ok": False, "action": payload.get("action", ""), "request_id": name,
                            "error": "supervisor_request_unanswered"}
    return wait(taken_grace_seconds) or {
        "ok": False, "action": payload.get("action", ""), "request_id": name,
        "error": "supervisor_request_taken_result_pending", "result_path": str(result)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state-dir", default=os.environ.get("REVERSE_AGENT_TASK_DB_DIR", ""),
                        help="directory of the host's task store (default: REVERSE_AGENT_TASK_DB_DIR)")
    parser.add_argument("--wait", type=float, default=300.0, help="seconds to wait for the host")
    parser.add_argument("--grace", type=float, default=TAKEN_GRACE_SECONDS,
                        help="seconds to wait after the host has taken the request")
    actions = parser.add_subparsers(dest="action", required=True)
    draft = actions.add_parser("draft")
    draft.add_argument("--text", required=True)
    draft.add_argument("--repository", required=True)
    draft.add_argument("--preset", default="")
    draft.add_argument("--binding", default="", dest="binding_ref",
                       help="run every task of the drafted Goals on this one binding")
    for name in ("preflight", "activate", "admit"):
        sub = actions.add_parser(name)
        sub.add_argument("--preset", required=True)
        sub.add_argument("--goal", action="append", required=True, dest="goal_ids")
        run = sub.add_mutually_exclusive_group()
        run.add_argument("--separate-run", action="store_true")
        run.add_argument("--append-to-window", default="")
        if name == "activate":
            sub.add_argument("--card-digest", required=True)
        if name in ("activate", "admit"):
            sub.add_argument("--requested-by", default="")
    status = actions.add_parser("status")
    status.add_argument("--goal", default="", dest="goal_id")
    stop = actions.add_parser("stop_window")
    stop.add_argument("--window", required=True, dest="window_id")
    stop.add_argument("--reason", default="")
    pause = actions.add_parser("pause_dispatch")
    pause.add_argument("--reason", default="")
    actions.add_parser("resume_dispatch")
    reconcile = actions.add_parser("reconcile_operation")
    reconcile.add_argument("--operation", required=True, dest="operation_id")
    reconcile.add_argument("--reason", required=True)
    reconcile.add_argument("--requested-by", default="")
    reconcile_publication = actions.add_parser("reconcile_publication")
    reconcile_publication.add_argument("--task", required=True, dest="task_id")
    reconcile_publication.add_argument("--goal", default="", dest="goal_id")
    reconcile_publication.add_argument("--window", default="", dest="window_id")
    reconcile_publication.add_argument("--reason", required=True)
    reconcile_publication.add_argument("--requested-by", default="")
    retry = actions.add_parser("retry_step")
    retry.add_argument("--goal", required=True, dest="goal_id")
    retry.add_argument("--step", required=True)
    retry.add_argument("--revision", required=True, type=int)
    retry.add_argument("--binding", default="", dest="binding_ref")
    args = parser.parse_args(argv)
    if not args.state_dir:
        parser.error("--state-dir or REVERSE_AGENT_TASK_DB_DIR is required")
    payload = {key: value for key, value in vars(args).items() if key not in {"state_dir", "wait", "grace"}
               and (value or key not in {"separate_run", "append_to_window"})}
    answer = submit(args.state_dir, payload, wait_seconds=args.wait, taken_grace_seconds=args.grace)
    _write_stdout(json.dumps(answer, ensure_ascii=False, indent=1) + "\n")
    return 0 if answer.get("ok") else 1


def _write_stdout(text: str) -> None:
    """Write UTF-8 bytes, whatever the console code page or redirected file encoding."""
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(text.encode("utf-8"))
        buffer.flush()
    else:
        sys.stdout.write(text)
        sys.stdout.flush()


if __name__ == "__main__":
    raise SystemExit(main())
