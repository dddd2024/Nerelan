"""Crash-resumable coordinator for explicitly activated autonomous windows."""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import asdict
import inspect
import logging
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time
import uuid
from typing import Any, Callable, Iterator, Mapping

from .autonomy import AutonomyService
from .control_store import CatalogQuotaAdmission, PlatformControlStore, TERMINAL_TASK_STATES
from .durable_execution import DurableExecutionService, DurableResumeError
from .model_availability import HOST_VERSION_CHANGED, OWNER_WINDOW_POOL_MISROUTE
from .run_store import ORPHANED_PREPARATION, TaskStore, TaskStoreError, _utc_now, pre_dispatch_interruption
from .task_execution import TaskExecutionOutcome, TaskExecutionService
from .task_runtime import ExecutorRouter
from reverse_agent.architecture.contracts import (
    WorkerAssignment,
    WorkerExecutionResult,
)
from reverse_agent.workflows.team_graph import build_team_graph


_logger = logging.getLogger(__name__)


TaskExecutor = Callable[[str], Any]
DEFAULT_CLAIM_LEASE_MS = 15 * 60 * 1000
_DISPATCH_PERMIT_DENIED = "dispatch_permit_denied"


class _ExecutorDispatchRefused(Exception):
    """The worker could not hand its claim to the executor."""


def execute_with_claim_heartbeat(control_store: PlatformControlStore, *, window_id: str,
                                 task_id: str, owner: str, epoch: int, lease_ms: int,
                                 execute: Callable[[], Any]) -> Any:
    """Renew the admitted epoch for as long as its guarded operation is live."""
    stopped = threading.Event()

    def renew() -> None:
        while not stopped.wait(lease_ms / 3000):
            try:
                if control_store.renew_claim(
                    window_id=window_id, task_id=task_id, owner=owner,
                    epoch=epoch, lease_ms=lease_ms,
                ):
                    continue
                _logger.warning("Coordinator claim renewal fenced: task=%s epoch=%s", task_id, epoch)
            except Exception:
                _logger.exception("Coordinator claim renewal failed: task=%s epoch=%s", task_id, epoch)
            return

    thread = threading.Thread(target=renew, name="coordinator-claim-renewal", daemon=True)
    thread.start()
    try:
        return execute()
    finally:
        stopped.set()
        thread.join()


# Durable resume refusals that mean only the host's code identity changed under
# the run (a redeploy), never that the run itself is untrustworthy (#1515).
_HOST_VERSION_REFUSALS = ("authority_sha_mismatch:", "planning_sha_mismatch:")
# A durable resume refusal for a run interrupted before PRE_PLANNER: nothing was
# dispatched, so there is nothing to reconstruct (2026-11-17).
_PRE_DISPATCH_REFUSAL = "pre_pre_planner_no_reconstruction_path:"
# Host faults, never evidence about the account or model that was routed.
_HOST_CLOSED_CLASSES = frozenset({HOST_VERSION_CHANGED, ORPHANED_PREPARATION, OWNER_WINDOW_POOL_MISROUTE})

# Upper bound on any idle wait: a new goal, claim or receipt must never wait
# longer than this for the next poll, even if a quota window resets in hours.
IDLE_WAIT_CAP_SECONDS = 60.0
# An unchanged stuck goal is re-examined at most this often by the reconcile sweep (#1473).
SWEEP_REPEAT_SECONDS = 900.0
# Only delegate a long idle wait to Magpie's own `quota wait`; below this it is
# cheaper to just poll. The upper bound keeps one delegated wait from outliving
# a stop request by more than a minute (cancellation polls every 0.2 s).
QUOTA_WAIT_MIN_SECONDS = 60.0
QUOTA_WAIT_MAX_SECONDS = 3600.0
# A dated quota hold is rechecked at most this often before its reset: an earlier
# reset or fresher reading still wakes it, but not every ~6 s tick (#1575: each
# tick re-authorized, re-read Magpie and wrote a receipt for a hold whose end was known).
QUOTA_HOLD_RECHECK_SECONDS = 300.0
# Retries one post-upgrade sweep batch may start; a full batch continues next tick.
UPGRADE_SWEEP_BATCH = 10


def _quota_hold_until(message: str, now: float) -> float | None:
    """The future reset a ``QUOTA_WAIT:<ISO time>`` hold names, else None."""
    from datetime import datetime
    stamp = message.split(":", 1)[1] if message.startswith("QUOTA_WAIT:") else ""
    try:
        until = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
    return until if math.isfinite(until) and until > now else None
REEVALUATE_POLL_SECONDS = 5.0


class _AnySet:
    """``is_set`` over several events, for a wait that any of them may cancel."""

    def __init__(self, *events: threading.Event) -> None:
        self._events = events

    def is_set(self) -> bool:
        return any(event.is_set() for event in self._events)



def _failure_detail(exc: BaseException) -> str:
    """Resume refusals are host-generated codes worth keeping; other text stays out (#1322)."""
    if isinstance(exc, DurableResumeError) and str(exc):
        return f"{type(exc).__name__}:{str(exc)[:300]}"
    return type(exc).__name__


class UnattendedCoordinator:
    """Runs queued Goal tasks without duplicating or bypassing policy checks.

    The loop is inert until both the trusted host enables it and an owner has
    activated a bounded window. Atomic claims live in SQLite, so a restarted
    coordinator can safely continue after durable-run reconciliation.
    """

    _recovering: bool = False
    _skip_sweep_thread: int | None = None
    disk_guard: Any | None = None
    _disk_hold: bool = False
    _disk_waiting: tuple[str, ...] = ()
    # The window each running task was claimed in, and the one served last (#1552).
    _active_task_windows: Mapping[str, str] = {}
    _last_served_window: str = ""
    dispatch_permit: Callable[[], bool] | None = None

    def __init__(
        self,
        *,
        store: TaskStore,
        control_store: PlatformControlStore,
        autonomy: AutonomyService,
        router: ExecutorRouter,
        workspace_root: str | Path,
        binding_resolver: Any | None = None,
        lease_provider: Any | None = None,
        execution_authority_sha: str = "",
        planning_sha: str = "",
        host_code_version: str = "",
        task_executor: TaskExecutor | None = None,
        poll_interval: float = 1.0,
        reconcile_interval: float = 60.0,
        claim_lease_ms: int = DEFAULT_CLAIM_LEASE_MS,
        owner: str | None = None,
        goal_escalator: Any | None = None,
        quota_preparer: Any | None = None,
        quota_rerouter: Any | None = None,
        dispatch_settler: Callable[[str, bool], None] | None = None,
        account_feedback: Any | None = None,
        idle_wait_hint: Any | None = None,
        quota_wait_target: str | None = None,
        landing_loop=None, publication=None, goals=None,
        conflict_repairer: Any | None = None,
        disk_guard: Any | None = None,
        usage_reconciler: Callable[[Any], Any] | None = None,
        dispatch_permit: Callable[[], bool] | None = None,
    ) -> None:
        # Local, non-blocking permit for an isolated run. It limits fresh
        # dispatch and does not cancel an executor that has already launched.
        self.dispatch_permit = dispatch_permit
        # check() -> {"hold": bool, ...}; on hold no task is started (nearly full disk).
        self.disk_guard = disk_guard
        # Optional positive-identity usage reconciler invoked before claim finalization (#1531).
        self.usage_reconciler = usage_reconciler
        # goal_id -> escalations; hands FAILED agent_team tasks to stronger agents.
        self.landing_loop = landing_loop
        self.publication = publication
        self.goals = goals
        self.conflict_repairer = conflict_repairer
        self.quota_preparer = quota_preparer
        # goal_id -> moves; quota-held tasks to an equal-or-higher-tier model (#1313 D).
        self.quota_rerouter = quota_rerouter
        # (task_id, claimed) -> None; a prepared dispatch counts against shared-pool
        # rates only when its claim committed (#1533).
        self.dispatch_settler = dispatch_settler
        # (task, success) -> None; per-account feedback for the multi-account brain
        # (cooldown + measured reliability). Optional and best-effort.
        self.account_feedback = account_feedback
        # () -> seconds|None; how long until quota/account capacity plausibly returns.
        # Only consulted on an idle tick, and always bounded by IDLE_WAIT_CAP_SECONDS.
        self.idle_wait_hint = idle_wait_hint
        # Optional provider/account to hand a long idle wait to Magpie's own
        # blocking `quota wait`. None (the default) keeps local polling.
        self.quota_wait_target = quota_wait_target
        self.goal_escalator = goal_escalator
        self.store = store
        self.control_store = control_store
        self.autonomy = autonomy
        self.router = router
        self.workspace_root = str(Path(workspace_root).resolve())
        self.binding_resolver = binding_resolver
        self.lease_provider = lease_provider
        self.execution_authority_sha = execution_authority_sha
        self.planning_sha = planning_sha
        self.host_code_version = host_code_version
        self.task_executor = task_executor
        self._attempt_clock = time.monotonic
        self.poll_interval = max(0.1, poll_interval)
        # Startup only sees leases that already expired; a run orphaned by a host
        # restart while its lease was still live expires later and must be found.
        self.reconcile_interval = max(self.poll_interval, reconcile_interval)
        self.claim_lease_ms = max(1, claim_lease_ms)
        self.owner = owner or f"coordinator-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._stop = threading.Event()
        self._reevaluate = threading.Event()  # an account's quota reset: look at held work now
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.RLock()
        self._recovering = False
        self._skip_sweep_thread: int | None = None
        self._dispatch_active = False
        # The live poller may refill idle slots while older batches are running.
        # Direct tick() remains synchronous for deterministic host/test callers.
        self._batch_threads: dict[threading.Thread, int] = {}
        self._active_task_ids: set[str] = set()
        # A later retry can overlap an older graph batch that still drains
        # another task. Epoch ownership keeps old finally blocks from erasing
        # the retry's active marker.
        self._active_task_epochs: dict[str, int] = {}
        # The (window, epoch) of the claim the current worker thread executes
        # under, so a state change it makes can be fenced against that claim.
        self._claim_local = threading.local()
        self._worker_thread_ids: set[int] = set()
        self._manual_tick_active = False
        self._manual_tick_idle = threading.Event()
        self._manual_tick_idle.set()
        self._last_error = ""
        self._last_batch: dict[str, Any] = {}
        self._quota_held_authorized: dict[str, tuple[str, str, str]] = {}
        # task id -> ((binding, status, window), deadline, reset generation, optional catalog authority)
        self._quota_hold_recheck_at: dict[str, tuple[
            tuple[str, str, str], float, int, Callable[[], AbstractContextManager[bool]] | None]] = {}
        self._quota_hold_generation = 0
        self._ticks = 0
        self._executions = 0

    def start(self) -> None:
        with self._lifecycle_lock:
            thread = self._thread
            if thread is not None and thread.is_alive():
                if self._stop.is_set():
                    self._last_error = "coordinator_still_draining"
                return
            if thread is not None:
                self._thread = None
            Path(self.workspace_root).mkdir(parents=True, exist_ok=True)
            # Refuse to activate dispatch while persisted durable-run state
            # cannot be reconciled. A paused host may expose read-only state,
            # but the coordinator must never poll with unknown recovery truth.
            # Hold the stop intent until reconciliation succeeds, so a failed
            # startup cannot be bypassed by a manual or background tick (#1347).
            # Defer the potentially slow escalation sweep to the coordinator thread
            # so host readiness and client UI startup are not blocked (#1622).
            self._stop.set()
            self._recovering = False
            self._skip_sweep_thread = threading.get_ident()
            try:
                self.reconcile(fail_closed_on_durable=True)
            finally:
                self._skip_sweep_thread = None
            self._recovering = (
                self.goal_escalator is not None
                or callable(getattr(self.goals, "reconcile_closed_source_goals", None))
            )
            self._stop.clear()
            thread = threading.Thread(
                target=self._run, name="reverse-agent-unattended", daemon=True
            )
            self._thread = thread
            thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        with self._lifecycle_lock:
            self._stop.set()
            thread = self._thread
            in_worker = (threading.current_thread() in self._batch_threads
                         or threading.get_ident() in self._worker_thread_ids)
        if thread is None:
            return
        if thread is threading.current_thread() or in_worker:
            self._last_error = "coordinator_stop_requested_from_worker"
            return
        thread.join(timeout=max(0.0, timeout))
        with self._lifecycle_lock:
            if self._thread is not thread:
                return
            if thread.is_alive():
                self._last_error = "coordinator_stop_timeout"
                return
            self._thread = None
            if self._last_error in {
                "coordinator_stop_timeout",
                "coordinator_still_draining",
                "coordinator_stop_requested_from_worker",
            }:
                self._last_error = ""

    def reconcile(self, *, fail_closed_on_durable: bool = False) -> tuple[str, ...]:
        durable = self._durable_service()
        reconciled: list[str] = []
        with self._lifecycle_lock:
            live = frozenset(self._active_task_ids)
        try:
            # Runs this process is still executing are not orphans, even if the
            # machine slept past their lease (#1321).
            result = durable.reconcile_expired_runs(live_owner=self.owner, live_task_ids=live)
            from .local_drafts import recover_desktop_drafts
            reconciled.extend(recover_desktop_drafts(self.control_store, self.workspace_root))
        except Exception as exc:
            self._last_error = f"reconcile_failed:{type(exc).__name__}"
            if fail_closed_on_durable:
                raise RuntimeError("coordinator_startup_reconciliation_failed") from exc
            result = None
        if isinstance(result, (list, tuple)):
            reconciled.extend(str(value) for value in result)
        elif result is not None:
            reconciled.append(str(result))
        try:
            reconciled.extend(
                self.control_store.reconcile_expired_budget_reservations()
            )
        except Exception as exc:
            self._last_error = f"budget_reconcile_failed:{type(exc).__name__}"
        try:
            # Restart-stranded preparations become retryable host faults (2026-11-17).
            reconciled.extend(f"orphaned_preparation:{task_id}"
                              for task_id in self.control_store.recover_orphaned_preparations())
        except Exception as exc:  # noqa: BLE001 - must never break reconciliation
            self._last_error = f"orphaned_preparation_recovery_failed:{type(exc).__name__}"
        if self._skip_sweep_thread != threading.get_ident():
            stop_event = self._stop if threading.current_thread() is self._thread else None
            reconciled.extend(
                f"closed_source_goal:{goal_id}"
                for goal_id in self._reconcile_closed_source_goals(stop_event=stop_event)
            )
            self._sweep_escalations(stop_event=stop_event)
        return tuple(reconciled)

    def _reconcile_closed_source_goals(
        self, *, stop_event: threading.Event | None = None
    ) -> list[str]:
        reconcile_closed = getattr(self.goals, "reconcile_closed_source_goals", None)
        if not callable(reconcile_closed) or (stop_event is not None and stop_event.is_set()):
            return []
        try:
            params = inspect.signature(reconcile_closed).parameters
            return list(
                reconcile_closed(stop_event=stop_event)
                if "stop_event" in params
                else reconcile_closed()
            )
        except Exception as exc:  # noqa: BLE001 - must never break reconciliation
            self._last_error = f"closed_source_reconcile_failed:{type(exc).__name__}"
            return []

    def _next_sweep_delay(self, goal_id: str) -> float:
        """Seconds before re-examining an unchanged stuck goal (#1652)."""
        provider = getattr(self, "goals", None)
        if provider is None or not callable(getattr(provider, "next_backoff_delay", None)):
            provider = getattr(self.goal_escalator, "__self__", None)
        getter = getattr(provider, "next_backoff_delay", None)
        if not callable(getter):
            return SWEEP_REPEAT_SECONDS
        try:
            delay = getter(goal_id)
        except Exception:  # noqa: BLE001 - scheduling hint must never break reconciliation
            return SWEEP_REPEAT_SECONDS
        if type(delay) not in (int, float) or not math.isfinite(delay):
            return SWEEP_REPEAT_SECONDS
        return min(SWEEP_REPEAT_SECONDS, max(0.0, float(delay)))

    def _has_due_escalation_sweep(self) -> bool:
        seen = getattr(self, "_swept", None)
        if not seen:
            return False
        now = time.monotonic()
        return any(now >= next_due for _, next_due in seen.values())

    def _sweep_escalations(self, *, stop_event: threading.Event | None = None) -> None:
        """Re-examine the active windows' goals with FAILED or BLOCKED tasks (#1473).

        Escalation otherwise runs only after a task this process just executed, so
        a task the host itself broke (restart during preparation, an interrupted
        run refused on resume) would wait forever once the host came back.
        """
        if self.goal_escalator is None or (stop_event is not None and stop_event.is_set()):
            return
        try:
            windows = self.control_store.active_windows()
            if not windows:
                return
            with self.control_store._lock:
                rows = [row for window in windows
                        for row in self.control_store._conn.execute(
                    "SELECT g.id AS goal_id, t.id AS task_id, t.updated_at FROM platform_goals g "
                    "JOIN platform_goal_task_links l ON l.goal_id = g.id AND l.goal_revision = g.revision "
                    "JOIN tasks t ON t.id = l.task_id "
                    "WHERE g.window_id = ? AND g.status <> 'SUPERSEDED' "
                    "AND t.status IN ('FAILED', 'BLOCKED') ORDER BY g.id",
                    (window.id,)).fetchall()]
        except Exception as exc:  # noqa: BLE001 - the sweep must never break reconciliation
            self._last_error = f"escalation_sweep_failed:{type(exc).__name__}"
            return
        # A goal is re-examined at once when one of its stuck tasks is new or changed,
        # when its earliest step backoff expires, and otherwise only every
        # SWEEP_REPEAT_SECONDS (an unroutable task would else log a selection failure
        # every minute).
        seen = getattr(self, "_swept", None)
        if seen is None:
            seen = self._swept = {}
        now = time.monotonic()
        due: dict[str, list[tuple[str, str]]] = {}
        for row in rows:
            due.setdefault(row["goal_id"], []).append((row["task_id"], row["updated_at"]))
        for goal_id, tasks in due.items():
            if stop_event is not None and stop_event.is_set():
                break
            last = seen.get(goal_id)
            if last is not None and last[0] == tasks and now < last[1]:
                continue
            seen[goal_id] = (tasks, now + SWEEP_REPEAT_SECONDS)
            try:
                self.goal_escalator(goal_id)
            except Exception as exc:  # noqa: BLE001 - one goal must not stop the others
                self._last_error = f"goal_escalation_failed:{type(exc).__name__}"
            else:
                seen[goal_id] = (tasks, now + self._next_sweep_delay(goal_id))
        for goal_id in set(seen) - set(due):
            seen.pop(goal_id, None)

    def tick(self, *, background: bool = False) -> int:
        # External synchronous ticks must not race the live poller: they are
        # a separate deterministic invocation mode, not an extra worker slot.
        with self._lifecycle_lock:
            if background:
                if self._manual_tick_active or self._recovering:
                    return 0
            else:
                if (self._manual_tick_active
                        or (self._thread is not None and self._thread.is_alive())):
                    return 0
                self._manual_tick_active = True
                self._manual_tick_idle.clear()
        if background:
            return self._tick_impl(background=True)
        try:
            return self._tick_impl(background=False)
        finally:
            with self._lifecycle_lock:
                self._manual_tick_active = False
                self._manual_tick_idle.set()

    def _can_resume_parked_review(self, goal: Any, task: Any, accepted: Mapping[str, Any],
                                  landing: Mapping[str, Any]) -> bool:
        """True when the verdict of this landing's own head is retained but was never posted.

        BLOCKED without a reason is a review that failed and later succeeded. WAITING is a
        publish that broke (a GitHub error) between recording the landing and its comment.
        """
        if (landing.get("head_sha") != accepted.get("commit")
                or not (landing.get("phase") == "WAITING"
                        or landing.get("phase") == "BLOCKED" and not landing.get("parking_reason"))
                or self.control_store.landing_operation(landing["identity"], "review_comment") is not None):
            return False
        review = self._planned_review(goal, task)
        return review is not None and self._has_retained_review(review)

    def _planned_review(self, goal: Any, task: Any) -> Any:
        """The current attempt of the one planned review of ``task``, or None."""
        from .landing_loop import planned_review_binding

        try:
            _, review_task_id = planned_review_binding(self.control_store, goal, task.id)
            return self.store.get_task(review_task_id)
        except (TaskStoreError, KeyError):
            return None

    @staticmethod
    def _has_retained_review(review: Any) -> bool:
        from . import model_review
        return any(row.get("category") == model_review.CATEGORY and row.get("label") == review.execution_id
                   for row in review.evidence_refs)

    def _republishes_rejected_head(self, goal: Any, task: Any, accepted: Mapping[str, Any],
                                   landing: Mapping[str, Any]) -> bool:
        """True when ``task`` is an accepted repair of the head this landing had rejected.

        Publishing waits for the repair's own review to ACCEPT, so nothing is pushed while
        a reviewer is missing and a second REJECT is repaired before anything new appears.
        The rejected head must have its confirmed REJECT comment, the repair evidence must
        lead back to it, and the PR must still be open, Draft and at that head (or at this
        one, when a push was interrupted): a PR somebody closed or moved is left alone. The
        old landing's own tick parks an interrupted push as ``landing_head_race``.
        """
        from . import artifact_handoff as artifacts
        reason = str(landing.get("parking_reason") or "")
        if (landing.get("head_sha") == accepted.get("commit")
                or not (landing.get("phase") == "WAITING"
                        or landing.get("phase") == "BLOCKED"
                        and (not reason or "reject" in reason or reason == "landing_head_race"
                             or reason.startswith("required_check_failed:")))):
            return False
        comment = self.control_store.landing_operation(landing["identity"], "review_comment")
        if comment is None or comment["status"] != "SUCCEEDED":
            return False
        review = self._planned_review(goal, task)
        if review is None or review.status != "READY_FOR_REVIEW" or not self._has_retained_review(review):
            return False
        # A repair may itself have been rejected and repaired before it was ever published.
        producer, seen = task, set()
        while producer.id not in seen:
            seen.add(producer.id)
            repair = artifacts._load_evidence(producer, "ReviewRepair", producer.execution_id)
            source = (repair or {}).get("producer") or {}
            if not source.get("commit"):
                return False
            if source["commit"] == landing.get("head_sha"):
                observed = self.landing_loop.github.observe_pr(dict(landing))
                return (observed.get("state") == "OPEN" and observed.get("draft") is True
                        and (observed.get("head_sha") == accepted["commit"]
                             or observed.get("head_sha") == landing["head_sha"] and reason != "landing_head_race"))
            try:
                producer = self.store.get_task(source["task_id"])
            except (TaskStoreError, KeyError):
                return False
        return False

    def _republishes_uncommented_blocked_head(self, goal: Any, task: Any, accepted: Mapping[str, Any],
                                             landing: Mapping[str, Any]) -> bool:
        """True when ``task`` is an accepted repair of a Draft head whose prior landing blocked before review_comment."""
        from . import artifact_handoff as artifacts
        reason = str(landing.get("parking_reason") or "")
        if (landing.get("head_sha") == accepted.get("commit")
                or landing.get("phase") != "BLOCKED"
                or (reason and not reason.startswith("required_check_failed:"))
                or self.control_store.landing_operation(landing["identity"], "review_comment") is not None):
            return False
        review = self._planned_review(goal, task)
        if review is None or review.status != "READY_FOR_REVIEW" or not self._has_retained_review(review):
            return False
        links = {row["plan_task_id"]: row for row in self.control_store.list_goal_tasks(goal.id)
                 if int(row["goal_revision"]) == goal.revision}
        plan_task_id = next((key for key, row in links.items() if row["task_id"] == task.id), None)
        if not plan_task_id:
            return False
        escalations = [row for row in self.control_store.list_task_escalations(goal.id)
                       if int(row["goal_revision"]) == goal.revision and row["plan_task_id"] == plan_task_id]
        prior_ids = {row["from_task_id"] for row in escalations}
        matched_prior = False
        producer, seen = task, set()
        while producer.id not in seen:
            seen.add(producer.id)
            repair = artifacts._load_evidence(producer, "ReviewRepair", producer.execution_id)
            source = (repair or {}).get("producer") or {}
            if source.get("commit") == landing.get("head_sha"):
                matched_prior = True
                break
            if not source.get("task_id"):
                break
            try:
                producer = self.store.get_task(source["task_id"])
            except (TaskStoreError, KeyError):
                break
        if not matched_prior:
            for prior_id in prior_ids:
                try:
                    prior_task = self.store.get_task(prior_id)
                except (TaskStoreError, KeyError):
                    continue
                prior_acc = artifacts._load_evidence(prior_task, artifacts.ACCEPTED_CATEGORY, prior_task.execution_id)
                if prior_acc and prior_acc.get("commit") == landing.get("head_sha"):
                    matched_prior = True
                    break
        if not matched_prior:
            return False
        observed = self.landing_loop.github.observe_pr(dict(landing))
        return (observed.get("state") == "OPEN" and observed.get("draft") is True
                and observed.get("head_sha") in {landing.get("head_sha"), accepted["commit"]})

    def _landing_awaiting_async_review(self, landing: Mapping[str, Any], goal: Any) -> bool:
        """True when a WAITING landing is still awaiting its background planned review.

        Keeps the coordinator tick non-blocking and prevents landing_loop.tick from
        running update_branch or GitHub polls while the linked review is executing or
        awaiting normal escalation. Parks the landing if the review is already BLOCKED.
        """
        if (landing.get("phase") != "WAITING"
                or self.control_store.landing_operation(landing["identity"], "review_comment") is not None
                or self.goals is None
                or self.publication is None):
            return False
        from . import artifact_handoff as artifacts
        from .landing_loop import PlannedReviewLinkError, planned_review_binding

        links = [row for row in self.control_store.list_goal_tasks(goal.id)
                 if int(row["goal_revision"]) == goal.revision]
        review = None
        for row in links:
            try:
                task = self.store.get_task(row["task_id"])
            except (TaskStoreError, KeyError):
                continue
            accepted = artifacts._load_evidence(task, artifacts.ACCEPTED_CATEGORY, task.execution_id)
            if not accepted or accepted.get("commit") != landing.get("head_sha"):
                continue
            try:
                _, review_task_id = planned_review_binding(self.control_store, goal, task.id)
                review = self.store.get_task(review_task_id)
            except (TaskStoreError, KeyError, PlannedReviewLinkError):
                return False
            break
        if review is None:
            return False
        if self._has_retained_review(review):
            # Verdict is retained locally, but review_comment is not yet posted (e.g.
            # one-publication-per-tick cap or disk hold). Hold landing_loop.tick until
            # _publish_ready posts review_comment so update_branch cannot race ahead.
            return True
        if review.status in TERMINAL_TASK_STATES:
            reason = review.failure_classification or f"review_{review.status.lower()}"
            if not any(
                event.type == "EXECUTOR_PROGRESS"
                and event.title == "Landing review parked"
                and event.metadata.get("landing_identity") == landing["identity"]
                for event in self.store.get_events(review.id)
            ):
                self.store.add_event(
                    review.id,
                    event_type="EXECUTOR_PROGRESS",
                    title="Landing review parked",
                    metadata={"reason": reason, "landing_identity": landing["identity"]},
                )
            try:
                self.control_store.schedule_landing(
                    landing["identity"], expected_phase="WAITING", phase="BLOCKED"
                )
            except TaskStoreError:
                pass
            return True
        return True

    def _advance_landing(self, *windows, background: bool = False):
        if self.landing_loop is None:
            return
        recoveries = set()
        for window in windows:
            recovery = self.control_store.landing_recovery_identity(window)
            if recovery:
                recoveries.add(recovery)
                self.landing_loop.tick(recovery, window_id=window.id)
        for window in windows:
            # At most one publication (and synchronous review when background=False) per tick.
            published = (self._publish_ready(window, inline_review=False)
                         if background else self._publish_ready(window))
            if published:
                break
        rows = self.control_store._conn.execute(
            "SELECT identity,goal_id FROM platform_landing_state WHERE phase NOT IN "
            "('BLOCKED','COMPLETE','SUPERSEDED') ORDER BY next_attempt_ms LIMIT 10").fetchall()
        for row in rows:
            if row["identity"] in recoveries:
                continue
            goal = self.control_store.get_goal(row["goal_id"])
            if goal.window_id:
                current = self.control_store.get_landing(row["identity"])
                if self._landing_awaiting_async_review(current, goal):
                    continue
                if not self._conflict_review_ready(current, goal.window_id):
                    continue
                self.landing_loop.tick(row["identity"], window_id=goal.window_id)
        if self.conflict_repairer is not None and not self._refresh_disk_hold():
            active_windows = [window for window in windows if window is not None]
            for window in active_windows:
                self.control_store.rearm_host_conflict_repairs(window.id, self.execution_authority_sha)
            repaired = False
            for window in active_windows:
                for crow in self.control_store.list_conflict_blocked_landings(limit=10):
                    cgoal = self.control_store.get_goal(crow["goal_id"])
                    if cgoal.window_id != window.id:
                        continue
                    landing_state = self.control_store.get_landing(crow["identity"])
                    try:
                        operation = self.control_store.landing_operation(landing_state["identity"], "conflict_push")
                        if operation is not None and operation["status"] != "ABSENT":
                            self.landing_loop.reconcile_conflict_push(landing_state["identity"], window_id=window.id)
                            continue
                        observed = self.landing_loop.github.observe_pr(dict(landing_state))
                        obs_head = str(observed.get("head_sha") or "")
                        if obs_head and obs_head != landing_state["head_sha"]:
                            self.control_store.transition_conflict_landing(
                                landing_state["identity"], phase="BLOCKED",
                                parking_reason="conflict_repair_external_head_changed",
                            )
                            continue
                        if (observed.get("state") == "OPEN"
                                and obs_head == landing_state["head_sha"]
                                and observed.get("main_sha")):
                            self.conflict_repairer.repair_landing(
                                landing_state,
                                main_sha=str(observed["main_sha"]),
                                pr_branch=observed.get("head_branch"),
                                execution_authority_sha=self.execution_authority_sha,
                            )
                            repaired = True
                            break
                    except Exception as exc:  # noqa: BLE001 - bounded conflict repair never blocks coordinator
                        self._last_error = f"conflict_repair_error:{type(exc).__name__}"
                        repaired = True
                        break
                if repaired:
                    break

    def _publish_ready(self, window, *, inline_review: bool = True) -> bool:
        """Publish one reviewed-ready task of this window; True when one was published."""
        # Bounded scan over local intent; GitHub truth is read by each tick.
        if window is not None and self.publication is not None and self.goals is not None:
            from . import artifact_handoff as artifacts
            from .github_adapter import GitHubAdapterError
            from .landing_loop import PlannedReviewLinkError, planned_review_binding
            from .publication_controller import PublicationController
            for task_id in self.control_store.ready_window_tasks(window.id):
                task = self.store.get_task(task_id)
                if task.status != "READY_FOR_REVIEW":
                    continue
                accepted = artifacts._load_evidence(task, artifacts.ACCEPTED_CATEGORY, task.execution_id)
                if not accepted:
                    continue
                goal = self.control_store.get_goal(self.control_store.goal_id_for_task(task.id))
                if goal.window_id != window.id:
                    continue
                try:
                    if (task.repository == goal.repository
                            and not PublicationController.allows_github_landing(goal.repository)):
                        continue
                except TaskStoreError as exc:
                    self._last_error = str(exc)
                    continue
                landing = self.control_store.landing_progress(goal.id)
                if self._refresh_disk_hold():
                    # publish_and_review may claim and run a review (a repaired step
                    # relinks a fresh one), so even reviewed work waits for space.
                    break
                try:
                    if (landing is not None and not self._can_resume_parked_review(goal, task, accepted, landing)
                            and not self._republishes_rejected_head(goal, task, accepted, landing)
                            and not self._republishes_uncommented_blocked_head(goal, task, accepted, landing)):
                        continue
                    if task.repository == goal.repository:
                        planned_review_binding(self.control_store, goal, task.id)
                    self.landing_loop.publish_and_review(task.id, window_id=window.id,
                        publication=self.publication, goals=self.goals,
                        execution=self._durable_service(), workspace_root=self.workspace_root,
                        **({} if inline_review else {"inline_review": False}))
                except PlannedReviewLinkError as exc:
                    # The direct gate can also observe a link change after the scan.
                    self._note_held(task.id, str(exc), publication_window_id=window.id)
                    continue
                except TaskStoreError as exc:
                    if str(exc) == "goal_source_issue_closed":
                        # A fresh check can supersede this goal after the scan.
                        continue
                    self._last_error = str(exc)
                    continue  # one goal that cannot publish never holds the others back
                except (GitHubAdapterError, OSError, ValueError, subprocess.SubprocessError) as exc:
                    self._last_error = f"landing_publish_failed:{type(exc).__name__}"
                    continue
                return True
        return False

    def _conflict_review_ready(self, landing: dict[str, Any], window_id: str) -> bool:
        from .conflict_review import prior_conflict_landing, schedule_merge_review
        from .github_adapter import GitHubAdapterError

        try:
            parent = prior_conflict_landing(self.control_store, landing)
            if parent is None:
                return True
            review_receipt = self.control_store.landing_operation(landing["identity"], "review_comment")
            if review_receipt is not None and review_receipt["status"] == "SUCCEEDED":
                return True
            if self.goals is None or self._refresh_disk_hold():
                return False
            observed = self.landing_loop.github.observe_pr(landing)
            if (observed.get("state") != "OPEN" or observed.get("repository") != landing["repository"]
                    or observed.get("base_branch") != "main" or observed.get("head_sha") != landing["head_sha"]):
                return False
            if self.goals.stop_if_source_closed(landing["goal_id"], fresh=True):
                return True  # The existing landing loop settles receipts without sending a write.
            review = schedule_merge_review(self.goals, landing, parent, window_id=window_id)
            ready = review.status == "READY_FOR_REVIEW"
            rejected = review.status == "FAILED" and review.failure_classification == "model_review_rejected"
            if not (ready or rejected):
                return False
            receipt = self.landing_loop.post_review(landing["identity"], review.id, window_id=window_id)
            return bool(receipt and receipt["status"] == "SUCCEEDED")
        except (TaskStoreError, GitHubAdapterError, OSError, ValueError, subprocess.SubprocessError) as exc:
            self._last_error = str(exc) if isinstance(exc, TaskStoreError) else f"conflict_review_error:{type(exc).__name__}"
            return False

    def _dispatch_allowed(self) -> bool:
        if self.dispatch_permit is None:
            return True
        try:
            return self.dispatch_permit() is True
        except Exception:  # noqa: BLE001 - an unavailable permit cannot authorize dispatch
            return False

    def _tick_impl(self, *, background: bool) -> int:
        if self._stop.is_set() or not self._dispatch_allowed():
            return 0
        self._ticks += 1
        if self._stop.is_set():
            return 0
        self._refresh_disk_hold()
        windows = self.control_store.active_windows()
        if not windows:
            self._disk_waiting = ()
            # An Owner-approved standing policy renews a time-expired window (#1310 D).
            try:
                window = self.control_store.renew_standing_window()
            except TaskStoreError as exc:
                self._last_error = f"standing_renewal_failed:{exc}"
                window = None
            if window is None:
                self._advance_landing(None)
                return 0
            windows = (window,)
        for window in windows:
            try:
                self.control_store.adopt_standing_goals(window.id)
            except TaskStoreError as exc:
                self._last_error = f"standing_adoption_failed:{exc}"
        first = self._ticks % len(windows)
        self._advance_landing(*windows[first:], *windows[:first], background=background)
        with self._lifecycle_lock:
            # Bound admission *before* claiming: old graph batches continue
            # running and still occupy slots even if newer tasks arrive.
            if self._dispatch_active and not background:
                return 0
            running = tuple(self._active_task_ids) if background else ()
            owners = self._active_task_windows
            free_slots = max(0, self.control_store.aggregate_concurrency(windows) - len(running))
            # A running task of unknown origin counts against every window.
            window_slots = {window.id: max(0, window.max_concurrent_tasks - sum(
                owners.get(task_id, window.id) == window.id for task_id in running)) for window in windows}
        if free_slots == 0 or not any(window_slots.values()):
            self._disk_waiting = ()  # waiting for a slot, not for disk space
            return 0
        if os.environ.get("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED") == "1" and self.goals is not None:
            for window in windows:
                try:
                    self.goals.reconsider_initial_models(window.id, autonomy=self.autonomy)
                except Exception as exc:
                    self._last_error = f"initial_model_recovery_failed:{type(exc).__name__}"
        for window in windows:
            self._upgrade_retry_sweep(window)
        active_ids = {window.id for window in windows}
        deferred_auth = getattr(self, "_deferred_task_auth", None)
        if deferred_auth is None:
            deferred_auth = self._deferred_task_auth = {}
        for stale_id, auth_key in tuple(deferred_auth.items()):
            if auth_key[0] not in active_ids:
                deferred_auth.pop(stale_id, None)
        hold_recheck = self.__dict__.setdefault("_quota_hold_recheck_at", {})
        for stale_id, entry in tuple(hold_recheck.items()):
            if entry[0][2] not in active_ids:
                hold_recheck.pop(stale_id, None)
        batches: dict[str, dict[str, int]] = {}
        held: list[str] = []
        disk_waiting: list[str] = []
        # One claim per window in turn, starting after the window served last, so
        # neither a long queue nor an empty or held one keeps the others waiting.
        ids = [window.id for window in windows]
        after = ids.index(self._last_served_window) + 1 if self._last_served_window in ids else 0
        scans = {window.id: self._claim_ready(window, held=held, disk_waiting=disk_waiting)
                 for window in (*windows[after:], *windows[:after])}
        while scans and free_slots > 0 and not self._stop.is_set():
            for window_id, scan in tuple(scans.items()):
                if free_slots == 0 or self._stop.is_set():
                    break
                if window_slots[window_id] == 0:
                    del scans[window_id]
                    continue
                try:
                    claim = next(scan, None)
                except Exception as exc:
                    if len(windows) == 1:
                        raise
                    self._last_error = f"window_scan_failed:{type(exc).__name__}"
                    _logger.exception("window scan failed window=%s", window_id)
                    claim = None
                if claim is None:
                    del scans[window_id]
                    continue
                task_id, epoch = claim
                batches.setdefault(window_id, {})[task_id] = epoch
                free_slots -= 1
                window_slots[window_id] -= 1
                self._last_served_window = window_id
        self._disk_waiting = tuple(disk_waiting)
        if held:
            # A fully held goal claims nothing, so post-execution escalation never
            # runs for it: offer the held tasks to the rerouter here.
            self._reroute_held(held)
        if not batches:
            return 0
        if not self._begin_dispatch(background=background):
            for window_id, claimed in batches.items():
                self._abandon_claimed_before_dispatch(
                    window_id=window_id,
                    claimed=claimed,
                    reason="coordinator_stop_requested_before_dispatch",
                )
            return 0
        if background:
            # The poller never blocks on a slow graph invocation. A later tick
            # can claim a *different* task up to the persisted window WIP cap.
            return sum(len(claimed) for window_id, claimed in batches.items()
                       if self._launch_background_batch(window_id, claimed))
        pending = dict(batches)
        try:
            completed = 0
            for index, (window_id, claimed) in enumerate(batches.items()):
                if index:
                    # This batch waited for the earlier ones: start it only while still authorized,
                    # and only tasks whose claim is still this coordinator's.
                    if (self._stop.is_set()
                            or all(window.id != window_id for window in self.control_store.active_windows())):
                        continue
                    claimed = {task_id: epoch for task_id, epoch in claimed.items()
                               if self.control_store.renew_claim(
                                   window_id=window_id, task_id=task_id, owner=self.owner,
                                   epoch=epoch, lease_ms=self.claim_lease_ms)}
                del pending[window_id]
                if claimed:
                    completed += self._execute_claimed_batch(window_id=window_id, claimed=claimed)
            return completed
        finally:
            for window_id, claimed in pending.items():
                self._abandon_claimed_before_dispatch(
                    window_id=window_id, claimed=claimed, reason="batch_not_started")
            self._finish_dispatch()

    def _claim_ready(self, window: Any, *, held: list[str],
                     disk_waiting: list[str]) -> Iterator[tuple[str, int]]:
        """Claim this window's ready tasks one at a time, only as the caller asks for the next."""
        retained_after_denial = None
        # A claimed task can still be QUEUED while its executor is running.
        # Scan past already-claimed rows instead of starving later candidates.
        deferred_auth = getattr(self, "_deferred_task_auth", None)
        if deferred_auth is None:
            deferred_auth = self._deferred_task_auth = {}
        runnable_ids = self.control_store.runnable_tasks(
            window.id, limit=500, respect_attempt_limits=True, respect_reservation_limits=True
        )
        runnable_set = set(runnable_ids)
        for stale_id, auth_key in tuple(deferred_auth.items()):
            if auth_key[0] == window.id and stale_id not in runnable_set:
                deferred_auth.pop(stale_id, None)
        hold_recheck = self.__dict__.setdefault("_quota_hold_recheck_at", {})
        for stale_id, entry in tuple(hold_recheck.items()):
            if entry[0][2] == window.id and stale_id not in runnable_set:
                hold_recheck.pop(stale_id, None)
        for task_id in runnable_ids:
            if self._stop.is_set() or not self._dispatch_allowed():
                break
            if retained_after_denial is not None and task_id not in retained_after_denial:
                continue
            with self._lifecycle_lock:
                if task_id in self._active_task_ids:
                    # A live executor may outlast a DB Claim lease while the
                    # task stays QUEUED. Never create a second executor.
                    continue
            task = self.store.get_task(task_id)
            if self._stop.is_set():
                break
            if self.dispatch_permit is not None and task.status != "QUEUED":
                continue  # the bounded caller owns only fresh steps
            if self._refresh_disk_hold():  # a landing review or an earlier claim took time
                # Before any receipt, quota check, claim or retry: a held task
                # keeps its exact state and is seen again on the next tick.
                disk_waiting.append(task_id)
                continue
            if self.goals is not None:
                goal_id = self.control_store.goal_id_for_task(task_id)
                if goal_id and self.goals.stop_if_source_closed(goal_id):
                    continue
            hold_identity = (str(task.binding_ref or ""), str(task.status), window.id)
            recheck = hold_recheck.get(task_id)
            if recheck is not None:
                # A reroute, status or window change invalidates the hold it was measured for.
                if (recheck[0] == hold_identity and time.monotonic() < recheck[1]
                        and recheck[2] == getattr(self, "_quota_hold_generation", 0)):
                    authority = recheck[3]
                    if authority is None:
                        held.append(task_id)
                        continue
                    with authority() as current:
                        if current:
                            held.append(task_id)
                            continue  # cached hold is still current; no receipt or quota read
                hold_recheck.pop(task_id, None)
            # Taken before preparation: a reset observed meanwhile invalidates this hold.
            hold_generation = getattr(self, "_quota_hold_generation", 0)
            from . import artifact_handoff as artifacts
            if task.status in {"INTERRUPTED", "QUOTA_WAIT"}:
                operation = "resume_task"
            elif artifacts.model_review_input(task):
                operation = "validate_task"
            else:
                operation = "execute_task"
            auth_key = (window.id, operation, task.status)
            skip_initial_auth = deferred_auth.get(task_id) == auth_key
            if not self.autonomy.authorize(
                window_id=window.id,
                operation=operation,
                repository=task.repository,
                subject_id=task_id,
                input_payload={"task_id": task_id, "status": task.status},
                record_receipt=not skip_initial_auth,
            ):
                self._note_held(task_id, "authorization_denied")
                continue
            if self._stop.is_set():
                break
            catalog_quota = None
            try:
                if task.status == "QUOTA_WAIT" and self.quota_preparer is None:
                    raise TaskStoreError("QUOTA_WAIT:fresh_evidence_unavailable")
                zero_dispatch_resume = (
                    task.status == "INTERRUPTED"
                    and self.control_store.is_zero_dispatch_resume(
                        task_id,
                        execution_authority_sha=self.execution_authority_sha,
                        planning_sha=self.planning_sha,
                    )
                )
                feedback_identity = (
                    None
                    if zero_dispatch_resume or self.quota_preparer is None
                    else self.quota_preparer(task)
                )
                if isinstance(feedback_identity, CatalogQuotaAdmission):
                    catalog_quota, feedback_identity = feedback_identity, None
                if skip_initial_auth:
                    if not self.autonomy.authorize(
                        window_id=window.id,
                        operation=operation,
                        repository=task.repository,
                        subject_id=task_id,
                        input_payload={"task_id": task_id, "status": task.status},
                        record_receipt=True,
                    ):
                        self._settle_dispatch(task_id, False)
                        continue
                epoch, _ = self.control_store.claim_task(
                    window_id=window.id,
                    task_id=task_id,
                    owner=self.owner,
                    lease_ms=self.claim_lease_ms,
                    expected_binding=task.binding_ref,
                    **({"feedback_identity": feedback_identity} if feedback_identity is not None else {}),
                    **({"catalog_quota": catalog_quota} if catalog_quota is not None else {}),
                    **({"skip_quota_admission": True} if zero_dispatch_resume else {}),
                    **({"dispatch_permit": self._dispatch_allowed} if self.dispatch_permit is not None else {}),
                )
            except TaskStoreError as exc:
                self._settle_dispatch(task_id, False)
                if str(exc) == _DISPATCH_PERMIT_DENIED:
                    break
                self._note_held(task_id, str(exc))
                if str(exc) in {"window_wip_limit_reached", "aggregate_wip_limit_reached"}:
                    deferred_auth[task_id] = auth_key
                    break
                if str(exc) in {"window_token_budget_exhausted", "window_cost_budget_exhausted"}:
                    deferred_auth[task_id] = auth_key
                    # Avoid preparing more unfunded work this tick. Later
                    # tasks can still use a reservation they already hold.
                    try:
                        retained_after_denial = self.control_store.active_reservation_task_ids(window.id)
                    except sqlite3.Error:
                        self._last_error = "reservation_candidates_unavailable"
                        _logger.warning("reservation_candidates_unavailable window=%s", window.id)
                        break  # Dispatch the batch already claimed before the read fault.
                    continue
                if str(exc) in {"window_task_budget_exhausted", "window_retry_budget_exhausted"}:
                    deferred_auth[task_id] = auth_key
                    # The other attempt class still has its own allowance.
                    continue
                if str(exc) in {"task_already_claimed", "research_campaign_dispatch_busy"}:
                    deferred_auth[task_id] = auth_key
                    continue
                if str(exc).startswith("QUOTA_WAIT"):
                    held.append(task_id)
                    deferred_auth[task_id] = auth_key
                    now = time.time()
                    until = _quota_hold_until(str(exc), now)
                    if until is not None:
                        # A scoped timer cannot outlive the catalog that caused it.
                        hold_recheck[task_id] = (hold_identity, time.monotonic()
                                                 + min(until - now, QUOTA_HOLD_RECHECK_SECONDS),
                                                 hold_generation, catalog_quota.authority if catalog_quota else None)
                    if self._last_error.startswith("QUOTA_WAIT"):
                        self._last_error = ""
                    continue
                deferred_auth[task_id] = auth_key
                self._last_error = str(exc)
                continue
            deferred_auth.pop(task_id, None)
            self.__dict__.get("_held_reasons", {}).pop(task_id, None)
            if self.dispatch_permit is None:
                self._settle_dispatch(task_id, True)
            yield task_id, epoch

    def _begin_dispatch(self, *, background: bool = False) -> bool:
        """Linearize admissions against stop intent without holding the worker lock."""
        with self._lifecycle_lock:
            if self._stop.is_set() or (self._dispatch_active and not background):
                return False
            self._dispatch_active = True
            return True

    def _finish_dispatch(self) -> None:
        with self._lifecycle_lock:
            self._dispatch_active = bool(self._batch_threads)

    def _launch_background_batch(self, window_id: str, claimed: dict[str, int]) -> bool:
        """Keep graph batches tracked until all their worker claims settle."""
        def run_batch() -> None:
            try:
                self._execute_claimed_batch(window_id=window_id, claimed=claimed)
            except Exception as exc:
                # Durable leases/claim reconciliation remains authoritative if
                # an unforeseen worker-level exception escapes a batch.
                self._last_error = f"parallel_batch_failed:{type(exc).__name__}"
            finally:
                with self._lifecycle_lock:
                    for task_id, epoch in claimed.items():
                        if self._active_task_epochs.get(task_id) == epoch:
                            self._active_task_epochs.pop(task_id, None)
                            self._active_task_ids.discard(task_id)
                    self._batch_threads.pop(threading.current_thread(), None)
                    self._dispatch_active = bool(self._batch_threads)

        thread = threading.Thread(
            target=run_batch, name=f"reverse-agent-batch-{uuid.uuid4().hex[:8]}", daemon=True,
        )
        with self._lifecycle_lock:
            if self._stop.is_set():
                reason = "coordinator_stop_requested_before_dispatch"
            elif not self._dispatch_allowed():
                reason = _DISPATCH_PERMIT_DENIED
            else:
                self._batch_threads[thread] = len(claimed)
                self._active_task_windows = {
                    **{task_id: owner for task_id, owner in self._active_task_windows.items()
                       if task_id in self._active_task_ids},
                    **dict.fromkeys(claimed, window_id)}
                for task_id, epoch in claimed.items():
                    self._active_task_epochs[task_id] = epoch
                    self._active_task_ids.add(task_id)
                try:
                    thread.start()
                except Exception as exc:
                    # An OS/thread-start error must release the just-admitted
                    # claim immediately; do not wait for lease expiry.
                    self._batch_threads.pop(thread, None)
                    for task_id, epoch in claimed.items():
                        if self._active_task_epochs.get(task_id) == epoch:
                            self._active_task_epochs.pop(task_id, None)
                            self._active_task_ids.discard(task_id)
                    self._last_error = f"batch_start_failed:{type(exc).__name__}"
                    reason = "batch_start_failed"
                else:
                    return True
            self._dispatch_active = bool(self._batch_threads)
        self._abandon_claimed_before_dispatch(
            window_id=window_id, claimed=claimed, reason=reason,
        )
        return False

    def _abandon_claimed_before_dispatch(
        self,
        *,
        window_id: str,
        claimed: dict[str, int],
        reason: str,
    ) -> None:
        failures: list[str] = []
        for task_id, epoch in claimed.items():
            try:
                if self.dispatch_permit is not None:
                    self._release_unstarted_claim(window_id, task_id, epoch, reason=reason)
                else:
                    self.control_store.abandon_task_claim(
                        window_id=window_id,
                        task_id=task_id,
                        owner=self.owner,
                        epoch=epoch,
                        reason=reason,
                    )
            except TaskStoreError as exc:
                failures.append(f"{task_id}:{type(exc).__name__}")
        self._refresh_claimed_goals(tuple(claimed))
        if failures:
            self._last_error = "coordinator_stop_claim_cleanup_failed"
        self._last_batch = {
            "accepted": False,
            "size": 0,
            "claimed_size": len(claimed),
            "task_ids": sorted(claimed),
            "reasons": [reason],
            "cleanup_failures": failures,
        }

    def _release_unstarted_claim(self, window_id: str, task_id: str, epoch: int, *, reason: str) -> None:
        self._settle_dispatch(task_id, False)
        self.control_store.release_unstarted_task_claim(
            window_id=window_id, task_id=task_id, owner=self.owner, epoch=epoch, reason=reason,
        )

    def _execute_with_claim_renewal(self, window_id: str, task_id: str, epoch: int) -> Any:
        def execute():
            from .local_drafts import desktop_execution
            with desktop_execution(self.control_store, task_id):
                outcome = self._execute_task(task_id)
            # Keep the existing claim heartbeat alive while collecting a large failed change.
            if getattr(outcome, "success", True) is False:
                from .local_drafts import preserve_desktop_draft
                preserve_desktop_draft(self.control_store, self.store.get_task(task_id), self.workspace_root)
            return outcome

        self._claim_local.claim = (window_id, task_id, epoch)
        try:
            return execute_with_claim_heartbeat(
                self.control_store, window_id=window_id, task_id=task_id, owner=self.owner,
                epoch=epoch, lease_ms=self.claim_lease_ms, execute=execute,
            )
        finally:
            self._claim_local.claim = None

    def _execute_claimed_batch(
        self,
        *,
        window_id: str,
        claimed: dict[str, int],
    ) -> int:
        """Fan out an already-admitted batch through LangGraph ``Send``.

        Claims and budget reservations are acquired before graph invocation.
        Each branch owns one distinct durable TaskStore task and finalizes only
        that task's claim. A process-level crash therefore leaves the existing
        per-task claim, reservation, durable lease and checkpoint recovery
        protocol intact; there is deliberately no aggregate batch database.
        """
        if not self._dispatch_allowed():
            self._abandon_claimed_before_dispatch(window_id=window_id, claimed=claimed,
                                                  reason=_DISPATCH_PERMIT_DENIED)
            return 0

        def execute_assignment(
            assignment: WorkerAssignment,
        ) -> WorkerExecutionResult:
            task_id = assignment.task_id
            epoch = claimed[task_id]
            with self._lifecycle_lock:
                self._worker_thread_ids.add(threading.get_ident())
            try:
                attempt_elapsed = None
                stored = self.store.get_task(task_id)
                # Resume can reuse checkpoints or only validate, without
                # executing the routed account. Only time fresh attempts.
                collect_timing = (stored.status == "QUEUED"
                                  and os.environ.get("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED") == "1")
                started = self._attempt_timestamp() if collect_timing else None
                outcome = self._execute_with_claim_renewal(window_id, task_id, epoch)
                if collect_timing:
                    finished = self._attempt_timestamp()
                    if (started is not None and finished is not None and finished >= started
                            and math.isfinite(finished - started)):
                        attempt_elapsed = finished - started
                    else:
                        self._last_error = "attempt_timing_unavailable"
                        _logger.warning("attempt_timing_unavailable task=%s epoch=%s", task_id, epoch)
                final = self.store.get_task(task_id)
                if self.usage_reconciler is not None:
                    try:
                        self.usage_reconciler(final)
                    except Exception:  # noqa: BLE001 - best-effort settlement reconciliation
                        _logger.warning("usage_reconciler failed for task=%s", task_id, exc_info=True)
                success = bool(getattr(outcome, "success", True)) and final.status in {
                    "READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE"
                }
                result = "success" if success else f"terminal:{final.status}"
                self.control_store.complete_task_claim(
                    window_id=window_id,
                    task_id=task_id,
                    owner=self.owner,
                    epoch=epoch,
                    result=result,
                    **({"attempt_elapsed_seconds": attempt_elapsed} if attempt_elapsed is not None else {}),
                )
                if final.failure_classification not in _HOST_CLOSED_CLASSES:
                    # Pre-dispatch and host recovery failures supply no account evidence.
                    self._report_account_feedback(final, success=success)
                return WorkerExecutionResult(
                    worker_id=assignment.worker_id,
                    task_id=task_id,
                    execution_id=str(
                        getattr(outcome, "execution_id", "")
                        or final.execution_id
                    ),
                    success=success,
                    validation_exit_code=int(
                        getattr(outcome, "validation_exit_code", 0 if success else -1)
                    ),
                    evidence_ids=tuple(getattr(outcome, "evidence_ids", ())),
                    failure_classification=final.failure_classification,
                    failure_detail=final.failure_detail,
                    reasons=("claim_completed",),
                )
            except _ExecutorDispatchRefused as exc:
                reason = str(exc)
                if reason == _DISPATCH_PERMIT_DENIED:
                    try:
                        self._release_unstarted_claim(window_id, task_id, epoch, reason=reason)
                    except TaskStoreError as cleanup:
                        reason = str(cleanup)
                    else:
                        return WorkerExecutionResult(
                            worker_id=assignment.worker_id, task_id=task_id, execution_id="",
                            success=False, validation_exit_code=-1, reasons=(_DISPATCH_PERMIT_DENIED,),
                        )
                return WorkerExecutionResult(
                    worker_id=assignment.worker_id, task_id=task_id, execution_id="",
                    success=False, validation_exit_code=-1,
                    failure_classification="claim_dispatch_unconfirmed", failure_detail=reason,
                    reasons=("claim_dispatch_unconfirmed",),
                )
            except Exception as exc:
                detail = _failure_detail(exc)
                try:
                    self.control_store.abandon_task_claim(
                        window_id=window_id,
                        task_id=task_id,
                        owner=self.owner,
                        epoch=epoch,
                        reason=f"execution_failed:{task_id}:{detail}",
                    )
                except TaskStoreError:
                    pass
                return WorkerExecutionResult(
                    worker_id=assignment.worker_id,
                    task_id=task_id,
                    execution_id="",
                    success=False,
                    validation_exit_code=-1,
                    failure_classification="coordinator_execution_error",
                    failure_detail=detail,
                    reasons=("claim_abandoned", f"worker_exception:{type(exc).__name__}"),
                )
            finally:
                # Individual graph workers release their own slots on terminal
                # claim settlement. A slow sibling must not block replacement.
                with self._lifecycle_lock:
                    if self._active_task_epochs.get(task_id) == epoch:
                        self._active_task_epochs.pop(task_id, None)
                        self._active_task_ids.discard(task_id)
                    self._worker_thread_ids.discard(threading.get_ident())

        assignments = [
            WorkerAssignment(
                worker_id=f"task-{index:03d}",
                role="task_executor",
                task_id=task_id,
                workspace_root=self.workspace_root,
            ).to_dict()
            for index, task_id in enumerate(sorted(claimed), start=1)
        ]
        try:
            graph_result = build_team_graph(worker=execute_assignment).invoke(
                {"assignments": assignments}
            )
        except Exception as exc:
            for task_id, epoch in claimed.items():
                try:
                    self.control_store.abandon_task_claim(
                        window_id=window_id,
                        task_id=task_id,
                        owner=self.owner,
                        epoch=epoch,
                        reason=f"parallel_batch_failed:{type(exc).__name__}",
                    )
                except TaskStoreError:
                    pass
            self._refresh_claimed_goals(tuple(claimed))
            self._last_error = f"parallel_batch_failed:{type(exc).__name__}"
            self._last_batch = {
                "accepted": False,
                "size": len(claimed),
                "reasons": [self._last_error],
            }
            return 0

        team_result = dict(graph_result.get("team_execution_result") or {})
        worker_results = list(team_result.get("worker_results") or [])
        self._refresh_claimed_goals(tuple(claimed))
        completed = sum(
            "claim_completed" in tuple(result.get("reasons") or ())
            for result in worker_results
        )
        self._executions += completed
        skipped = [result for result in worker_results
                   if _DISPATCH_PERMIT_DENIED in (result.get("reasons") or ())]
        failures = [result for result in worker_results if not result.get("success") and result not in skipped]
        self._last_batch = {
            "accepted": bool(team_result.get("accepted", False)),
            "size": len(worker_results) - len(skipped),
            "task_ids": [str(result.get("task_id", "")) for result in worker_results],
            "reasons": ([_DISPATCH_PERMIT_DENIED] if skipped and not failures
                        else list(team_result.get("reasons") or [])),
            "failures": [
                {
                    "task_id": str(result.get("task_id", "")),
                    "classification": str(result.get("failure_classification", "")),
                    "detail": str(result.get("failure_detail", ""))[:220],
                }
                for result in failures
            ],
            **({"skipped_task_ids": [str(result.get("task_id", "")) for result in skipped]} if skipped else {}),
        }
        # A confirmed stop is not a coordinator fault. Keep its actual unsuccessful result.
        failed = next((item for item in failures if item.get("failure_classification") != "desktop_stopped"), None)
        if failed is not None and not self._last_error.startswith("goal_escalation_failed:"):
            # Never mask an escalation error raised while refreshing this batch's goals.
            self._last_error = f"task_unsuccessful:{failed.get('task_id', '')}"
        return completed

    def _attempt_timestamp(self) -> float | None:
        try:
            value = self._attempt_clock()
            return float(value) if type(value) in (int, float) and math.isfinite(value) else None
        except Exception:  # noqa: BLE001 - optional timing never prevents execution
            return None

    def _report_account_feedback(self, task: Any, *, success: bool) -> None:
        """Hand one finished attempt to the multi-account brain (best-effort).

        Called once per executed task, after its claim is settled. The callback
        resolves the account and decides what to record; any failure here must
        never disturb the loop, because this is learning, not dispatch.
        """
        if self.account_feedback is None:
            return
        try:
            self.account_feedback(task, success)
        except Exception as exc:  # noqa: BLE001 - feedback must never break the loop
            self._last_error = f"account_feedback_failed:{type(exc).__name__}"

    def _settle_dispatch(self, task_id: str, claimed: bool) -> None:
        if self.dispatch_settler is None:
            return
        try:
            self.dispatch_settler(task_id, claimed)
        except Exception as exc:  # noqa: BLE001 - rate bookkeeping must never break the loop
            self._last_error = f"dispatch_settle_failed:{type(exc).__name__}"

    def _reroute_held(self, task_ids: list[str]) -> None:
        if self.quota_rerouter is None:
            return
        goal_ids: set[str] = set()
        for task_id in task_ids:
            try:
                goal_ids.add(self.control_store.goal_id_for_task(task_id))
            except TaskStoreError:
                continue  # a task outside any goal has no plan to re-route against
        for goal_id in sorted(goal_ids):
            try:
                self.quota_rerouter(goal_id)
            except Exception as exc:  # noqa: BLE001 - rerouting must never break the loop
                self._last_error = f"quota_reroute_failed:{type(exc).__name__}"

    def _refresh_claimed_goals(self, task_ids: tuple[str, ...]) -> None:
        if self._last_error.startswith("goal_escalation_failed:"):
            self._last_error = ""  # a fresh refresh reports its own escalation outcome
        goal_ids: set[str] = set()
        for task_id in task_ids:
            try:
                goal_ids.add(self.control_store.goal_id_for_task(task_id))
            except TaskStoreError:
                self._last_error = f"goal_link_not_found:{task_id}"
        for goal_id in sorted(goal_ids):
            try:
                self.control_store.refresh_goal_status(goal_id)
            except TaskStoreError as exc:
                self._last_error = f"goal_refresh_failed:{type(exc).__name__}"
            if self.goal_escalator is not None and self._dispatch_allowed():
                try:
                    self.goal_escalator(goal_id)
                except Exception as exc:  # noqa: BLE001 - escalation must never break the loop
                    self._last_error = f"goal_escalation_failed:{type(exc).__name__}"

    def _read_disk(self) -> dict[str, Any] | None:
        if self.disk_guard is None:
            return None
        try:
            return dict(self.disk_guard.check())
        except Exception as exc:  # noqa: BLE001 - a failed reading must never stop dispatch
            self._last_error = f"disk_check_failed:{type(exc).__name__}"
            return None

    def _refresh_disk_hold(self) -> bool:
        self._disk_hold = bool((self._read_disk() or {}).get("hold"))
        return self._disk_hold

    def _disk_status(self) -> dict[str, Any] | None:
        disk = self._read_disk()
        if disk is not None:
            waiting = self._disk_waiting if disk.get("hold") else ()
            disk["waiting_task_count"] = len(waiting)
            disk["waiting_task_ids"] = list(waiting[:50])
        return disk

    def status(self) -> dict[str, Any]:
        active = [window.id for window in self.control_store.active_windows()]
        with self._lifecycle_lock:
            thread = self._thread
            alive = thread is not None and thread.is_alive()
            recovering = alive and self._recovering and not self._stop.is_set()
            if alive and self._stop.is_set():
                lifecycle = "DRAINING"
            elif recovering:
                lifecycle = "RECOVERING"
            elif alive:
                lifecycle = "RUNNING"
            else:
                lifecycle = "STOPPED"
            accepting_work = lifecycle == "RUNNING"
            inflight_batch = self._dispatch_active
            inflight_task_count = len(self._active_task_ids)
        return {
            "enabled": alive,
            "lifecycle": lifecycle,
            "recovering": recovering,
            "accepting_work": accepting_work,
            "inflight_batch": inflight_batch,
            "inflight_task_count": inflight_task_count,
            "owner": self.owner,
            "ticks": self._ticks,
            "executions": self._executions,
            "last_error": self._last_error,
            "last_batch": dict(self._last_batch),
            "active_window_id": active[-1] if active else "",
            "active_window_ids": active,
            # Unfinished work whose window can no longer dispatch; only an explicit rebind moves it.
            "stranded_goals": list(self.control_store.stranded_goals()),
            "workspace_root": self.workspace_root,
            # Free space and, below the critical floor, the dispatch hold with its waiting tasks.
            "disk": self._disk_status(),
            # Why each ready task is not dispatching: the last refusal per task (run feedback).
            "held": self._held_view(active_window_ids=set(active)),
        }

    HELD_VIEW_LIMIT = 50

    def _note_held(self, task_id: str, reason: str, *, publication_window_id: str = "") -> None:
        held = self.__dict__.setdefault("_held_reasons", {})
        held[task_id] = {"reason": reason[:300], "at": time.time(), "publication_window_id": publication_window_id}
        if len(held) > self.HELD_VIEW_LIMIT * 4:
            for stale in sorted(held, key=lambda key: held[key]["at"])[:len(held) - self.HELD_VIEW_LIMIT]:
                held.pop(stale, None)

    def _held_view(self, *, active_window_ids: set[str] | None = None) -> list[dict[str, Any]]:
        from .landing_loop import PlannedReviewLinkError, planned_review_binding

        held = dict(self.__dict__.get("_held_reasons", {}))
        ready_by_window: dict[str, set[str]] = {}
        view = []
        for task_id, entry in sorted(held.items(), key=lambda item: -item[1]["at"]):
            reason = entry["reason"]
            window_id = entry.get("publication_window_id")
            if window_id:
                if active_window_ids is not None and window_id not in active_window_ids:
                    continue
                if window_id not in ready_by_window:
                    ready_by_window[window_id] = set(self.control_store.ready_window_tasks(window_id))
                if task_id not in ready_by_window[window_id]:
                    continue
                try:
                    goal = self.control_store.get_goal(self.control_store.goal_id_for_task(task_id))
                    if goal.window_id != window_id:
                        continue
                    planned_review_binding(self.control_store, goal, task_id)
                except PlannedReviewLinkError as exc:
                    reason = str(exc)
                except TaskStoreError as exc:
                    if str(exc).startswith(("goal_link_not_found:", "goal_not_found:")):
                        continue
                    # A failed read is no new evidence about the earlier refusal.
                else:
                    continue
            view.append({"task_id": task_id, "reason": reason,
                         "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(entry["at"]))})
            if len(view) >= self.HELD_VIEW_LIMIT:
                break
        return view

    def idle_wait(self, dispatched: int) -> float:
        """How long to wait before the next poll.

        When the pool knows capacity is gone (every account cooling down or a
        quota window resetting), polling every second for hours only burns CPU
        and re-observes the same exhausted accounts. An idle tick may therefore
        sleep until the hinted moment — never past ``IDLE_WAIT_CAP_SECONDS`` and
        never when a dispatch just happened or work is already in flight.
        """
        if dispatched or self.idle_wait_hint is None:
            return self.poll_interval
        with self._lifecycle_lock:
            if self._active_task_ids or self._dispatch_active:
                return self.poll_interval
        try:
            hint = self.idle_wait_hint()
        except Exception:  # noqa: BLE001 - a hint must never stall the loop
            return self.poll_interval
        if not isinstance(hint, (int, float)) or hint <= 0:
            return self.poll_interval
        return max(self.poll_interval, min(float(hint), IDLE_WAIT_CAP_SECONDS))

    def _upgrade_retry_sweep(self, window: Any) -> None:
        """Once per (window, host version): retry steps a host fault or gate stopped.

        Recorded as an operation receipt, so a restart on the same code does not
        sweep again; each retry is authorized like any other dispatch (execute_task
        inside the active window) and goes through GoalService.owner_retry.
        """
        version = str(getattr(self, "host_code_version", "") or "").strip()
        # window id -> monotonic time of the next attempt (inf once finished)
        next_at = self.__dict__.setdefault("_upgrade_sweep_next_at", {})
        authority = self.execution_authority_sha.strip()
        if self.goals is None or not version or time.monotonic() < next_at.get(window.id, 0.0):
            return
        if authority != version:
            # Runs record the execution authority; only when it is the host code can a
            # run prove which code it ran on. An explicit, different authority: no sweep.
            return
        next_at[window.id] = math.inf
        subject = f"upgrade_retry_sweep:{version}"
        try:
            with self.control_store._lock:
                done = self.control_store._conn.execute(
                    "SELECT 1 FROM platform_operation_receipts WHERE window_id = ? AND subject_id = ? LIMIT 1",
                    (window.id, subject)).fetchone() is not None
            if done or not window.repositories:
                return

            def authorize(goal: Any, failed: Any) -> bool:
                return self.autonomy.authorize(
                    window_id=window.id, operation="execute_task", repository=goal.repository,
                    subject_id=failed.id,
                    input_payload={"origin": "host_upgrade_sweep", "host_version": version, "task_id": failed.id})

            retried, finished = self.goals.retry_after_upgrade(
                window.id, host_version=version, authorize=authorize, limit=UPGRADE_SWEEP_BATCH)
            if not finished:
                # A full batch or a refusal that may clear: try again, at most every 5 minutes.
                next_at[window.id] = time.monotonic() + QUOTA_HOLD_RECHECK_SECONDS
                return
            self.control_store.append_receipt(
                window_id=window.id, operation_type="upgrade_retry_sweep", capability="execute_task",
                repository=window.repositories[0], subject_id=subject, decision="allowed",
                reason=f"retried={len(retried)}",
                input_payload={"host_version": version, "retried": [row["from_task_id"] for row in retried]})
        except Exception as exc:  # noqa: BLE001 - a recovery sweep never stops the tick
            # Try again later; a committed retry is not repeated (expected source attempt).
            next_at[window.id] = time.monotonic() + QUOTA_HOLD_RECHECK_SECONDS
            self._last_error = f"upgrade_retry_sweep_failed:{type(exc).__name__}"

    def request_reevaluation(self) -> None:
        """End the idle wait and re-examine stuck goals: an account's quota reset was seen."""
        # A reset may end every dated hold, including one installed after this call
        # by a preparation that started before it.
        self._quota_hold_generation = getattr(self, "_quota_hold_generation", 0) + 1
        self._reevaluate.set()

    def _idle(self, poll_at: float) -> None:
        """Sleep until ``poll_at``, stop, or a requested re-evaluation (seen within 5 s)."""
        while not self._stop.is_set() and not self._reevaluate.is_set():
            remaining = poll_at - time.monotonic()
            if remaining <= 0:
                return
            self._stop.wait(min(remaining, REEVALUATE_POLL_SECONDS))

    def quota_wait(self, wait_seconds: float) -> bool:
        """Delegate a long idle wait to Magpie; ``True`` when capacity returned.

        Opt-in via ``quota_wait_target``; a no-op otherwise. The wait is bounded
        and cancellable by ``self._stop``, so shutdown is never delayed by a
        quota window — the reason this can live in the loop at all.
        """
        if self._stop.is_set() or not self.quota_wait_target or wait_seconds < QUOTA_WAIT_MIN_SECONDS:
            return False
        from .magpie_wait import wait_for_allowance

        budget = int(min(wait_seconds, QUOTA_WAIT_MAX_SECONDS))
        result = wait_for_allowance(self.quota_wait_target, timeout=f"{budget}s",
                                    cancel=_AnySet(self._stop, self._reevaluate))
        if result.get("available"):
            return True
        if result.get("reason") not in (None, "timeout", "allowance_available") and not (
                result.get("reason") == "cancelled" and self._reevaluate.is_set()):
            self._last_error = f"quota_wait_{result['reason']}"
        return False

    def _run(self) -> None:
        current = threading.current_thread()
        try:
            if self._recovering and not self._stop.is_set():
                try:
                    self._reconcile_closed_source_goals(stop_event=self._stop)
                    self._sweep_escalations(stop_event=self._stop)
                finally:
                    with self._lifecycle_lock:
                        self._recovering = False
            reconciled_at = time.monotonic()
            while not self._stop.is_set():
                if self._reevaluate.is_set():
                    self._reevaluate.clear()
                    getattr(self, "_swept", {}).clear()  # every stuck goal is due again
                    try:
                        self._sweep_escalations(stop_event=self._stop)
                    except Exception as exc:  # noqa: BLE001 - a sweep fault must not stop dispatch
                        self._last_error = f"escalation_sweep_failed:{type(exc).__name__}"
                if time.monotonic() - reconciled_at >= self.reconcile_interval:
                    reconciled_at = time.monotonic()
                    try:
                        self.reconcile()
                    except Exception as exc:  # a reconcile fault must not stop dispatch
                        self._last_error = f"reconcile_failed:{type(exc).__name__}"
                    self._maybe_periodic_group_sync()
                elif self._has_due_escalation_sweep():
                    try:
                        self._sweep_escalations(stop_event=self._stop)
                    except Exception as exc:  # noqa: BLE001 - a sweep fault must not stop dispatch
                        self._last_error = f"escalation_sweep_failed:{type(exc).__name__}"
                dispatched = 0
                try:
                    dispatched = self.tick(background=True)
                except Exception as exc:
                    self._last_error = f"coordinator_tick_failed:{type(exc).__name__}"
                wait = self.idle_wait(dispatched)
                poll_at = time.monotonic() + wait
                if self.quota_wait(wait):
                    continue  # allowance is back: poll now instead of sleeping
                # Delegation and local polling share the same idle interval.
                self._idle(poll_at)
        finally:
            # Stop is draining, not cancellation. Retain thread ownership and
            # all original lease/claim semantics until each live batch finishes.
            while True:
                with self._lifecycle_lock:
                    batches = tuple(self._batch_threads)
                if not batches:
                    break
                for batch in batches:
                    batch.join()
            # start() may have raced an already-running manual tick. Do not
            # report STOPPED while that synchronous execution is unfinished.
            self._manual_tick_idle.wait()
            with self._lifecycle_lock:
                self._recovering = False
                self._dispatch_active = False
                if self._thread is current:
                    self._thread = None
                if self._last_error in {
                    "coordinator_stop_timeout",
                    "coordinator_still_draining",
                    "coordinator_stop_requested_from_worker",
                }:
                    self._last_error = ""

    def _maybe_periodic_group_sync(self) -> None:
        """Bounded periodic Magpie group sync; never disrupts dispatch (#1664).

        It runs while tasks run too: a continuous run is rarely idle, and waiting for idle
        meant new Magpie models never became groups. Sync touches no running task: it
        adds group members, rewrites the overrides atomically and adds bindings.
        """
        db_dir = os.environ.get("REVERSE_AGENT_TASK_DB_DIR", "").strip()
        if not db_dir:
            return  # Retain the existing periodic-sync activation boundary.
        store = getattr(self, "binding_store", None)
        state_path = getattr(store, "_state_path", None) or Path(db_dir) / "model_setup_state.json"
        if state_path is None or not Path(state_path).exists():
            return
        state_path = Path(state_path).resolve()
        cache_path = state_path.with_name("magpie_usage_cache.jsonl")
        now_m = time.monotonic()
        try:
            from .group_sync import maybe_periodic_group_sync
            ran, _ = maybe_periodic_group_sync(
                state_path,
                cache_path=cache_path if cache_path.exists() else None,
                last_run_monotonic=getattr(self, "_group_sync_at", None),
                now_monotonic=now_m,
                store=store,
            )
            if ran:
                self._group_sync_at = now_m
        except Exception as exc:  # noqa: BLE001 - periodic sync fault must never stop dispatch
            self._group_sync_at = now_m
            self._last_error = f"group_sync_failed:{type(exc).__name__}"

    def _begin_executor_dispatch(self, task_id: str) -> None:
        if self.dispatch_permit is None:
            return
        claim = getattr(self._claim_local, "claim", None)
        if claim is None or claim[1] != task_id:
            raise _ExecutorDispatchRefused("coordinator_claim_fenced")
        window_id, _, epoch = claim
        try:
            self.control_store.begin_permitted_task_dispatch(
                window_id=window_id, task_id=task_id, owner=self.owner, epoch=epoch,
                dispatch_permit=self._dispatch_allowed,
            )
        except TaskStoreError as exc:
            raise _ExecutorDispatchRefused(str(exc)) from exc
        except sqlite3.Error as exc:
            raise _ExecutorDispatchRefused("dispatch_claim_store_unavailable") from exc
        self._settle_dispatch(task_id, True)

    def _execute_task(self, task_id: str) -> Any:
        if self.task_executor is not None:
            self._begin_executor_dispatch(task_id)
            return self.task_executor(task_id)
        task = self.store.get_task(task_id)
        durable_identity_available = bool(
            self.execution_authority_sha.strip() and self.planning_sha.strip()
        )
        if task.executor_kind == "deterministic_fixture" and not durable_identity_available:
            if task.status != "QUEUED":
                raise TaskStoreError(f"fixture_task_not_queued:{task.status}")
            self._begin_executor_dispatch(task_id)
            return TaskExecutionService(store=self.store, router=self.router).execute(
                task_id, workspace_root=self.workspace_root
            )
        durable = self._durable_service()
        if task.status == "INTERRUPTED":
            window_id = self._execution_window_id(task_id)
            if not window_id or not self.autonomy.authorize(window_id=window_id,
                    operation="resume_task", repository=task.repository, subject_id=task_id,
                    input_payload={"task_id": task_id, "status": task.status}):
                raise TaskStoreError("quota_resume_authority_revoked")
            self.control_store.check_strict_task_admission(window_id, task_id)
            self._begin_executor_dispatch(task_id)
            if task.orchestration_mode == "single":
                return self._resume_interrupted_durable(
                    task_id, lambda tid: durable.resume_single(task_id=tid, lease_owner=self.owner))
            return self._resume_interrupted_durable(
                task_id, lambda tid: durable.resume_sequential_team(task_id=tid, lease_owner=self.owner))
        self._begin_executor_dispatch(task_id)
        if task.orchestration_mode == "single":
            return durable.execute_durable_single(
                task_id=task_id, workspace_root=self.workspace_root, lease_owner=self.owner
            )
        return durable.execute_durable_sequential_team(
            task_id=task_id, workspace_root=self.workspace_root, lease_owner=self.owner
        )

    def _execution_window_id(self, task_id: str) -> str:
        """The window this attempt runs under: its claim's, else its Goal's; never just the newest."""
        claim = getattr(self._claim_local, "claim", None)
        if claim is not None and claim[1] == task_id:
            return claim[0]
        try:
            return self.control_store.get_goal(self.control_store.goal_id_for_task(task_id)).window_id
        except TaskStoreError:
            return ""

    def _durable_service(self) -> DurableExecutionService:
        return DurableExecutionService(
            store=self.store,
            router=self.router,
            binding_resolver=self.binding_resolver,
            lease_provider=self.lease_provider,
            execution_authority_sha=self.execution_authority_sha,
            planning_sha=self.planning_sha,
        )

    def _resume_interrupted_durable(self, task_id: str, resume: Callable[[str], Any]) -> Any:
        """Resume an INTERRUPTED durable run, recovering a redeploy strand (#1515).

        A redeploy changes the host's code identity, so the authority/planning SHA
        recorded when the run started no longer matches and the durable resume
        refuses. That refusal is correct (a run is never resumed under new code),
        but it must close the attempt instead of stranding it: the task becomes
        FAILED ``host_version_changed``, a host fault that the normal retry path
        recovers without spending ``max_retries``.

        A run a restart stopped before PRE_PLANNER has nothing to reconstruct and
        resume refuses it (``pre_pre_planner_no_reconstruction_path``). While it is
        still a pre-dispatch interruption (no prepared worktree, no accepted
        checkpoint, no external-operation row) it is closed the same fenced way as
        FAILED ``orphaned_preparation`` (2026-11-17). Other refusals still raise.
        """
        observed = self._latest_durable_run_identity(task_id)
        try:
            return resume(task_id)
        except DurableResumeError as exc:
            text = str(exc)
            if text.startswith(_HOST_VERSION_REFUSALS):
                classification = HOST_VERSION_CHANGED
            elif text.startswith(_PRE_DISPATCH_REFUSAL) and self._still_pre_dispatch(task_id):
                classification = ORPHANED_PREPARATION
            else:
                raise
            self._fail_redeploy_stranded_task(task_id, detail=text[:220], observed=observed,
                                              classification=classification)
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False,
                validation_command_id="",
                validation_exit_code=-1,
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

    def _latest_durable_run_identity(self, task_id: str) -> tuple[str, str, int] | None:
        with self.store._lock:
            row = self.store._conn.execute(
                "SELECT run_id, lease_owner, lease_epoch FROM durable_runs WHERE task_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()
        return None if row is None else (row["run_id"], row["lease_owner"], int(row["lease_epoch"]))

    def _still_pre_dispatch(self, task_id: str) -> bool:
        with self.store._lock:
            return pre_dispatch_interruption(self.store._conn, self.store.get_task(task_id), own_claim=True)

    def _fail_redeploy_stranded_task(self, task_id: str, *, detail: str,
                                     observed: tuple[str, str, int] | None,
                                     classification: str = HOST_VERSION_CHANGED) -> None:
        """Close a redeploy-stranded INTERRUPTED task as FAILED ``host_version_changed``
        (or, for a pre-dispatch interruption, ``orphaned_preparation``).

        One ``BEGIN IMMEDIATE`` transaction re-validates every identity the close
        depends on and then writes status, failure fields and the event together:
        this coordinator's claim (owner, epoch, window) is still ACTIVE and live,
        the task is still INTERRUPTED, and the durable run is the one observed
        before the resume with the same lease owner/epoch and no live lease. A
        successor that resumed, claimed or re-leased the task in between fails a
        check and nothing is written; the stale handler raises instead, so the
        worker abandons only its own claim.
        """
        prefix = "host_version" if classification == HOST_VERSION_CHANGED else classification
        claim = getattr(self._claim_local, "claim", None)
        if claim is None or claim[1] != task_id:
            raise TaskStoreError(f"{prefix}_close_unfenced:{task_id}")
        window_id, _, epoch = claim
        store = self.store
        with store._lock:
            conn = store._conn
            if conn.in_transaction:
                raise TaskStoreError(f"{prefix}_close_nested_transaction:{task_id}")
            conn.execute("BEGIN IMMEDIATE")
            try:
                reason = self._redeploy_close_refusal(conn, task_id, window_id=window_id, epoch=epoch,
                                                      observed=observed)
                if not reason and classification == ORPHANED_PREPARATION and not pre_dispatch_interruption(
                        conn, store.get_task(task_id), own_claim=True):
                    # Re-checked inside the write: a prepared worktree, an accepted
                    # checkpoint or any external-operation row is never closed here.
                    reason = "not_pre_dispatch"
                if reason:
                    raise TaskStoreError(f"{prefix}_close_fenced:{task_id}:{reason}")
                now = _utc_now()
                changed = conn.execute(
                    "UPDATE tasks SET status = 'FAILED', failure_classification = ?, failure_detail = ?, "
                    "failure_at = ?, updated_at = ? WHERE id = ? AND status = 'INTERRUPTED'",
                    (classification, detail, now, now, task_id)).rowcount
                if changed != 1:
                    raise TaskStoreError(f"{prefix}_close_fenced:{task_id}:task_not_interrupted")
                store._append_event(
                    task_id=task_id, event_type="EXECUTOR_FINISHED", title="Executor failed",
                    description=f"failure_classification={classification}",
                    metadata={"failure_classification": classification, "detail": detail,
                              "claim_epoch": epoch, "run_id": observed[0] if observed else ""})
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def _redeploy_close_refusal(self, conn: Any, task_id: str, *, window_id: str, epoch: int,
                                observed: tuple[str, str, int] | None) -> str:
        now_ms = int(time.time() * 1000)
        claim = conn.execute(
            "SELECT window_id, owner, epoch, status, expires_at_ms FROM platform_coordinator_claims "
            "WHERE task_id = ?", (task_id,)).fetchone()
        if (claim is None or claim["status"] != "ACTIVE" or claim["owner"] != self.owner
                or int(claim["epoch"]) != epoch or claim["window_id"] != window_id
                or int(claim["expires_at_ms"]) <= now_ms):
            return "claim_not_current"
        task = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task is None or task["status"] != "INTERRUPTED":
            return "task_not_interrupted"
        run = conn.execute(
            "SELECT run_id, lease_owner, lease_epoch, lease_expiry_ms FROM durable_runs WHERE task_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()
        if observed is None or run is None or (run["run_id"], run["lease_owner"], int(run["lease_epoch"])) != observed:
            return "durable_run_changed"
        if run["lease_owner"] and int(run["lease_expiry_ms"]) > now_ms:
            return "durable_lease_live"
        return ""
