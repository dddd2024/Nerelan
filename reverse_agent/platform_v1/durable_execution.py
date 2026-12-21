"""Level-1 durable execution for sequential-team orchestration.

Provides checkpoint, resume, lease/fencing, and interrupted-task recovery
for ``orchestration_mode == "sequential_team"``. TaskStore remains the
single authoritative business/run truth; LangGraph checkpoints store only
the orchestration cursor.

Key invariants:
- TaskStore-accepted roles are NEVER re-invoked on recovery.
- LangGraph cursor alone NEVER promotes an unaccepted role.
- Lease epochs are monotonic fencing tokens.
- Stale epoch/owner mutations fail closed.
- Completed accepted checkpoints are append-only and never overwritten.
- Interrupted Coder preserves the linked worktree and partial diff.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import time
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from .model_availability import OWNER_WINDOW_POOL_MISROUTE
from .run_store import (
    InvalidTransitionError,
    TaskEvent,
    TaskStore,
    TaskStoreError,
    _row_to_durable_run,
)
from .repository_workspace import (
    RepositoryWorkspaceError,
    opencode_repository_directory,
    resolve_repository_workspace,
)
from .task_execution import TaskExecutionError, TaskExecutionService
from .task_runtime import ExecutorRuntimeError, ExecutorRouter
from .functional_validation import (CONTRACT_CATEGORY, FUNCTIONAL_COMMAND_ID, accepted_checkpoint_proof, frozen_base,
                                   run_task_validation)
from .artifact_handoff import bind_consumer_input, load_input_binding, prepared_original_base, validation_only_input, model_review_input


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ACCEPTED_CHECKPOINTS = frozenset({
    "PRE_PLANNER",
    "POST_PLANNER",
    "POST_CODER",
    "POST_REVIEWER",
    "POST_VALIDATION",
})

CHECKPOINT_ORDER: tuple[str, ...] = (
    "PRE_PLANNER",
    "POST_PLANNER",
    "POST_CODER",
    "POST_REVIEWER",
    "POST_VALIDATION",
)

CHECKPOINT_INDEX: dict[str, int] = {c: i for i, c in enumerate(CHECKPOINT_ORDER)}

RECOVERY_CLASSIFICATIONS = frozenset({
    "orphan_stale_lease",
    "interrupted",
    "recovering",
    "normal",
})

EXTERNAL_OP_STATES = frozenset({
    "PENDING",
    "DISPATCHED",
    "SUCCESS",
    "FAILED",
    "RECONCILED",
})

LEASE_DEFAULT_EXPIRY_MS = 300_000
LEASE_HEARTBEAT_WINDOW_MS = 60_000
# Wall-clock time passing this much faster than monotonic time between two
# heartbeats means the machine slept (#1321).
SUSPEND_GAP_SECONDS = 30.0
HEARTBEAT_STORAGE_MAX_FAILURES = 3
# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


def _cleanup_unconfirmed_exception(exc: BaseException) -> bool:
    """True when ``exc`` or anything in its cause/context chain reports an owned
    process that could not be confirmed stopped.

    A bare ``subprocess.TimeoutExpired`` escaping an executor counts too: some process
    did not exit in time, and nothing proves it was stopped afterwards. Holding a settled
    attempt costs an Owner look; replacing a live one runs two executors side by side."""
    from .functional_validation import ProcessCleanupUnconfirmed
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if (isinstance(current, (ProcessCleanupUnconfirmed, subprocess.TimeoutExpired))
                or type(current).__name__ == "OwnedCliCleanupUnconfirmedError"):
            return True
        current = current.__cause__ or current.__context__
    return False

class DurableError(Exception):
    """Base exception for durable execution errors."""


class LeaseFencingError(DurableError):
    """Raised when a stale owner/epoch attempts to mutate durable state."""


class DurableResumeError(DurableError):
    """Raised when a resume precondition fails closed."""


class _FixtureCheckoutIdentityError(TaskExecutionError):
    """The fixture returned without a valid identity for its claimed checkout."""


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DurableRun:
    run_id: str
    task_id: str
    execution_id: str
    execution_authority_sha: str
    planning_sha: str
    repository_base_sha: str
    worktree_path: str
    worktree_head_sha: str
    worktree_prepared_at: str
    current_role: str
    role_attempt: int
    accepted_checkpoint: str
    planner_handoff_digest: str
    coder_product_diff_digest: str
    reviewer_handoff_digest: str
    partial_coder_diff_digest: str
    validation_command_id: str
    validation_exit_code: int | None
    validation_output_digest: str
    lease_owner: str
    lease_epoch: int
    heartbeat_at_ms: int
    lease_expiry_ms: int
    checkpoint_db_path: str
    recovery_classification: str
    interrupted_at: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class DurableCheckpoint:
    checkpoint_id: str
    run_id: str
    checkpoint_name: str
    artifact_digest: str
    role_attempt: int
    created_at: str


@dataclass(frozen=True)
class ExternalOperation:
    operation_id: str
    operation_key: str
    idempotency_key: str
    request_digest: str
    state: str
    external_operation_id: str
    result_state: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class LeaseHandle:
    run_id: str
    task_id: str
    execution_id: str
    owner: str
    epoch: int
    expiry_ms: int
    worktree_path: str
    repository_base_sha: str
    checkpoint_db_path: str = ""


@dataclass(frozen=True)
class ResumeContext:
    run: DurableRun
    lease: LeaseHandle
    accepted_checkpoint: str
    current_role: str
    role_attempt: int
    checkpoints: tuple[DurableCheckpoint, ...]


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def _utc_now_ms() -> int:
    return int(time.time() * 1000)


def _short_uuid() -> str:
    return uuid.uuid4().hex[:12]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _checkpoint_rank(name: str) -> int:
    return CHECKPOINT_INDEX.get(name, -1)


def _json_payload(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# Test-only fault injection seam (NOT user-controllable HTTP input)
# ---------------------------------------------------------------------------
# Set to a checkpoint name to raise _CrashSimulated immediately AFTER
# that checkpoint is accepted and BEFORE the next role starts.
_CRASH_SEAM: str | None = None


class _CrashSimulated(BaseException):
    """Simulated abrupt process death for deterministic test-only fault injection.

    Inherits from BaseException (not Exception) so that generic except Exception
    handlers -- including graceful lease release -- DO NOT catch it. This models
    a real OS-level process kill: no chance for cleanup, lease persistence, or
    resource release. The persisted durable run retains the old owner/epoch/expiry
    exactly as it was at the moment of death, requiring stale-lease reconciliation.
    """


def reset_crash_seam() -> None:
    """Clear the crash injection seam. Call between tests."""
    global _CRASH_SEAM
    _CRASH_SEAM = None


def set_crash_after_checkpoint(checkpoint_name: str) -> None:
    """Arm a crash seam after a given checkpoint acceptance. Test-only."""
    global _CRASH_SEAM
    _CRASH_SEAM = checkpoint_name


def _check_crash_seam(checkpoint_name: str = "") -> None:
    global _CRASH_SEAM
    if _CRASH_SEAM is not None and checkpoint_name == _CRASH_SEAM:
        raise _CrashSimulated(f"simulated_crash_after:{_CRASH_SEAM}")


def _checkpoint_name_for_role(role: str) -> str:
    return {
        "planner": "POST_PLANNER",
        "coder": "POST_CODER",
        "reviewer": "POST_REVIEWER",
    }.get(role, "")


class _FakePreparedCtx:
    """Minimal prepared context for resume path where only a Path is available."""
    def __init__(self, worktree: Any) -> None:
        self.worktree = Path(worktree) if not isinstance(worktree, Path) else worktree
        self.execution_id = ""


class _DurableFencedExecutorStore:
    """Capability-safe executor-facing store facade with explicit allowlist.

    Binds run_id, task_id, owner, epoch at construction. Only these public
    capabilities are exposed:

    - get_task(task_id)  : must match the bound task_id exactly
    - add_evidence(...)  : fenced evidence persistence
    - append_usage_observation(...) : fenced sanitized usage persistence
    - active_usage_reservation(...) : fenced reservation observation
    - executor_context(...), executor_prompt_parts(...) : read-only, lease-bound projections
    - resume_chain(task_id) : read-only identity/session facts of the retry chain

    NO __getattr__ passthrough. All other TaskStore methods
    (set_state, transition_to, set_changed_files, set_validation_result,
    classify_failure, create_task, create_task_and_execute, _conn, etc.)
    are inaccessible by construction -- they are simply not attributes of
    this facade. Attempting attribute access on them raises AttributeError.
    """
    __slots__ = ("_store", "_run_id", "_task_id", "_owner", "_epoch")

    def __init__(
        self,
        store: TaskStore,
        run_id: str,
        task_id: str,
        owner: str,
        epoch: int,
    ) -> None:
        self._store = store
        self._run_id = run_id
        self._task_id = task_id
        self._owner = owner
        self._epoch = epoch

    def get_task(self, task_id: str) -> Any:
        if task_id != self._task_id:
            raise TaskStoreError(
                f"durable_single_fenced_get_task:{task_id}:"
                f"expected:{self._task_id}"
            )
        return self._store.get_task(task_id)

    @property
    def desktop_stop(self):
        with self._store._lock:
            return self._store._desktop_stops.get(self._task_id)

    def finish_desktop_stream(self, signal) -> None:
        # Serialize the last accepted stop with withdrawal of the control.
        with self._store._lock:
            if self._store._desktop_stops.get(self._task_id) is signal:
                del self._store._desktop_stops[self._task_id]

    def executor_context(self, *, task_id: str, workspace: Any, expected_head: str) -> str:
        return self.executor_prompt_parts(task_id=task_id, workspace=workspace,
                                          expected_head=expected_head, title="")[1]

    def executor_prompt_parts(self, *, task_id: str, workspace: Any, expected_head: str,
                              title: str) -> tuple[str, str]:
        """Project through the real store without exposing its mutation APIs."""
        from .context_builder import executor_prompt_parts
        if task_id != self._task_id:
            raise TaskStoreError("durable_context_task_mismatch")
        with self._store._lock:
            if self._store._conn.in_transaction:
                raise TaskStoreError("durable_context_snapshot_nested")
            def check() -> None:
                self._store._validate_durable_lease(self._run_id, self._owner, self._epoch)
                row = self._store._conn.execute(
                    "SELECT task_id,execution_id,lease_expiry_ms,worktree_path,worktree_head_sha "
                    "FROM durable_runs WHERE run_id=?",
                    (self._run_id,)).fetchone()
                if (row is None or row["task_id"] != task_id
                        or row["execution_id"] != self._store.get_task(task_id,event_limit=0).execution_id
                        or row["lease_expiry_ms"] <= _utc_now_ms()
                        or not row["worktree_path"] or Path(workspace).resolve() != Path(row["worktree_path"]).resolve()
                        or expected_head != row["worktree_head_sha"]):
                    raise TaskStoreError("durable_context_lease_invalid")
            check()
            parts = executor_prompt_parts(self._store, task_id=task_id, workspace=workspace,
                                          expected_head=expected_head, title=title)
            check()
            return parts

    def add_evidence(
        self,
        task_id: str,
        *,
        category: str,
        label: str,
        value: str,
        status: str,
        detail: str = "",
        raw_json_digest: str = "",
    ) -> Any:
        if task_id != self._task_id:
            raise TaskStoreError(
                f"durable_single_fenced_add_evidence:{task_id}:"
                f"expected:{self._task_id}"
            )
        return self._store._fenced_add_evidence(
            self._run_id, self._task_id,
            category=category,
            label=label,
            value=value,
            status=status,
            detail=detail,
            raw_json_digest=raw_json_digest,
            owner=self._owner,
            epoch=self._epoch,
        )

    def append_usage_observation(self, task_id: str, **observation: Any) -> Any:
        if task_id != self._task_id:
            raise TaskStoreError(
                f"durable_single_fenced_usage:{task_id}:"
                f"expected:{self._task_id}"
            )
        return self._store._fenced_append_usage_observation(
            self._run_id,
            self._task_id,
            **observation,
            owner=self._owner,
            epoch=self._epoch,
        )

    def resume_chain(self, task_id: str) -> list[dict[str, str]]:
        """Read-only identity and session facts of this Task's retry chain (native resume).

        Bound to this run's Task and lease; returns plain values, never a store handle.
        """
        from .codex_executor import resume_chain
        if task_id != self._task_id:
            raise TaskStoreError("durable_resume_task_mismatch")
        self._store._validate_durable_lease(self._run_id, self._owner, self._epoch)
        return resume_chain(self._store, task_id)

    def quota_resume_context(self, task_id):
        if task_id != self._task_id:
            raise TaskStoreError("durable_quota_task_mismatch")
        self._store._validate_durable_lease(self._run_id, self._owner, self._epoch)
        row = self._store._conn.execute(
            "SELECT payload_json FROM quota_partial_checkpoints WHERE run_id=? AND state='RESUMING'",
            (self._run_id,)).fetchone()
        if row is None:
            return ""
        value = self._store._verify_quota_resume(task_id)
        return ("\n\nSaved interrupted work (context only; current task authority still applies):\n"
                + value["summary"] + "\nRemaining work:\n" + value["remaining_work"])

    def native_quota(self, task_id, prepared):
        """Return a host-bound controller; no raw store capability reaches a child."""
        if task_id != self._task_id:
            raise TaskStoreError("durable_quota_task_mismatch")
        from .native_quota import NativeQuota
        snapshot = self._store.native_quota_snapshot(self._run_id, self._owner, self._epoch)
        if snapshot is None:
            return None
        return NativeQuota(self._store, self._run_id, self._owner, self._epoch,
                           prepared, snapshot)

    def active_usage_reservation(self, task_id: str) -> dict[str, int]:
        if task_id != self._task_id:
            raise TaskStoreError(
                f"durable_single_fenced_reservation:{task_id}:"
                f"expected:{self._task_id}"
            )
        return self._store._fenced_active_usage_reservation(
            self._run_id,
            self._task_id,
            owner=self._owner,
            epoch=self._epoch,
        )

    def active_usage_budget_snapshot(self, task_id: str) -> dict[str, int]:
        if task_id != self._task_id:
            raise TaskStoreError(
                f"durable_single_fenced_budget_snapshot:{task_id}:"
                f"expected:{self._task_id}"
            )
        return self._store._fenced_active_usage_budget_snapshot(
            self._run_id,
            self._task_id,
            owner=self._owner,
            epoch=self._epoch,
        )


class _DurableFencedCallback:
    """Persist executor events and bind deferred server diagnostics to their role."""
    def __init__(
        self,
        store: TaskStore,
        run_id: str,
        task_id: str,
        owner: str,
        epoch: int,
        *,
        forward: Callable[[str, dict[str, Any]], None] | None = None,
        on_persisted: Callable[[TaskEvent], None] | None = None,
    ) -> None:
        self._store = store
        self._run_id = run_id
        self._task_id = task_id
        self._owner = owner
        self._epoch = epoch
        self._forward = forward
        self._on_persisted = on_persisted

    def bind_server_progress(self) -> Callable[[str, dict[str, Any]], None] | None:
        # Capture the current authoritative role before dispatch. A busy store can skip diagnostics.
        if not isinstance(self._store, TaskStore) or not self._store._lock.acquire(blocking=False):
            return None
        try:
            run = self._store._get_durable_run(self._run_id)
            role_scope = (run.current_role, run.role_attempt, run.accepted_checkpoint)
        except (TaskStoreError, sqlite3.Error):
            return None
        finally:
            self._store._lock.release()

        def persist(task_id: str, event: dict[str, Any]) -> None:
            if task_id != self._task_id:
                return
            try:
                self._store._handle_server_progress(
                    task_id, event, lease=(self._run_id, self._owner, self._epoch), role_scope=role_scope,
                )
            except (TaskStoreError, sqlite3.Error):
                pass
        return persist

    def __call__(self, task_id: str, event: dict[str, Any]) -> None:
        if self._forward is not None:
            self._forward(task_id, event)
            return
        try:
            persisted = self._store._fenced_add_event(
                self._run_id, self._task_id,
                event_type=event.get("type", "EXECUTOR_FINISHED"),
                title=event.get("title", "Executor event"),
                description=event.get("description", ""),
                raw_log=event.get("raw_log", ""),
                metadata=event.get("metadata"),
                owner=self._owner,
                epoch=self._epoch,
            )
            if self._on_persisted is not None and task_id == self._task_id:
                self._on_persisted(persisted)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Strict checkpoint serialization helper
# ---------------------------------------------------------------------------

def _make_strict_saver(conn: Any) -> Any:
    """Create a SqliteSaver with explicit restricted serialization.

    Uses JsonPlusSerializer with allowed_msgpack_modules=None so that only
    the built-in safe msgpack types are accepted. Any attempt to revive an
    arbitrary Python object via msgpack extension types is refused.
    """
    from langgraph.checkpoint.sqlite import SqliteSaver
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
    serde = JsonPlusSerializer(allowed_msgpack_modules=None)
    return SqliteSaver(conn=conn, serde=serde)


def _check_strict_serde_active(saver: Any) -> bool:
    """Verify the saver has strict serialization configured.

    Strict means _allowed_msgpack_modules is None (only safe built-in types
    allowed) or an empty tuple/set (no additional user modules allowed).
    """
    serde = getattr(saver, "serde", None)
    if serde is None:
        return False
    allowed = getattr(serde, "_allowed_msgpack_modules", True)
    if allowed is None:
        return True
    if isinstance(allowed, (tuple, set, frozenset)) and len(allowed) == 0:
        return True
    return False


# ---------------------------------------------------------------------------
# Heartbeat lifecycle
# ---------------------------------------------------------------------------

class _HeartbeatContext:
    """Bounded background heartbeat thread for a durable lease.

    Runs heartbeat updates at the configured interval while a role is
    executing. Stops automatically when the wrapped callable returns.
    Wrapped SQLite BUSY/LOCKED errors get at most three consecutive failed
    calls; stop_reason and a finite warning identify permanent renewal loss.
    Existing SQLite/RLock waits are not interrupted by the retry stop event.
    Does NOT stop on _CrashSimulated (BaseException), modeling abrupt
    process death where the heartbeat disappears and the lease expires.
    """

    def __init__(
        self,
        *,
        store: TaskStore,
        run_id: str,
        owner: str,
        epoch: int,
        expiry_ms: int,
        heartbeat_window_ms: int,
    ) -> None:
        self.store = store
        self.run_id = run_id
        self.owner = owner
        self.epoch = epoch
        self.expiry_ms = expiry_ms
        self.heartbeat_window_ms = heartbeat_window_ms
        self._stop_event: Any = None
        self._thread: Any = None
        self._active = False
        self.stop_reason: str | None = None

    def heartbeat_during(self, fn: Callable[[], Any]) -> Any:
        self._stop_event = threading.Event()
        self.stop_reason = None
        self._active = True
        self._thread = threading.Thread(
            target=self._heartbeat_loop, daemon=True, name="durable-hb"
        )
        self._thread.start()
        try:
            return fn()
        finally:
            self._stop()

    def _heartbeat_loop(self) -> None:
        failures = 0
        renewal_deadline = time.monotonic() + self.expiry_ms / 1000.0
        last_wall, last_mono = time.time(), time.monotonic()
        while not self._stop_event.is_set():
            attempt_at = time.monotonic()
            # The monotonic clock stops while the machine sleeps on some platforms; the wall
            # clock and the persisted expiry do not. A gap between them means this holder
            # slept (#1321). Where monotonic time counts sleep, the deadline below would
            # trip first, so a detected sleep skips it and asks the store instead.
            slept = (time.time() - last_wall) - (attempt_at - last_mono) >= SUSPEND_GAP_SECONDS
            if attempt_at >= renewal_deadline and not slept:
                self.stop_reason = "lease_expired"
                break
            try:
                self.store._heartbeat_durable_lease(
                    self.run_id, self.owner, self.epoch, self.expiry_ms,
                    **({"renew_expired": True} if slept else {}),
                )
            except TaskStoreError as exc:
                cause = exc.__cause__
                error_code = getattr(cause, "sqlite_errorcode", None)
                transient = (str(exc).startswith("heartbeat_durable_lease_failed:")
                    and isinstance(cause, sqlite3.OperationalError)
                    and isinstance(error_code, int)
                    and error_code & 0xff in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})
                if not transient:
                    code = str(exc).partition(":")[0]
                    self.stop_reason = code if code in {
                        "lease_fenced", "lease_expired", "durable_run_not_found"} else "heartbeat_error"
                    break
                failures += 1
                if failures >= HEARTBEAT_STORAGE_MAX_FAILURES:
                    self.stop_reason = "storage_retry_exhausted"
                    break
                remaining = renewal_deadline - time.monotonic()
                if remaining <= 0:
                    self.stop_reason = "lease_expired"
                    break
                self._stop_event.wait(timeout=min(1.0, self.heartbeat_window_ms / 1000.0 * 0.1, remaining))
                continue
            failures = 0
            last_wall, last_mono = time.time(), time.monotonic()
            # Conservative deadline: SQL may itself have waited for a writer.
            # The store also checks persisted expiry inside its write transaction.
            renewal_deadline = attempt_at + self.expiry_ms / 1000.0
            self._stop_event.wait(
                timeout=self.heartbeat_window_ms / 1000.0 * 0.6
            )
        self._active = False
        if self.stop_reason is not None:
            logging.getLogger(__name__).warning("durable_heartbeat_stopped:%s run_id=%s",
                                               self.stop_reason, self.run_id)

    def _stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self._active = False

    @property
    def active(self) -> bool:
        return self._active


# ---------------------------------------------------------------------------
# Durable Execution Service
# ---------------------------------------------------------------------------


# One agent turn may run this long. Free models are slow: 300 s timed out every free-model task
# in the first real team runs. Trusted host configuration only (never a request field); it stays
# bounded at one hour. Nerelan enforces the deadline and renews the coordinator claim.
DEFAULT_EXECUTOR_TIMEOUT_SECONDS = 600
MAX_EXECUTOR_TIMEOUT_SECONDS = 3600


def executor_timeout_seconds() -> int:
    raw = os.environ.get("REVERSE_AGENT_EXECUTOR_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return DEFAULT_EXECUTOR_TIMEOUT_SECONDS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_EXECUTOR_TIMEOUT_SECONDS
    return max(60, min(value, MAX_EXECUTOR_TIMEOUT_SECONDS))

# Total bound on one attempt in a continuous Owner window (#1551): a runaway guard, not
# the stop condition. REVERSE_AGENT_EXECUTOR_RUNAWAY_SECONDS overrides within the range.
DEFAULT_RUNAWAY_SECONDS = 24 * 3600
MIN_RUNAWAY_SECONDS = MAX_EXECUTOR_TIMEOUT_SECONDS


def executor_runaway_seconds() -> int:
    raw = os.environ.get("REVERSE_AGENT_EXECUTOR_RUNAWAY_SECONDS", "").strip()
    try:
        value = int(raw) if raw else DEFAULT_RUNAWAY_SECONDS
    except ValueError:
        value = DEFAULT_RUNAWAY_SECONDS
    return max(MIN_RUNAWAY_SECONDS, min(value, DEFAULT_RUNAWAY_SECONDS))


def _continuous_owner_task(store: TaskStore, task_id: str) -> bool:
    """True when ``task_id`` belongs to a Goal of a continuous (no-expiry) Owner window."""
    from .control_store import OWNER_WINDOW_MODE
    try:
        with store._lock:
            row = store._conn.execute(
                "SELECT 1 FROM platform_goal_task_links l "
                "JOIN platform_goals g ON g.id=l.goal_id AND g.revision=l.goal_revision "
                "JOIN platform_autonomous_windows w ON w.id=g.window_id "
                "WHERE l.task_id=? AND w.confirmation_mode=? AND w.expires_at='' LIMIT 1",
                (task_id, OWNER_WINDOW_MODE)).fetchone()
    except sqlite3.Error:
        return False  # no control tables (library store): an ordinary bounded attempt
    return row is not None


def _require_owner_window_pool(store: TaskStore, task: Any, resolution: Any, policy_ref: str) -> None:
    """In an Owner window, the binding a Task runs on must be one the Owner was shown.

    Routing picks the binding per Task and may reroute on quota, so the Owner
    confirms a pool, not one binding. A continuous window checks the live pool
    instead (Owner decision 2026-11-17, #1667); the receipt must still exist.
    Read-only guard, before any CLI launch.
    """
    from .window_pool import eligible_pool
    from .control_store import OWNER_WINDOW_MODE, OWNER_WINDOW_RECEIPT
    try:
        with store._lock:
            window = store._conn.execute(
                "SELECT w.id,w.confirmation_mode,w.expires_at FROM platform_goal_task_links l "
                "JOIN platform_goals g ON g.id=l.goal_id AND g.revision=l.goal_revision "
                "JOIN platform_autonomous_windows w ON w.id=g.window_id "
                "WHERE l.task_id=?", (task.id,)).fetchone()
            # Adoption keeps frozen task contracts, including their policy_ref.
            # Enforce the current Owner receipt rather than the source's wider pool.
            if window is None or window["confirmation_mode"] != OWNER_WINDOW_MODE:
                window = store._conn.execute(
                "SELECT id, confirmation_mode, expires_at FROM platform_autonomous_windows "
                "WHERE policy_id = ? ORDER BY created_at DESC LIMIT 1", (policy_ref,)).fetchone()
            if window is None or window["confirmation_mode"] != OWNER_WINDOW_MODE:
                return
            rows = store._conn.execute(
                "SELECT r.evidence_json FROM platform_operation_receipts r "
                "JOIN platform_goal_task_links l ON l.goal_id = r.subject_id "
                "WHERE l.task_id = ? AND r.window_id = ? AND r.operation_type = ? "
                "AND r.decision = 'allowed' AND r.confirmation_mode = ?",
                (task.id, window["id"], OWNER_WINDOW_RECEIPT, OWNER_WINDOW_MODE)).fetchall()
        if len(rows) != 1:
            raise ValueError("missing_or_ambiguous_receipt")
        if resolution is None:
            raise ValueError("no_binding")
        pool, _source = eligible_pool(store, json.loads(rows[0]["evidence_json"])["approved_pool"],
                                      continuous=window["expires_at"] == "")
        observed = {
            "binding_ref": resolution.binding_ref,
            "model_id": resolution.model_id,
            "connection_id": resolution.connection_id,
            "executor_id": resolution.executor_id,
            "provider_id": resolution.provider_id,
            "auth_method": resolution.auth_method,
            "base_url": resolution.base_url,
        }
        if not isinstance(pool, list) or observed not in pool:
            raise ValueError("binding_outside_confirmed_pool")
    except Exception as exc:
        raise ExecutorRuntimeError(OWNER_WINDOW_POOL_MISROUTE) from exc


def _require_native_owner_execution_binding(store: TaskStore, task: Any, resolution: Any) -> None:
    """Enforce the exact nonsecret binding approved in a native Owner receipt.

    The saved Task normally contains only a mutable binding_ref. Native Owner
    admission instead records the chosen effective model/connection in the same
    SQLite transaction as its Task. Re-resolution at dispatch must not silently
    substitute a different model or connection. Read-only guard, before CLI launch.
    """
    policy_ref = getattr(task, "policy_ref", "")
    if not policy_ref:
        return
    _require_owner_window_pool(store, task, resolution, policy_ref)
    if getattr(task, "executor_kind", "") != "codex":
        return
    try:
        with store._lock:
            native_window = store._conn.execute(
                "SELECT confirmation_mode FROM platform_autonomous_windows "
                "WHERE policy_id = ? ORDER BY created_at DESC LIMIT 1",
                (policy_ref,),
            ).fetchone()
            # Ordinary pre-existing Codex windows keep their legacy behavior.
            # Only windows atomically marked by native Owner admission are pinned.
            if native_window is None or native_window["confirmation_mode"] != "NATIVE_OWNER":
                return
            rows = store._conn.execute(
                "SELECT r.evidence_json FROM platform_operation_receipts r "
                "JOIN platform_goal_task_links l ON l.goal_id = r.subject_id "
                "JOIN platform_goals g ON g.id = l.goal_id AND g.revision = l.goal_revision "
                "JOIN platform_autonomous_windows w ON w.id = r.window_id "
                "WHERE l.task_id = ? AND w.policy_id = ? "
                "AND r.operation_type = 'native_goal_admission' AND r.decision = 'allowed'",
                (task.id, policy_ref),
            ).fetchall()
        if len(rows) != 1:
            raise ValueError("missing_or_ambiguous_receipt")
        proof = json.loads(rows[0]["evidence_json"])
        expected = proof["approved_binding"]
        observed = {
            "binding_ref": resolution.binding_ref,
            "model_id": resolution.model_id,
            "connection_id": resolution.connection_id,
            "executor_id": resolution.executor_id,
            "provider_id": resolution.provider_id,
            "auth_method": resolution.auth_method,
            "base_url": resolution.base_url,
        }
        if (type(expected) is not dict or expected != observed
                or resolution.relay_required
                or resolution.executor_id != "codex"):
            raise ValueError("binding_changed")
    except Exception as exc:
        raise ExecutorRuntimeError("native_owner_execution_binding_changed_or_missing") from exc


class DurableExecutionService:
    """Level-1 durable sequential-team execution with lease fencing.

    Wraps TaskExecutionService and TaskStore to provide:
    - durable run creation and lease acquisition;
    - epoch-based lease fencing;
    - append-only checkpoint acceptance;
    - TaskStore-wins resume semantics;
    - external operation journal;
    - startup stale-run reconciliation.
    """

    def __init__(
        self,
        *,
        store: TaskStore,
        router: ExecutorRouter,
        binding_resolver: Any | None = None,
        lease_provider: Any | None = None,
        expiry_ms: int = LEASE_DEFAULT_EXPIRY_MS,
        heartbeat_window_ms: int = LEASE_HEARTBEAT_WINDOW_MS,
        execution_authority_sha: str | None = None,
        planning_sha: str | None = None,
    ) -> None:
        self.store = store
        self.router = router
        self.binding_resolver = binding_resolver
        self.lease_provider = lease_provider
        self.expiry_ms = expiry_ms
        self.heartbeat_window_ms = heartbeat_window_ms
        self._execution_authority_sha = execution_authority_sha
        self._planning_sha = planning_sha
        self._validate_trusted_lease_config()
        self._execution_service = TaskExecutionService(
            store=store,
            router=router,
            binding_resolver=binding_resolver,
            lease_provider=lease_provider,
        )

    def _validate_trusted_lease_config(self) -> None:
        if self.expiry_ms <= 0:
            raise TaskExecutionError(
                f"durable_trusted_expiry_ms_non_positive:{self.expiry_ms}"
            )
        if self.heartbeat_window_ms <= 0:
            raise TaskExecutionError(
                f"durable_trusted_heartbeat_window_ms_non_positive:"
                f"{self.heartbeat_window_ms}"
            )
        if self.heartbeat_window_ms >= self.expiry_ms:
            raise TaskExecutionError(
                f"durable_trusted_heartbeat_cannot_renew_before_expiry:"
                f"heartbeat_window_ms={self.heartbeat_window_ms}:"
                f"expiry_ms={self.expiry_ms}"
            )

    @staticmethod
    def _normalize_identity(value: str | None) -> str:
        if value is None:
            return ""
        return value.strip()

    def _trusted_authority_sha(self) -> str:
        return self._normalize_identity(self._execution_authority_sha)

    def _trusted_planning_sha(self) -> str:
        return self._normalize_identity(self._planning_sha)

    def _assert_trusted_identity_for_execute(self) -> None:
        auth = self._trusted_authority_sha()
        plan = self._trusted_planning_sha()
        if not auth:
            raise TaskExecutionError(
                "durable_trusted_identity_missing:"
                "execution_authority_sha is empty/whitespace/None"
            )
        if not plan:
            raise TaskExecutionError(
                "durable_trusted_identity_missing:"
                "planning_sha is empty/whitespace/None"
            )

    def _assert_trusted_identity_for_resume(
        self,
        *,
        execution_authority_sha: str | None = None,
        planning_sha: str | None = None,
    ) -> tuple[str, str]:
        auth = execution_authority_sha
        if auth is None:
            auth = self._execution_authority_sha
        plan = planning_sha
        if plan is None:
            plan = self._planning_sha
        auth_norm = self._normalize_identity(auth)
        plan_norm = self._normalize_identity(plan)
        if not auth_norm:
            raise DurableResumeError(
                "trusted_authority_sha_missing:"
                "execution_authority_sha is empty/whitespace/None"
            )
        if not plan_norm:
            raise DurableResumeError(
                "trusted_planning_sha_missing:"
                "planning_sha is empty/whitespace/None"
            )
        return auth_norm, plan_norm

    # ---------------------------------------------------------------
    # First execution (non-resume)
    # ---------------------------------------------------------------

    def execute_durable_sequential_team(
        self,
        task_id: str,
        *,
        workspace_root: str,
        lease_owner: str = "local",
        repository_base_sha: str = "",
        checkpointer: Any | None = None,
    ) -> TaskExecutionOutcome:
        """Execute a new durable sequential-team run with atomic lease acquisition.

        Trusted identity (execution_authority_sha, planning_sha) MUST be
        non-empty. None, empty, or whitespace-only values all fail closed
        BEFORE durable run creation.
        """
        from .unknown_claim_isolation import refuse_held
        refuse_held(self.store, task_id)
        self._assert_trusted_identity_for_execute()
        task = self.store.get_task(task_id)
        if task.executor_kind == "opencode":
            try:
                resolve_repository_workspace(task.repository)
            except RepositoryWorkspaceError as exc:
                raise TaskExecutionError(
                    str(exc)
                )
        lease = self._acquire_or_find_lease(
            task_id, lease_owner, "", workspace_root
        )
        _hb = _HeartbeatContext(
            store=self.store,
            run_id=lease.run_id,
            owner=lease.owner,
            epoch=lease.epoch,
            expiry_ms=self.expiry_ms,
            heartbeat_window_ms=self.heartbeat_window_ms,
        )
        try:
            return _hb.heartbeat_during(
                lambda: self._execute_with_lease(
                    task_id,
                    workspace_root,
                    lease,
                    checkpointer=checkpointer,
                )
            )
        except _CrashSimulated:
            raise
        except Exception as exc:
            self._fail_dispatch(task_id, lease, exc)
            raise

    # ---------------------------------------------------------------
    # Single-mode durable execution
    # ---------------------------------------------------------------

    def execute_durable_single(
        self,
        task_id: str,
        *,
        workspace_root: str,
        lease_owner: str = "task-api",
        preprepared_worktree: str | Path | None = None,
    ) -> Any:
        """Execute a new durable single-mode run with atomic lease acquisition.

        Mirrors the sequential-team durable path: one /execute yields
        exactly one durable run with owner+epoch fencing, heartbeat,
        worktree/authority identity persistence, checkpoint acceptance,
        external-operation journaling, and resume-capable terminal state.
        """
        from .task_execution import TaskExecutionOutcome
        from .unknown_claim_isolation import refuse_held
        refuse_held(self.store, task_id)
        self._assert_trusted_identity_for_execute()
        task = self.store.get_task(task_id)
        if task.orchestration_mode != "single":
            raise TaskExecutionError(
                f"durable_single_wrong_mode:{task_id}:actual={task.orchestration_mode}"
            )
        if task.executor_kind in {"opencode", "codex", "claude_code"}:
            try:
                resolve_repository_workspace(task.repository)
            except RepositoryWorkspaceError as exc:
                raise TaskExecutionError(
                    str(exc)
                )
        lease = self._acquire_or_find_lease(
            task_id, lease_owner, "", workspace_root
        )
        _hb = _HeartbeatContext(
            store=self.store,
            run_id=lease.run_id,
            owner=lease.owner,
            epoch=lease.epoch,
            expiry_ms=self.expiry_ms,
            heartbeat_window_ms=self.heartbeat_window_ms,
        )
        desktop = task_id in self.store._desktop_stops
        try:
            outcome = _hb.heartbeat_during(
                lambda: self._execute_single_with_lease(
                    task_id, workspace_root, lease,
                    preprepared_worktree=preprepared_worktree,
                )
            )
            # A one-shot task has no automatic resume. Once its own CLI has
            # stopped and the call settled, release this exact lease. The
            # coordinator still holds the claim until draft capture finishes.
            if desktop and not outcome.success:
                from .goal_service import _explicit_cleanup_uncertainty, _unresolved_external_operations
                with self.store._lock:
                    final = self.store.get_task(task_id, event_limit=0)
                    if (final.status in {"FAILED", "BLOCKED"} and not _explicit_cleanup_uncertainty(final)
                            and not _unresolved_external_operations(self.store._conn, task_id)):
                        self.store._release_durable_lease(lease.run_id, lease.owner, lease.epoch)
            return outcome
        except _CrashSimulated:
            raise
        except Exception as exc:
            self._fail_dispatch(task_id, lease, exc)
            raise

    def _fence_workspace(self, worktree: Any, lease: LeaseHandle, *,
                         verify_only: bool = False) -> None:
        """Component probe only; production execution does not call this helper.

        Disabled by default: with ``REVERSE_AGENT_WORKSPACE_FENCE`` unset this is
        a no-op. Post-executor artifact collection and recovery takeover remain
        deferred until their real execution paths have independent verification.
        """
        from .workspace_fence import WorkspaceFenced, fence_workspace

        try:
            fence_workspace(Path(worktree), run_id=lease.run_id, owner=lease.owner,
                            epoch=lease.epoch, verify_only=verify_only)
        except WorkspaceFenced as exc:
            raise TaskExecutionError(str(exc)) from exc

    def _fail_dispatch(self, task_id: str, lease: LeaseHandle, exc: Exception) -> None:
        """Publish a sanitized dispatch failure while this worker still owns the run."""
        from .binding_resolver import BindingResolutionError
        from .run_store import TERMINAL_STATUSES

        # A saved pause must be reconciled, never overwritten by generic failure cleanup.
        with self.store._lock:
            pending = self.store._conn.execute(
                "SELECT 1 FROM quota_partial_checkpoints WHERE run_id=? AND request_epoch=? AND state='PAUSED'",
                (lease.run_id, lease.epoch)).fetchone()
            if pending:
                return
        classification = "executor_dispatch_failed"
        if isinstance(exc, BindingResolutionError):
            # Resolver codes are finite public identifiers; never persist arbitrary
            # exception text (which can contain provider or filesystem details).
            code = str(exc).split(":", 1)[0]
            if code and all(c.isascii() and (c.isalnum() or c == "_") for c in code):
                classification = f"binding_resolution_failed:{code}"
        elif isinstance(exc, ExecutorRuntimeError) and str(exc) == OWNER_WINDOW_POOL_MISROUTE:
            classification = OWNER_WINDOW_POOL_MISROUTE
        try:
            if self.store.get_task(task_id).status not in TERMINAL_STATUSES:
                self.store._fenced_terminalize(
                    lease.run_id, task_id, terminal_status="FAILED",
                    validation_command_id="", validation_exit_code=-1,
                    validation_output_digest="", failure_classification=classification,
                    failure_detail=classification, owner=lease.owner, epoch=lease.epoch,
                )
                self.store._fenced_add_event(
                    lease.run_id, task_id, event_type="EXECUTOR_FINISHED",
                    title="Executor dispatch failed", description=classification,
                    owner=lease.owner, epoch=lease.epoch,
                )
        except TaskStoreError:
            # A reconciler or newer owner has revoked this worker's authority.
            pass
        finally:
            try:
                self.store._release_durable_lease(lease.run_id, lease.owner, lease.epoch)
            except TaskStoreError:
                pass

    def _execute_single_with_lease(
        self,
        task_id: str,
        workspace_root: str,
        lease: LeaseHandle,
        *,
        preprepared_worktree: str | Path | None = None,
    ) -> Any:
        """Execute a durable single-mode run: one executor dispatch,
        fenced checkpoints, validation, terminalization.

        Checkpoint sequence:
          PRE_PLANNER -> POST_PLANNER -> POST_CODER ->
          POST_REVIEWER -> POST_VALIDATION

        Semantics for single mode:
          PRE_PLANNER:  durable run established, before dispatch
          POST_PLANNER: executor dispatch completed, result accepted
          POST_CODER:   changed files durably persisted
          POST_REVIEWER: validation-ready state accepted
          POST_VALIDATION: validation completed
        """
        from .task_execution import TaskExecutionOutcome
        from .task_runtime import LocalValidationRunner
        from .opencode_executor import (
            _collect_product_diff,
            _collect_final_product_files,
        )

        self.store._validate_durable_lease(lease.run_id, lease.owner, lease.epoch)

        if model_review_input(self.store.get_task(task_id)):
            return self._execute_model_review(task_id, workspace_root, lease)

        artifact_failure = self._admit_artifact_input(task_id, lease, resume=False)
        if artifact_failure is not None:
            return artifact_failure
        run = self.store._get_durable_run(lease.run_id)

        if run.accepted_checkpoint == "POST_VALIDATION":
            if self._has_functional_contract(task_id):
                return self._functional_checkpoint_outcome(task_id, run, lease)
            stored = self.store.get_task(task_id)
            review_status = (
                "READY_FOR_REVIEW_FIXTURE"
                if stored.executor_kind == "deterministic_fixture"
                else "READY_FOR_REVIEW"
            )
            if stored.status == review_status:
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=run.execution_id,
                    success=True,
                    validation_command_id=run.validation_command_id or "git_diff_check",
                    validation_exit_code=run.validation_exit_code or 0,
                )
            raise TaskExecutionError(
                f"durable_single_post_validation_without_ready:{task_id}"
            )

        task = self.store.get_task(task_id)
        executor_kind = task.executor_kind
        review_status = (
            "READY_FOR_REVIEW_FIXTURE"
            if executor_kind == "deterministic_fixture"
            else "READY_FOR_REVIEW"
        )
        try:
            executor_kwargs = self._build_executor_kwargs(task)
        except ExecutorRuntimeError as exc:
            code = str(exc)
            if code == OWNER_WINDOW_POOL_MISROUTE:
                # The binding was refused before workspace preparation or a provider call.
                # Persist the known outcome and release the lease like other pre-dispatch failures.
                self._fail_dispatch(task_id, lease, exc)
            elif code.startswith(("quota_exhausted", "native_owner_execution_binding_changed_or_missing")):
                self.store._fenced_classify_failure(
                    lease.run_id, task_id, classification=code[:120], detail=code,
                    owner=lease.owner, epoch=lease.epoch,
                )
            else:
                raise
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id, execution_id=final.execution_id, success=False,
                validation_command_id="", validation_exit_code=-1,
                failure_classification=final.failure_classification, failure_detail=final.failure_detail,
            )

        # --- External dispatch via the same router path as TaskExecutionService ---
        # For deterministic_fixture, the executor creates its own worktree internally.
        # For opencode, prepare_worktree_once is used to establish identity first.
        use_prepare = executor_kind in {"opencode", "codex", "claude_code"}

        if use_prepare:
            pre_wt_path: Path | None = None
            pre_wt_head: str = ""
            if preprepared_worktree is not None:
                pre_wt_path = Path(preprepared_worktree).resolve()
                expected_wt = (Path(workspace_root).resolve() / task_id).resolve()
                pre_wt_head = (
                    self._git_rev_parse_head(str(pre_wt_path))
                    if pre_wt_path == expected_wt and pre_wt_path.is_dir()
                    else ""
                )
                if not pre_wt_head:
                    self.store._fenced_classify_failure(
                        lease.run_id, task_id,
                        classification="blocked",
                        detail=f"preprepared_worktree_invalid:{pre_wt_path}",
                        owner=lease.owner, epoch=lease.epoch,
                    )
                    final = self.store.get_task(task_id)
                    return TaskExecutionOutcome(
                        task_id=task_id,
                        execution_id=final.execution_id,
                        success=False, validation_command_id="",
                        validation_exit_code=-1,
                        failure_classification=final.failure_classification,
                        failure_detail=final.failure_detail,
                    )
                if executor_kind in {"codex", "claude_code"}:
                    executor_kwargs["base_ref"] = pre_wt_head
            try:
                executor = self.router.create_executor(
                    executor_kind=executor_kind, **executor_kwargs
                )
            except Exception as exc:
                self.store._fenced_classify_failure(
                    lease.run_id, task_id,
                    classification="blocked", detail=str(exc),
                    owner=lease.owner, epoch=lease.epoch,
                )
                final = self.store.get_task(task_id)
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=final.execution_id,
                    success=False, validation_command_id="",
                    validation_exit_code=-1,
                    failure_classification=final.failure_classification,
                    failure_detail=final.failure_detail,
                )

            try:
                prepared_cb = _DurableFencedCallback(
                    self.store, lease.run_id, task_id,
                    lease.owner, lease.epoch,
                )
                if pre_wt_path is not None:
                    reconstruct = getattr(executor, "reconstruct_prepared_context", None)
                    if not callable(reconstruct):
                        raise TaskExecutionError(f"executor_missing_reconstruct:{executor_kind}")
                    prepared = reconstruct(
                        worktree_path=pre_wt_path,
                        base_sha=pre_wt_head,
                        execution_id=f"exec-{task_id}",
                    )
                else:
                    prepared = executor.prepare_worktree_once(
                        task_id, Path(workspace_root),
                        prepared_cb
                    )
                    from .contract_recovery import restore_failed_tree
                    restore_failed_tree(self.store, task_id, worktree=prepared.worktree, lease=lease)
                    from .local_drafts import restore_desktop_draft
                    restore_desktop_draft(self.store, task_id, worktree=prepared.worktree, lease=lease)
            except Exception as exc:
                self.store._fenced_classify_failure(
                    lease.run_id, task_id,
                    classification="blocked",
                    detail=f"worktree_preparation_failed:{exc}",
                    owner=lease.owner, epoch=lease.epoch,
                )
                final = self.store.get_task(task_id)
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=final.execution_id,
                    success=False, validation_command_id="",
                    validation_exit_code=-1,
                    failure_classification=final.failure_classification,
                    failure_detail=final.failure_detail,
                )

            wt_path = str(prepared.worktree)
            if not Path(wt_path).exists():
                self.store._fenced_classify_failure(
                    lease.run_id, task_id,
                    classification="blocked",
                    detail=f"prepared_worktree_missing:{wt_path}",
                    owner=lease.owner, epoch=lease.epoch,
                )
                final = self.store.get_task(task_id)
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=final.execution_id,
                    success=False, validation_command_id="",
                    validation_exit_code=-1,
                    failure_classification=final.failure_classification,
                    failure_detail=final.failure_detail,
                )

            wt_head_sha = self._git_rev_parse_head(wt_path)
            if not wt_head_sha:
                self.store._fenced_classify_failure(
                    lease.run_id, task_id,
                    classification="blocked",
                    detail=f"prepared_worktree_empty_HEAD:{wt_path}",
                    owner=lease.owner, epoch=lease.epoch,
                )
                final = self.store.get_task(task_id)
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=final.execution_id,
                    success=False, validation_command_id="",
                    validation_exit_code=-1,
                    failure_classification=final.failure_classification,
                    failure_detail=final.failure_detail,
                )

            try:
                repo_base_sha = prepared_original_base(self.store.get_task(task_id), wt_head_sha)
                _require_frozen_base(self.store.get_task(task_id), repo_base_sha)
            except TaskStoreError as exc:
                return self._artifact_failure(task_id, lease, exc)

            self.store._set_worktree_identity(
                lease.run_id, wt_path, wt_head_sha,
                lease.owner, lease.epoch,
            )
            self.store._set_authority_identity(
                lease.run_id,
                self._trusted_authority_sha(),
                self._trusted_planning_sha(),
                lease.owner, lease.epoch,
            )
            self.store._set_repository_base_sha(
                lease.run_id, repo_base_sha,
                lease.owner, lease.epoch,
            )

            task_db_path = self.store.db_path
            task_db_dir = os.path.dirname(os.path.abspath(task_db_path)) or "."
            checkpoint_dir = os.path.join(task_db_dir, "durable_checkpoints")
            os.makedirs(checkpoint_dir, exist_ok=True)
            checkpoint_db_path = os.path.join(
                checkpoint_dir, f"{lease.run_id}.sqlite3"
            )
            self.store._set_checkpoint_db_path(
                lease.run_id, checkpoint_db_path,
                lease.owner, lease.epoch,
            )
        else:
            wt_path = ""
            repo_base_sha = ""

        # PRE_PLANNER: durable run established before any external dispatch.
        self.store._accept_checkpoint(
            lease.run_id, "PRE_PLANNER", "", 1, lease.owner, lease.epoch
        )
        _check_crash_seam("PRE_PLANNER")

        baseline_product = (
            _collect_product_diff(Path(wt_path))
            if wt_path and Path(wt_path).exists() else ()
        )
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, baseline_product,
            lease.owner, lease.epoch,
        )

        self.store._fenced_transition_to(
            lease.run_id, task_id, "RUNNING",
            lease.owner, lease.epoch,
        )

        # --- Dispatch executor ---
        if validation_only_input(self.store.get_task(task_id)):
            return self._validate_input_without_roles(task_id, lease)

        idempotency_key = f"single-exec-{task_id}-{run.execution_id}"
        request_digest = _digest(_json_payload({
            "task_id": task_id,
            "execution_id": run.execution_id,
            "workspace_root": workspace_root,
            "repo_base": repo_base_sha,
        }))
        if use_prepare:
            return self._dispatch_opencode_durable_single(
                task_id=task_id,
                run=run,
                lease=lease,
                executor=executor,
                prepared=prepared,
                workspace_root=workspace_root,
                idempotency_key=idempotency_key,
                request_digest=request_digest,
            )
        else:
            return self._dispatch_fixture_durable_single(
                task_id=task_id,
                run=run,
                lease=lease,
                task=task,
                workspace_root=workspace_root,
                executor_kwargs=executor_kwargs,
                idempotency_key=idempotency_key,
                request_digest=request_digest,
            )

    def _dispatch_opencode_durable_single(
        self,
        *,
        task_id: str,
        run: Any,
        lease: LeaseHandle,
        executor: Any,
        prepared: Any,
        workspace_root: str,
        idempotency_key: str,
        request_digest: str,
    ) -> Any:
        from .task_execution import TaskExecutionOutcome
        from .task_runtime import LocalValidationRunner
        from .opencode_executor import (
            RoleContext,
            _collect_final_product_files,
        )

        ext_op = self.store._record_external_operation(
            operation_key=f"single-exec-{task_id}",
            idempotency_key=idempotency_key,
            request_digest=request_digest,
            run_id=lease.run_id,
            task_id=task_id,
            owner=lease.owner,
            epoch=lease.epoch,
        )

        # For durable single opencode, the worktree was already prepared ONCE.
        # We must NOT call generic dispatch_execute (which would create a new
        # executor and call prepare_worktree_once AGAIN, failing on linked
        # worktree destination conflict). Instead, dispatch the "executor" role
        # directly inside the already-prepared context.
        try:
            store_facade = _DurableFencedExecutorStore(
                self.store, lease.run_id, task_id,
                lease.owner, lease.epoch,
            )
            fenced_cb = _DurableFencedCallback(
                self.store, lease.run_id, task_id,
                lease.owner, lease.epoch,
            )
            exec_role_ctx = RoleContext(
                role="executor",
                task_id=task_id,
                workspace=prepared.worktree,
            )
            exec_result = executor.execute_role_prepared(
                prepared,
                store_facade,
                role_context=exec_role_ctx,
                event_callback=fenced_cb,
            )
        except Exception as exc:
            # An exception that says an owned process may still run is cleanup uncertainty,
            # not a dispatch failure: it is held, never replaced by a sibling (#1912 review).
            dispatch_class = ("cleanup_unconfirmed" if _cleanup_unconfirmed_exception(exc)
                              else "executor_dispatch_failed")
            self.store._fenced_classify_failure(
                lease.run_id, task_id,
                classification=dispatch_class,
                detail=f"executor_dispatch_exception:{exc}",
                owner=lease.owner, epoch=lease.epoch,
            )
            self.store._fenced_terminalize(
                lease.run_id, task_id,
                terminal_status="FAILED",
                validation_command_id="",
                validation_exit_code=-1,
                validation_output_digest="",
                failure_classification=dispatch_class,
                failure_detail=f"executor_dispatch_exception:{exc}",
                owner=lease.owner, epoch=lease.epoch,
            )
            self.store._reconcile_external_operation(
                operation_id=ext_op.operation_id,
                external_operation_id=ext_op.operation_id,
                result_state="failure",
                run_id=lease.run_id,
                owner=lease.owner,
                epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False, validation_command_id="",
                validation_exit_code=-1,
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        self.store._reconcile_external_operation(
            operation_id=ext_op.operation_id,
            external_operation_id=ext_op.operation_id,
            result_state="success" if exec_result.success else "failure",
            run_id=lease.run_id,
            owner=lease.owner,
            epoch=lease.epoch,
        )

        if getattr(exec_result, "quota_pause", None) is not None:
            pause = exec_result.quota_pause
            self.store.interrupt_for_quota(lease.run_id, task_id, lease.owner, lease.epoch, pause)
            return TaskExecutionOutcome(task_id=task_id, execution_id=run.execution_id,
                success=False, validation_command_id="", validation_exit_code=-1,
                failure_classification="quota_paused" if pause["state"] == "PAUSED" else "quota_checkpoint_failed",
                failure_detail=_json_payload(pause), quota_pause=pause)

        if (not exec_result.success and exec_result.validation_command_id == "git_diff_check"
                and exec_result.validation_exit_code != 0
                and exec_result.failure_classification in {"patch_hygiene_failed", "deterministic_validation_failure"}
                and self._has_functional_contract(task_id)):
            command, code, detail, identity = self._validate_prepared_artifact(
                task_id, prepared.worktree, run, lease)
            exec_result.validation_command_id = command
            exec_result.validation_exit_code = code
            exec_result.validation_output_digest = identity
            exec_result.error = detail
        if not exec_result.success:
            # Provider detail follows this trusted executor prefix; its
            # arbitrary text must not override the typed failure class.
            classification = (
                "blocked"
                if "unapproved" in exec_result.error
                and not exec_result.error.startswith("opencode_nonzero:exit=")
                else exec_result.failure_classification or "failed"
            ) or "failed"
            # A failed attempt still shows what it changed (the run page's
            # file count); executors return [] when the tree was unsafe to read.
            if exec_result.changed_files:
                self.store._fenced_set_changed_files(
                    lease.run_id, task_id, tuple(exec_result.changed_files),
                    lease.owner, lease.epoch,
                )
            self.store._accept_checkpoint(
                lease.run_id, "POST_PLANNER",
                _digest(str(exec_result.error)),
                1, lease.owner, lease.epoch,
            )
            self.store._accept_checkpoint(
                lease.run_id, "POST_CODER", "",
                1, lease.owner, lease.epoch,
            )
            self.store._accept_checkpoint(
                lease.run_id, "POST_REVIEWER", "",
                1, lease.owner, lease.epoch,
            )
            self.store._accept_checkpoint(
                lease.run_id, "POST_VALIDATION", "",
                1, lease.owner, lease.epoch,
            )
            self.store._fenced_terminalize(
                lease.run_id, task_id,
                terminal_status="FAILED",
                validation_command_id=exec_result.validation_command_id,
                validation_exit_code=exec_result.validation_exit_code,
                validation_output_digest=exec_result.validation_output_digest,
                failure_classification=classification,
                failure_detail=exec_result.error,
                failure_reset_at=getattr(exec_result, "failure_reset_at", ""),
                owner=lease.owner, epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False,
                validation_command_id=exec_result.validation_command_id,
                validation_exit_code=exec_result.validation_exit_code,
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        self.store._accept_checkpoint(
            lease.run_id, "POST_PLANNER",
            _digest(_json_payload({
                "success": exec_result.success,
                "execution_id": exec_result.execution_id,
                "validation_exit_code": exec_result.validation_exit_code,
                "error": exec_result.error,
                "failure_classification": exec_result.failure_classification,
                "failure_reset_at": getattr(exec_result, "failure_reset_at", ""),
            })),
            1, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_PLANNER")

        self.store._fenced_set_changed_files(
            lease.run_id, task_id, tuple(exec_result.changed_files or []),
            lease.owner, lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_CODER", "",
            1, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_CODER")

        self.store._set_validation_result(
            lease.run_id,
            command_id=exec_result.validation_command_id,
            exit_code=exec_result.validation_exit_code,
            output_digest=exec_result.validation_output_digest,
            owner=lease.owner, epoch=lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_REVIEWER", "",
            1, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_REVIEWER")

        wt_path = str(prepared.worktree)
        val_command_id, val_exit, val_output, val_digest = self._validate_prepared_artifact(
            task_id, wt_path, run, lease)

        self.store._set_validation_result(
            lease.run_id,
            command_id=val_command_id,
            exit_code=val_exit,
            output_digest=val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_VALIDATION", "",
            1, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_VALIDATION")

        self.store._fenced_set_task_validation(
            lease.run_id, task_id,
            command_id=val_command_id,
            exit_code=val_exit,
            output_digest=val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )

        final_changed = _collect_final_product_files(Path(wt_path))
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, tuple(final_changed),
            lease.owner, lease.epoch,
        )

        self.store._fenced_transition_to(
            lease.run_id, task_id, "VALIDATING",
            lease.owner, lease.epoch,
        )
        review_status = "READY_FOR_REVIEW"
        if val_exit == 0:
            self.store._fenced_transition_to(
                lease.run_id, task_id, review_status,
                lease.owner, lease.epoch,
            )
            self.store._fenced_add_event(
                lease.run_id, task_id,
                event_type="VALIDATED",
                title="Durable single executor validated",
                description="Executor dispatch and local validation completed",
                metadata={
                    "validation_exit_code": val_exit,
                    "validation_command_id": val_command_id,
                    "run_id": lease.run_id,
                    "executor_kind": self.store.get_task(task_id).executor_kind,
                },
                owner=lease.owner, epoch=lease.epoch,
            )
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run.execution_id,
                success=True,
                validation_command_id=val_command_id,
                validation_exit_code=val_exit,
            )

        self.store._fenced_terminalize(
            lease.run_id, task_id,
            terminal_status="FAILED",
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            validation_output_digest=val_digest,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
            owner=lease.owner, epoch=lease.epoch,
        )
        return TaskExecutionOutcome(
            task_id=task_id,
            execution_id=run.execution_id,
            success=False,
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
        )

    def _record_fixture_single_start(self, task_id: str, run: Any, lease: LeaseHandle) -> None:
        # Persist activity at the dispatch boundary with the same owner/epoch
        # fence as other durable writes. A stale writer must not call execute.
        self.store._fenced_add_event(
            lease.run_id, task_id,
            event_type="EXECUTOR_RUNNING",
            title="Durable fixture execution",
            description="Provider-free single executor dispatch",
            metadata={"execution_id": run.execution_id, "run_id": lease.run_id,
                      "executor_kind": "deterministic_fixture"},
            owner=lease.owner, epoch=lease.epoch,
        )

    def _dispatch_fixture_durable_single(
        self,
        *,
        task_id: str,
        run: Any,
        lease: LeaseHandle,
        task: Any,
        workspace_root: str,
        executor_kwargs: dict[str, Any],
        idempotency_key: str,
        request_digest: str,
        role_attempt: int = 1,
        revalidate_checkout: bool = False,
    ) -> Any:
        from .task_execution import TaskExecutionOutcome
        from .opencode_executor import _collect_final_product_files

        ext_op = self.store._record_external_operation(
            operation_key=f"single-exec-{task_id}",
            idempotency_key=idempotency_key,
            request_digest=request_digest,
            run_id=lease.run_id,
            task_id=task_id,
            owner=lease.owner,
            epoch=lease.epoch,
        )

        val_command_id = "git_diff_check"
        try:
            executor = self.router.create_executor(
                executor_kind="deterministic_fixture",
                **executor_kwargs,
            )
        except Exception as exc:
            self.store._fenced_classify_failure(
                lease.run_id, task_id,
                classification="blocked", detail=str(exc),
                owner=lease.owner, epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False, validation_command_id="",
                validation_exit_code=-1,
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        store_facade = _DurableFencedExecutorStore(
            self.store, lease.run_id, task_id,
            lease.owner, lease.epoch,
        )
        workspace_events: list[Any] = []

        def observe_workspace(event: TaskEvent) -> None:
            if event.type == "WORKSPACE_READY":
                workspace_events.append(event.metadata.get("workspace"))

        fenced_cb = _DurableFencedCallback(
            self.store, lease.run_id, task_id,
            lease.owner, lease.epoch, on_persisted=observe_workspace,
        )

        self._record_fixture_single_start(task_id, run, lease)
        try:
            exec_raw = executor.execute(
                task_id,
                store_facade,
                workspace_root=workspace_root,
                event_callback=fenced_cb,
            )
        except Exception as exc:
            # An exception that says an owned process may still run is cleanup uncertainty,
            # not a dispatch failure: it is held, never replaced by a sibling (#1912 review).
            dispatch_class = ("cleanup_unconfirmed" if _cleanup_unconfirmed_exception(exc)
                              else "executor_dispatch_failed")
            self.store._fenced_classify_failure(
                lease.run_id, task_id,
                classification=dispatch_class,
                detail=f"executor_dispatch_exception:{exc}",
                owner=lease.owner, epoch=lease.epoch,
            )
            self.store._fenced_terminalize(
                lease.run_id, task_id,
                terminal_status="FAILED",
                validation_command_id="",
                validation_exit_code=-1,
                validation_output_digest="",
                failure_classification=dispatch_class,
                failure_detail=f"executor_dispatch_exception:{exc}",
                owner=lease.owner, epoch=lease.epoch,
            )
            self.store._reconcile_external_operation(
                operation_id=ext_op.operation_id,
                external_operation_id=ext_op.operation_id,
                result_state="failure",
                run_id=lease.run_id,
                owner=lease.owner,
                epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False, validation_command_id="",
                validation_exit_code=-1,
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        exec_result = {
            "success": exec_raw.success,
            "validation_command_id": exec_raw.validation_command_id,
            "validation_exit_code": exec_raw.validation_exit_code,
            "validation_output_digest": exec_raw.validation_output_digest,
            "changed_files": exec_raw.changed_files,
            "error": exec_raw.error,
            "failure_classification": getattr(
                exec_raw, "failure_classification", ""
            ),
            "failure_reset_at": getattr(exec_raw, "failure_reset_at", ""),
        }

        self.store._reconcile_external_operation(
            operation_id=ext_op.operation_id,
            external_operation_id=ext_op.operation_id,
            result_state="success" if exec_result["success"] else "failure",
            run_id=lease.run_id,
            owner=lease.owner,
            epoch=lease.epoch,
        )

        if not exec_result["success"]:
            classification = (
                "blocked"
                if "unapproved" in exec_result.get("error", "")
                else exec_result.get("failure_classification", "failed")
            ) or "failed"
            self.store._accept_checkpoint(
                lease.run_id, "POST_PLANNER",
                _digest(str(exec_result.get("error", ""))),
                role_attempt, lease.owner, lease.epoch,
            )
            self.store._accept_checkpoint(
                lease.run_id, "POST_CODER", "",
                role_attempt, lease.owner, lease.epoch,
            )
            self.store._accept_checkpoint(
                lease.run_id, "POST_REVIEWER", "",
                role_attempt, lease.owner, lease.epoch,
            )
            self.store._accept_checkpoint(
                lease.run_id, "POST_VALIDATION", "",
                role_attempt, lease.owner, lease.epoch,
            )
            self.store._fenced_terminalize(
                lease.run_id, task_id,
                terminal_status="FAILED",
                validation_command_id=exec_result.get("validation_command_id", ""),
                validation_exit_code=exec_result.get("validation_exit_code", -1),
                validation_output_digest=exec_result.get("validation_output_digest", ""),
                failure_classification=classification,
                failure_detail=exec_result.get("error", "executor failed"),
                failure_reset_at=exec_result.get("failure_reset_at", ""),
                owner=lease.owner, epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False,
                validation_command_id=exec_result.get("validation_command_id", ""),
                validation_exit_code=exec_result.get("validation_exit_code", -1),
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        # A claimed checkout must be tied to this dispatch by the result or a
        # successfully fenced WORKSPACE_READY event. Do not infer it from a
        # stale directory, a previous attempt's event, or a test class name.
        reported_workspace = getattr(exec_raw, "workspace", "")
        claims = [*workspace_events, *([reported_workspace] if reported_workspace != "" else [])]
        has_contract = any(row.get("category") == CONTRACT_CATEGORY for row in task.evidence_refs)
        worktree: Path | None = None
        if claims or has_contract or exec_result["changed_files"]:
            reason = f"fixture_worktree_identity_missing:{task_id}"
            try:
                worktree = Path(workspace_root).resolve() / task_id
                matches = bool(claims) and all(
                    isinstance(claim, str) and claim.strip() and Path(claim).resolve() == worktree
                    for claim in claims
                )
            except (OSError, ValueError, RuntimeError) as exc:
                raise _FixtureCheckoutIdentityError(reason) from exc
            if not matches:
                raise _FixtureCheckoutIdentityError(reason)
            head = self._git_rev_parse_head(str(worktree))
            if not head:
                raise _FixtureCheckoutIdentityError(reason)
            self.store._set_worktree_identity(
                lease.run_id, str(worktree), head, lease.owner, lease.epoch,
            )

        self.store._accept_checkpoint(
            lease.run_id, "POST_PLANNER",
            _digest(_json_payload(exec_result)),
            role_attempt, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_PLANNER")

        self.store._fenced_set_changed_files(
            lease.run_id, task_id, tuple(exec_result.get("changed_files", [])),
            lease.owner, lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_CODER", "",
            role_attempt, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_CODER")

        self.store._set_validation_result(
            lease.run_id,
            command_id=exec_result.get("validation_command_id", val_command_id),
            exit_code=exec_result.get("validation_exit_code", 0),
            output_digest=exec_result.get("validation_output_digest", ""),
            owner=lease.owner, epoch=lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_REVIEWER", "",
            role_attempt, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_REVIEWER")

        if revalidate_checkout and worktree is not None:
            return self._resume_single_validate_and_terminal(
                task_id, worktree, run, lease, role_attempt, "READY_FOR_REVIEW_FIXTURE",
            )

        val_exit = exec_result.get("validation_exit_code", 0)
        val_output = ""
        val_digest = exec_result.get("validation_output_digest", "")
        if has_contract:
            val_command_id, val_exit, val_output, val_digest = self._validate_prepared_artifact(
                task_id, worktree, run, lease)

        self.store._set_validation_result(
            lease.run_id,
            command_id=val_command_id,
            exit_code=val_exit,
            output_digest=val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_VALIDATION", "",
            role_attempt, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_VALIDATION")

        self.store._fenced_set_task_validation(
            lease.run_id, task_id,
            command_id=val_command_id,
            exit_code=val_exit,
            output_digest=val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )

        try:
            self.store._fenced_add_evidence(
                lease.run_id, task_id,
                category="Validation",
                label=val_command_id,
                value=str(val_exit),
                status="pass" if val_exit == 0 else "fail",
                detail=val_output or f"{val_command_id} exit={val_exit}",
                raw_json_digest=val_digest,
                owner=lease.owner, epoch=lease.epoch,
            )
        except TaskStoreError:
            pass
        try:
            self.store._fenced_add_evidence(
                lease.run_id, task_id,
                category="Executor",
                label="executor_kind",
                value="deterministic_fixture",
                status="pass",
                detail="fixture/provider-free executor",
                owner=lease.owner, epoch=lease.epoch,
            )
        except TaskStoreError:
            pass

        final_changed = exec_result.get("changed_files", [])
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, tuple(final_changed),
            lease.owner, lease.epoch,
        )

        self.store._fenced_transition_to(
            lease.run_id, task_id, "VALIDATING",
            lease.owner, lease.epoch,
        )
        review_status = "READY_FOR_REVIEW_FIXTURE"
        if val_exit == 0:
            self.store._fenced_transition_to(
                lease.run_id, task_id, review_status,
                lease.owner, lease.epoch,
            )
            self.store._fenced_add_event(
                lease.run_id, task_id,
                event_type="VALIDATED",
                title="Durable single fixture validated",
                description="deterministic fixture dispatch + validation completed",
                metadata={
                    "validation_exit_code": val_exit,
                    "validation_command_id": val_command_id,
                    "run_id": lease.run_id,
                    "executor_kind": "deterministic_fixture",
                },
                owner=lease.owner, epoch=lease.epoch,
            )
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run.execution_id,
                success=True,
                validation_command_id=val_command_id,
                validation_exit_code=val_exit,
            )

        self.store._fenced_terminalize(
            lease.run_id, task_id,
            terminal_status="FAILED",
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            validation_output_digest=val_digest,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
            owner=lease.owner, epoch=lease.epoch,
        )
        return TaskExecutionOutcome(
            task_id=task_id,
            execution_id=run.execution_id,
            success=False,
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
        )

    def _acquire_or_find_lease(
        self,
        task_id: str,
        lease_owner: str,
        repository_base_sha: str,
        workspace_root: str,
    ) -> LeaseHandle:
        task = self.store.get_task(task_id)
        task_status = None
        if task.status == "QUEUED":
            task_status = "QUEUED"
        return self.store._acquire_durable_lease(
            task_id=task_id,
            execution_id=task.execution_id,
            lease_owner=lease_owner,
            expiry_ms=self.expiry_ms,
            execution_authority_sha=self._trusted_authority_sha(),
            planning_sha=self._trusted_planning_sha(),
            task_status=task_status,
        )

    def _execute_with_lease(
        self,
        task_id: str,
        workspace_root: str,
        lease: LeaseHandle,
        *,
        checkpointer: Any | None = None,
    ) -> Any:
        """Execute durable sequential team with per-role immediate checkpoint acceptance.

        The durable first-run path owns the role loop directly. After each
        successful role:
        1. existing role-specific invariants are validated;
        2. artifact/diff digest is persisted;
        3. the POST_<ROLE> checkpoint is accepted IMMEDIATELY in TaskStore;
        4. only then may the next role start.

        This ensures that a crash after any role's acceptance leaves the
        durable state consistent and resumable from the next role.
        """
        from .task_execution import TaskExecutionOutcome
        from .task_runtime import LocalValidationRunner
        from .opencode_executor import (
            RoleContext,
            _collect_product_diff,
            _collect_final_product_files,
            _handoff_digest,
            _remove_handoff,
            _validate_plan_handoff,
            _validate_review_handoff,
            handoff_dir,
        )
        from reverse_agent.workflows.team_graph import TeamGraphError

        if validation_only_input(self.store.get_task(task_id)):
            return self._execute_single_with_lease(task_id, workspace_root, lease)

        self.store._validate_durable_lease(lease.run_id, lease.owner, lease.epoch)

        if model_review_input(self.store.get_task(task_id)):
            return self._execute_model_review(task_id, workspace_root, lease)

        artifact_failure = self._admit_artifact_input(task_id, lease, resume=False)
        if artifact_failure is not None:
            return artifact_failure
        run = self.store._get_durable_run(lease.run_id)

        if run.accepted_checkpoint == "POST_VALIDATION":
            if self._has_functional_contract(task_id):
                return self._functional_checkpoint_outcome(task_id, run, lease)
            stored = self.store.get_task(task_id)
            if stored.status == "READY_FOR_REVIEW":
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=run.execution_id,
                    success=True,
                    validation_command_id=run.validation_command_id or "git_diff_check",
                    validation_exit_code=run.validation_exit_code or 0,
                )
            raise TaskExecutionError(
                f"durable_post_validation_without_ready:{task_id}"
            )

        task = self.store.get_task(task_id)

        executor_kwargs = self._build_executor_kwargs(task)
        try:
            executor = self.router.create_executor(
                executor_kind="opencode", **executor_kwargs
            )
        except Exception as exc:
            self.store._fenced_classify_failure(
                lease.run_id, task_id,
                classification="blocked", detail=str(exc),
                owner=lease.owner, epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False, validation_command_id="",
                validation_exit_code=-1,
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        try:
            prepared_cb = _DurableFencedCallback(
                self.store, lease.run_id, task_id,
                lease.owner, lease.epoch,
            )
            prepared = executor.prepare_worktree_once(
                task_id, Path(workspace_root),
                prepared_cb
            )
            from .contract_recovery import restore_failed_tree
            restore_failed_tree(self.store, task_id, worktree=prepared.worktree, lease=lease)
        except Exception as exc:
            self.store._fenced_classify_failure(
                lease.run_id, task_id,
                classification="blocked",
                detail=f"worktree_preparation_failed:{exc}",
                owner=lease.owner, epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False, validation_command_id="",
                validation_exit_code=-1,
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        wt_path = str(prepared.worktree)

        # Require prepared path to exist and git rev-parse HEAD to be non-empty.
        if not Path(wt_path).exists():
            self.store._fenced_classify_failure(
                lease.run_id, task_id,
                classification="blocked",
                detail=f"prepared_worktree_missing:{wt_path}",
                owner=lease.owner, epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False, validation_command_id="",
                validation_exit_code=-1,
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        wt_head_sha = self._git_rev_parse_head(wt_path)
        if not wt_head_sha:
            self.store._fenced_classify_failure(
                lease.run_id, task_id,
                classification="blocked",
                detail=f"prepared_worktree_empty_HEAD:{wt_path}",
                owner=lease.owner, epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False, validation_command_id="",
                validation_exit_code=-1,
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        try:
            repo_base_sha = prepared_original_base(self.store.get_task(task_id), wt_head_sha)
            _require_frozen_base(self.store.get_task(task_id), repo_base_sha)
        except TaskStoreError as exc:
            return self._artifact_failure(task_id, lease, exc)

        self.store._set_worktree_identity(
            lease.run_id, wt_path, wt_head_sha,
            lease.owner, lease.epoch,
        )
        self.store._set_authority_identity(
            lease.run_id,
            self._trusted_authority_sha(),
            self._trusted_planning_sha(),
            lease.owner, lease.epoch,
        )

        self.store._set_repository_base_sha(
            lease.run_id, repo_base_sha,
            lease.owner, lease.epoch,
        )

        # Compute deterministic checkpoint DB path from task DB directory.
        task_db_path = self.store.db_path
        task_db_dir = os.path.dirname(os.path.abspath(task_db_path)) or "."
        checkpoint_dir = os.path.join(task_db_dir, "durable_checkpoints")
        os.makedirs(checkpoint_dir, exist_ok=True)
        checkpoint_db_path = os.path.join(
            checkpoint_dir, f"{lease.run_id}.sqlite3"
        )
        self.store._set_checkpoint_db_path(
            lease.run_id, checkpoint_db_path,
            lease.owner, lease.epoch,
        )

        # Production filesystem SQLite checkpointer with strict serde.
        import sqlite3 as _sqlite3
        _cp_conn = _sqlite3.connect(
            checkpoint_db_path,
            isolation_level=None,
            check_same_thread=False,
        )
        _cp_conn.execute("PRAGMA journal_mode=WAL")
        _production_saver = _make_strict_saver(_cp_conn)
        _production_saver.setup()

        # PRE_PLANNER is accepted ONLY after worktree identity + authority
        # identity + repository base + checkpoint DB are durably persisted.
        self.store._accept_checkpoint(
            lease.run_id, "PRE_PLANNER", "", 1, lease.owner, lease.epoch
        )
        _check_crash_seam("PRE_PLANNER")

        handoff = handoff_dir(prepared.worktree)
        self.store._fenced_add_event(
            lease.run_id, task_id,
            event_type="EXECUTOR_RUNNING",
            title="Durable sequential team execution",
            description="planner->coder->reviewer with per-role checkpoint acceptance",
            metadata={
                "execution_id": run.execution_id,
                "run_id": lease.run_id,
                "worktree_path": wt_path,
                "worktree_head_sha": wt_head_sha,
                "repository_base_sha": repo_base_sha,
                "checkpoint_db_path": checkpoint_db_path,
            },
            owner=lease.owner, epoch=lease.epoch,
        )
        baseline_product = _collect_product_diff(prepared.worktree)
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, baseline_product,
            lease.owner, lease.epoch,
        )

        # Task remains PREPARING_WORKSPACE through executor creation,
        # worktree preparation, and identity persistence. Only after
        # PRE_PLANNER is accepted does the task become RUNNING.
        self.store._fenced_transition_to(
            lease.run_id, task_id, "RUNNING",
            lease.owner, lease.epoch,
        )

        plan_digest = ""
        review_digest = ""
        coder_product_snapshot: tuple[dict[str, Any], ...] = ()
        run_role_attempt = run.role_attempt
        _graph_config = {
            "configurable": {"thread_id": lease.run_id}
        }

        for role in ("planner", "coder", "reviewer"):
            checkpoint_name = _checkpoint_name_for_role(role)
            if not checkpoint_name:
                continue

            result = self._execute_single_role(
                role=role,
                task_id=task_id,
                prepared=prepared,
                handoff=handoff,
                executor=executor,
                baseline=baseline_product,
                plan_digest=plan_digest,
                role_attempt=run_role_attempt,
                lease=lease,
                coder_product_snapshot=coder_product_snapshot,
                checkpointer=_production_saver,
                graph_config=_graph_config,
            )

            if not result["success"]:
                self._complete_durable_failure(
                    task_id, run, lease,
                    baseline_product, plan_digest,
                    roles_executed=result.get("roles_executed", []),
                    role_results=result.get("role_results", []),
                    classification=result.get("classification", "failed"),
                    failure_detail=result.get("detail", "role failed"),
                )
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=run.execution_id,
                    success=False,
                    validation_command_id="",
                    validation_exit_code=result.get("val_exit", -1),
                    failure_classification=result.get("classification", "failed"),
                    failure_detail=result.get("detail", "role failed"),
                )

            # --- Persist digest and accept checkpoint IMMEDIATELY ---
            if role == "planner":
                plan_digest = result["digest"]
                self.store._set_planner_handoff_digest(
                    lease.run_id, plan_digest, lease.owner, lease.epoch
                )
            elif role == "coder":
                coder_product_snapshot = result["snapshot"]
                coder_digest = _digest(_json_payload(list(coder_product_snapshot)))
                self.store._set_coder_product_diff_digest(
                    lease.run_id, coder_digest, lease.owner, lease.epoch
                )
                plan_digest = result.get("plan_digest", plan_digest)

            elif role == "reviewer":
                review_digest = result["digest"]
                self.store._set_reviewer_handoff_digest(
                    lease.run_id, review_digest, lease.owner, lease.epoch
                )

            head_sha = self._git_rev_parse_head(wt_path)
            repo_base = self.store._get_durable_run(lease.run_id).worktree_head_sha
            if repo_base and head_sha != repo_base:
                self._complete_durable_failure(
                    task_id, run, lease, baseline_product, plan_digest,
                    roles_executed=result.get("roles_executed", []),
                    role_results=result.get("role_results", []),
                    classification="head_moved",
                    failure_detail=(
                        f"HEAD moved during {role}: "
                        f"expected={repo_base} actual={head_sha}"
                    ),
                )
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=run.execution_id,
                    success=False,
                    validation_command_id="",
                    validation_exit_code=-1,
                    failure_classification="head_moved",
                    failure_detail=(
                        f"HEAD moved during {role}: "
                        f"expected={repo_base} actual={head_sha}"
                    ),
                )

            self.store._accept_checkpoint(
                lease.run_id, checkpoint_name,
                result.get("digest", ""),
                run_role_attempt, lease.owner, lease.epoch,
            )

            # --- Crash injection seam AFTER checkpoint acceptance ---
            _check_crash_seam(checkpoint_name)

        # --- Validation ---
        _remove_handoff(handoff)
        val_command_id, val_exit, val_output, val_digest = self._validate_prepared_artifact(
            task_id, wt_path, run, lease)

        self.store._set_validation_result(
            lease.run_id,
            command_id=val_command_id,
            exit_code=val_exit,
            output_digest=val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_VALIDATION", "",
            run_role_attempt, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_VALIDATION")

        self.store._fenced_set_task_validation(
            lease.run_id, task_id,
            command_id=val_command_id,
            exit_code=val_exit,
            output_digest=val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )

        final_changed = _collect_final_product_files(prepared.worktree)
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, final_changed,
            lease.owner, lease.epoch,
        )

        self.store._fenced_transition_to(
            lease.run_id, task_id, "VALIDATING",
            lease.owner, lease.epoch,
        )
        if val_exit == 0:
            self.store._fenced_transition_to(
                lease.run_id, task_id, "READY_FOR_REVIEW",
                lease.owner, lease.epoch,
            )
            self.store._fenced_add_event(
                lease.run_id, task_id,
                event_type="VALIDATED",
                title="Durable sequential team validated",
                description="per-role checkpoint acceptance completed",
                metadata={
                    "validation_exit_code": val_exit,
                    "validation_command_id": val_command_id,
                    "plan_digest": plan_digest,
                    "review_digest": review_digest,
                    "run_id": lease.run_id,
                },
                owner=lease.owner, epoch=lease.epoch,
            )
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run.execution_id,
                success=True,
                validation_command_id=val_command_id,
                validation_exit_code=val_exit,
            )

        self.store._fenced_terminalize(
            lease.run_id, task_id,
            terminal_status="FAILED",
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            validation_output_digest=val_digest,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
            owner=lease.owner, epoch=lease.epoch,
        )
        return TaskExecutionOutcome(
            task_id=task_id,
            execution_id=run.execution_id,
            success=False,
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
        )

    def _execute_model_review(self, task_id: str, workspace_root: str, lease: LeaseHandle) -> Any:
        from .model_review import execute_review
        return execute_review(self, task_id, workspace_root, lease)

    def _validate_input_without_roles(self, task_id: str, lease: LeaseHandle) -> Any:
        """Advance existing milestones as explicitly skipped roles, then use host validation.

        Input consumers need neither planning nor edits. Checkpoints retain their
        existing ordered storage contract; the bound input digest and an explicit
        event distinguish skipped milestones from accepted model work. Restart
        uses only the persisted worktree and never dispatches an executor.
        """
        run = self.store._get_durable_run(lease.run_id)
        task = self.store.get_task(task_id)
        binding = bind_consumer_input(self.store, task_id, lease=lease, allow_create=False)
        if not validation_only_input(task) or binding is None:
            raise TaskStoreError("artifact_validation_input_required")
        if run.accepted_checkpoint == "POST_VALIDATION":
            return self._functional_checkpoint_outcome(task_id, run, lease)
        if task.status in {"INTERRUPTED", "PREPARING_WORKSPACE"}:
            self.store._fenced_transition_to(lease.run_id, task_id, "RUNNING", lease.owner, lease.epoch)
        milestones = ("PRE_PLANNER", "POST_PLANNER", "POST_CODER", "POST_REVIEWER")
        if run.accepted_checkpoint not in milestones:
            raise DurableResumeError("artifact_validation_checkpoint_missing")
        self.store._fenced_add_event(lease.run_id, task_id, event_type="EXECUTOR_RUNNING",
            title="Validating accepted input", description="Host validation; planner, coder and reviewer skipped",
            metadata={"roles_executed": [], "model_execution_skipped": True,
                      "artifact_input_digest": _digest(_json_payload(binding))},
            owner=lease.owner, epoch=lease.epoch)
        for checkpoint in milestones[milestones.index(run.accepted_checkpoint) + 1:]:
            self.store._accept_checkpoint(lease.run_id, checkpoint, _digest(_json_payload(binding)),
                                          run.role_attempt, lease.owner, lease.epoch)
            _check_crash_seam(checkpoint)
        return self._resume_single_validate_and_terminal(task_id, Path(run.worktree_path),
            self.store._get_durable_run(lease.run_id), lease, run.role_attempt, "READY_FOR_REVIEW")

    def _validate_prepared_artifact(self, task_id: str, worktree: Any, run: Any,
                                    lease: LeaseHandle) -> tuple[str, int, str, str]:
        run = self.store._get_durable_run(lease.run_id)
        try:
            reviewing = model_review_input(self.store.get_task(task_id))
            if reviewing:
                from .model_review import verified_evidence
                verified_evidence(self.store, self.store.get_task(task_id), run)
            result = run_task_validation(self.store, task_id, worktree=worktree,
                                        base_commit=run.repository_base_sha,
                                        execution_id=run.execution_id, lease=lease)
            if reviewing:
                verified_evidence(self.store, self.store.get_task(task_id), run)
            return result
        except (ExecutorRuntimeError, TaskStoreError) as exc:
            return "git_diff_check", -1, str(exc), ""

    def _has_functional_contract(self, task_id: str) -> bool:
        return any(row.get("category") == CONTRACT_CATEGORY for row in self.store.get_task(task_id).evidence_refs)

    def _artifact_failure(self, task_id: str, lease: LeaseHandle, exc: Exception) -> Any:
        from .task_execution import TaskExecutionOutcome
        reason = str(exc) if isinstance(exc, TaskStoreError) else "artifact_input_observation_failed"
        self.store._fenced_classify_failure(lease.run_id, task_id, classification="blocked", detail=reason,
                                           owner=lease.owner, epoch=lease.epoch)
        task = self.store.get_task(task_id)
        return TaskExecutionOutcome(task_id=task_id, execution_id=task.execution_id, success=False,
            validation_command_id=FUNCTIONAL_COMMAND_ID, validation_exit_code=-1,
            failure_classification=task.failure_classification, failure_detail=task.failure_detail)

    def _admit_artifact_input(self, task_id: str, lease: LeaseHandle, *, resume: bool = False) -> Any:
        try:
            if resume:
                load_input_binding(self.store.get_task(task_id))
            bind_consumer_input(self.store, task_id, lease=lease, allow_create=True)
            return None
        except (TaskStoreError, RepositoryWorkspaceError, OSError, ValueError, subprocess.SubprocessError) as exc:
            return self._artifact_failure(task_id, lease, exc)

    def _resume_base_head(self, task: Any, run: Any) -> str:
        try:
            binding = bind_consumer_input(self.store, task.id, allow_create=False)
            if binding is None:
                return run.repository_base_sha
            if (run.repository_base_sha != binding["base_commit"]
                    or run.worktree_head_sha != binding["producer"]["commit"]):
                raise TaskStoreError("artifact_run_input_mismatch")
            return binding["producer"]["commit"]
        except (TaskStoreError, RepositoryWorkspaceError, OSError, ValueError, subprocess.SubprocessError) as exc:
            reason = str(exc) if isinstance(exc, TaskStoreError) else "artifact_input_observation_failed"
            raise DurableResumeError(reason) from exc

    def _functional_checkpoint_outcome(self, task_id: str, run: Any, lease: LeaseHandle | None = None) -> Any:
        from .task_execution import TaskExecutionOutcome
        task = self.store.get_task(task_id)
        try:
            bind_consumer_input(self.store, task_id, lease=lease, allow_create=False)
            if model_review_input(task):
                from .model_review import verified_evidence
                verified_evidence(self.store, task, run)
            proof = accepted_checkpoint_proof(task, run)
        except (TaskStoreError, RepositoryWorkspaceError, OSError, ValueError, subprocess.SubprocessError) as exc:
            proof = {"passed": False, "verified": False, "status": "UNVERIFIED", "reason":
                     str(exc) if isinstance(exc, TaskStoreError) else "artifact_input_observation_failed"}
        if task.status in {"FAILED", "BLOCKED", "CANCELLED"} and proof["passed"]:
            proof = {**proof, "passed": False, "reason": "functional_terminal_task_requires_new_execution"}
        passed = proof["passed"]
        code = 0 if passed else (run.validation_exit_code or 1)
        reason = "" if passed else proof["reason"]
        if lease is not None and task.status not in {"READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE", "FAILED", "BLOCKED", "CANCELLED"}:
            self.store._fenced_set_task_validation(lease.run_id, task_id, command_id=FUNCTIONAL_COMMAND_ID,
                exit_code=code, output_digest=run.validation_output_digest, owner=lease.owner, epoch=lease.epoch)
            if passed:
                if task.status == "INTERRUPTED":
                    self.store._fenced_transition_to(lease.run_id, task_id, "RUNNING", lease.owner, lease.epoch)
                self.store._fenced_transition_to(lease.run_id, task_id, "VALIDATING", lease.owner, lease.epoch)
                review = "READY_FOR_REVIEW_FIXTURE" if task.executor_kind == "deterministic_fixture" else "READY_FOR_REVIEW"
                self.store._fenced_transition_to(lease.run_id, task_id, review, lease.owner, lease.epoch)
            else:
                self.store._fenced_terminalize(lease.run_id, task_id, terminal_status="FAILED",
                    validation_command_id=FUNCTIONAL_COMMAND_ID, validation_exit_code=code,
                    validation_output_digest=run.validation_output_digest,
                    failure_classification="deterministic_validation_failure", failure_detail=reason,
                    owner=lease.owner, epoch=lease.epoch)
        return TaskExecutionOutcome(task_id=task_id, execution_id=run.execution_id, success=passed,
            validation_command_id=FUNCTIONAL_COMMAND_ID, validation_exit_code=code,
            failure_classification="" if passed else "deterministic_validation_failure", failure_detail=reason)

    def _build_executor_kwargs(self, task: Any) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        artifact_input = load_input_binding(self.store.get_task(task.id))
        timeout = executor_timeout_seconds()
        # A binding whose real turns run longer (a slow but productive model) gets the turn it
        # needs, never more than the host maximum; a fast one keeps the host default.
        # An explicitly configured host timeout is a fixed value, never raised by learning.
        from .model_profiles import recommended_timeout_seconds
        explicit = bool(os.environ.get("REVERSE_AGENT_EXECUTOR_TIMEOUT_SECONDS", "").strip())
        learned = None if explicit else recommended_timeout_seconds(self.store, getattr(task, "binding_ref", "") or "")
        if learned:
            timeout = max(timeout, min(learned, MAX_EXECUTOR_TIMEOUT_SECONDS))
        if getattr(task, "executor_kind", "") in {"codex", "claude_code"}:
            from .codex_executor import codex_executor_kwargs
            from .opencode_executor import executor_stall_seconds
            native = codex_executor_kwargs(task, binding_resolver=self.binding_resolver, artifact_input=artifact_input,
                                           kind=task.executor_kind, use_reservation=True, lease_provider=self.lease_provider)
            _require_native_owner_execution_binding(self.store, task, native["binding_resolution"])
            if _continuous_owner_task(self.store, task.id) and executor_stall_seconds() is not None:
                # Owner decision 2026-11-15 (#1551): productive native CLI runs in a
                # continuous Owner window are bounded by the stall guard and the 24 h
                # runaway guard, not a fixed 1 h ceiling.
                timeout = executor_runaway_seconds()
            return {**native, "timeout": timeout}
        if getattr(task, "executor_kind", "") == "opencode":
            binding_ref = getattr(task, "binding_ref", "") or ""
            policy_ref = getattr(task, "policy_ref", "") or ""
            if binding_ref and self.binding_resolver is not None:
                kwargs["binding_resolution"] = self.binding_resolver.resolve(
                    binding_ref, task_executor="opencode"
                )
                if policy_ref:
                    _require_owner_window_pool(self.store, task, kwargs["binding_resolution"], policy_ref)
            else:
                if policy_ref:
                    # A default model is no binding at all: never inside an Owner window.
                    _require_owner_window_pool(self.store, task, None, policy_ref)
                model_id = (
                    getattr(task, "model_profile_ref", "") or ""
                ) or os.environ.get("REVERSE_AGENT_OPENCODE_MODEL", "")
                from .binding_resolver import BindingResolutionError
                from .subscription_gateway import BLOCKED, unbound_model_cause
                if unbound_model_cause(model_id):
                    raise BindingResolutionError(BLOCKED)
                kwargs["model_id"] = model_id
            kwargs["repo_dir"] = opencode_repository_directory(getattr(task, "repository", ""))
            kwargs["base_ref"] = (artifact_input["producer"]["commit"] if artifact_input is not None
                                   else getattr(task, "branch", "") or frozen_base(self.store.get_task(task.id)))
            kwargs["transport_kind"] = os.environ.get(
                "REVERSE_AGENT_OPENCODE_TRANSPORT", "cli"
            ).strip() or "cli"
            if self.lease_provider is not None:
                kwargs["lease_provider"] = self.lease_provider
            from .opencode_executor import _selected_model_limits
            context_window, max_output_tokens = _selected_model_limits(self.store, task.id)
            if context_window is not None:
                kwargs["context_window"] = context_window
                if max_output_tokens is not None:
                    kwargs["max_output_tokens"] = max_output_tokens
            if _continuous_owner_task(self.store, task.id):
                # Owner decision 2026-11-15 (#1551): a long attempt that keeps producing
                # output is not cut at a fixed total duration; the executor's stall guard
                # stops a silent one. Only the runaway guard bounds the total, and the
                # executor keeps the 1 h cap where no stall guard applies.
                timeout = executor_runaway_seconds()
            kwargs["timeout"] = timeout
        return kwargs

    @staticmethod
    def _git_rev_parse_head(wt_path: str) -> str:
        try:
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=wt_path, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
            )
            root = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=wt_path,
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
            if Path(root.stdout.strip()).resolve() != Path(wt_path).resolve():
                return ""
            return result.stdout.strip()
        except Exception:
            return ""

    def _execute_single_role(
        self,
        *,
        role: str,
        task_id: str,
        prepared: Any,
        handoff: Path,
        executor: Any,
        baseline: tuple[dict[str, Any], ...],
        plan_digest: str,
        role_attempt: int,
        lease: LeaseHandle,
        coder_product_snapshot: tuple[dict[str, Any], ...] | None = None,
        checkpointer: Any | None = None,
        graph_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from .opencode_executor import (
            RoleContext,
            _collect_product_diff,
            _handoff_digest,
            _validate_plan_handoff,
            _validate_review_handoff,
            redact_secrets,
        )
        from reverse_agent.workflows.team_graph import (
            TeamGraphError,
            WorkerAssignment,
            WorkerExecutionResult,
            build_sequential_team_graph,
        )

        handoff_path = handoff
        if hasattr(prepared, "worktree"):
            wt = prepared.worktree
            prep_for_executor = prepared
        else:
            wt = prepared
            prep_for_executor = _FakePreparedCtx(worktree=prepared)
        if isinstance(wt, Path):
            wt_str = str(wt)
        else:
            wt_str = str(wt)
        _coder_snap: tuple[dict[str, Any], ...] = coder_product_snapshot or ()
        result_digest = ""
        roles_executed: list[str] = []
        role_results: list[dict[str, Any]] = []

        def _role_worker(wa: "WorkerAssignment") -> "WorkerExecutionResult":
            nonlocal plan_digest, result_digest, _coder_snap
            r = wa.role
            roles_executed.append(r)
            role_context = RoleContext(
                role=r, task_id=wa.task_id,
                workspace=Path(wt_str),
                plan_path=handoff_path / "plan.md",
                plan_digest=plan_digest,
            )
            if r == "planner":
                handoff_path.mkdir(parents=True, exist_ok=True)
            try:
                result = executor.execute_role_prepared(
                    prep_for_executor, self.store,
                    role_context=role_context,
                    event_callback=_DurableFencedCallback(
                        self.store, lease.run_id, task_id, lease.owner, lease.epoch,
                        forward=self._execution_service._store_event_callback,
                    ),
                )
            except Exception as exc:
                role_results.append({
                    "role": r, "success": False, "validation_exit_code": -1,
                    "classification": "executor_error",
                    "detail": f"{exc.__class__.__name__}:{exc}",
                })
                return WorkerExecutionResult(
                    worker_id=wa.worker_id, task_id=wa.task_id,
                    execution_id="", success=False, validation_exit_code=-1,
                    failure_classification="executor_error",
                    failure_detail=f"{exc.__class__.__name__}:{exc}",
                    reasons=(f"executor_exception:{exc.__class__.__name__}",),
                )

            if not result.success:
                role_results.append({
                    "role": r, "success": False,
                    "validation_exit_code": result.validation_exit_code,
                    "classification": result.failure_classification or "role_failed",
                    "detail": result.error,
                })
                return WorkerExecutionResult(
                    worker_id=wa.worker_id, task_id=wa.task_id,
                    execution_id=getattr(result, "execution_id", ""),
                    success=False, validation_exit_code=result.validation_exit_code,
                    failure_classification=result.failure_classification,
                    failure_detail=result.error,
                    reasons=(result.failure_classification or "role_failed",),
                )

            if r == "planner":
                invalid = _validate_plan_handoff(handoff_path / "plan.md")
                if invalid:
                    role_results.append({
                        "role": r, "success": False, "validation_exit_code": -1,
                        "classification": "invalid_plan_handoff", "detail": invalid,
                    })
                    return WorkerExecutionResult(
                        worker_id=wa.worker_id, task_id=wa.task_id,
                        execution_id=result.execution_id,
                        success=False, validation_exit_code=-1,
                        failure_classification="invalid_plan_handoff",
                        failure_detail=invalid, reasons=("invalid_plan_handoff",),
                    )
                result_digest = _handoff_digest(handoff_path / "plan.md")
                planner_post = _collect_product_diff(Path(wt_str))
                if planner_post != baseline:
                    role_results.append({
                        "role": r, "success": False, "validation_exit_code": -1,
                        "classification": "planner_product_mutation",
                        "detail": "planner mutated product files",
                    })
                    return WorkerExecutionResult(
                        worker_id=wa.worker_id, task_id=wa.task_id,
                        execution_id=result.execution_id,
                        success=False, validation_exit_code=-1,
                        failure_classification="planner_product_mutation",
                        failure_detail="planner mutated product files",
                        reasons=("planner_product_mutation",),
                    )
            elif r == "coder":
                if not (handoff_path / "plan.md").is_file():
                    role_results.append({
                        "role": r, "success": False, "validation_exit_code": -1,
                        "classification": "missing_plan_handoff",
                        "detail": "plan handoff missing",
                    })
                    return WorkerExecutionResult(
                        worker_id=wa.worker_id, task_id=wa.task_id,
                        execution_id=result.execution_id,
                        success=False, validation_exit_code=-1,
                        failure_classification="missing_plan_handoff",
                        failure_detail="plan handoff missing",
                        reasons=("missing_plan_handoff",),
                    )
                _coder_snap = _collect_product_diff(Path(wt_str))
                if not _coder_snap:
                    role_results.append({
                        "role": r, "success": False, "validation_exit_code": -1,
                        "classification": "no_coder_product_diff",
                        "detail": "coder produced no product diff",
                    })
                    return WorkerExecutionResult(
                        worker_id=wa.worker_id, task_id=wa.task_id,
                        execution_id=result.execution_id,
                        success=False, validation_exit_code=-1,
                        failure_classification="no_coder_product_diff",
                        failure_detail="coder produced no product diff",
                        reasons=("no_coder_product_diff",),
                    )
            elif r == "reviewer":
                invalid_rev = _validate_review_handoff(handoff_path / "review.md")
                if invalid_rev:
                    role_results.append({
                        "role": r, "success": False, "validation_exit_code": -1,
                        "classification": "invalid_review_handoff", "detail": invalid_rev,
                    })
                    return WorkerExecutionResult(
                        worker_id=wa.worker_id, task_id=wa.task_id,
                        execution_id=result.execution_id,
                        success=False, validation_exit_code=-1,
                        failure_classification="invalid_review_handoff",
                        failure_detail=invalid_rev, reasons=("invalid_review_handoff",),
                    )
                result_digest = _handoff_digest(handoff_path / "review.md")
                reviewer_post = _collect_product_diff(Path(wt_str))
                if reviewer_post != _coder_snap:
                    role_results.append({
                        "role": r, "success": False, "validation_exit_code": -1,
                        "classification": "reviewer_product_mutation",
                        "detail": "reviewer mutated product",
                    })
                    return WorkerExecutionResult(
                        worker_id=wa.worker_id, task_id=wa.task_id,
                        execution_id=result.execution_id,
                        success=False, validation_exit_code=-1,
                        failure_classification="reviewer_product_mutation",
                        failure_detail="reviewer mutated product",
                        reasons=("reviewer_product_mutation",),
                    )

            role_results.append({
                "role": r, "success": True,
                "validation_exit_code": result.validation_exit_code,
            })
            return WorkerExecutionResult(
                worker_id=wa.worker_id, task_id=wa.task_id,
                execution_id=result.execution_id,
                success=True, validation_exit_code=result.validation_exit_code,
                failure_classification="", failure_detail="",
            )

        base_assignment = WorkerAssignment(
            worker_id="durable_sequential",
            role=role,
            task_id=task_id,
            workspace_root=str(wt_str),
        )

        graph = build_sequential_team_graph(
            worker=_role_worker,
            skip_roles=set(("planner", "coder", "reviewer")) - {role},
            checkpointer=checkpointer,
        )
        try:
            graph.invoke(
                {"assignments": [base_assignment.to_dict()]},
                config=graph_config or {},
            )
        except TeamGraphError as exc:
            last = role_results[-1] if role_results else {}
            role_detail = redact_secrets(str(last.get("detail", "")))[:1024]
            detail = str(exc)
            if role_detail:
                detail = f"{detail}:{role_detail}"
            return {
                "success": False,
                "val_exit": -1,
                "classification": last.get("classification", "failed"),
                "detail": detail,
                "roles_executed": roles_executed,
                "role_results": role_results,
                "digest": "",
                "snapshot": (),
                "plan_digest": plan_digest,
            }

        last = role_results[-1] if role_results else {}
        snapshot_val = _coder_snap if role == "coder" else ()
        return {
            "success": True,
            "val_exit": 0,
            "classification": "",
            "detail": "",
            "roles_executed": roles_executed,
            "role_results": role_results,
            "digest": result_digest,
            "snapshot": snapshot_val,
            "plan_digest": plan_digest,
        }

    def _complete_durable_failure(
        self, task_id: str, run: Any, lease: Any,
        baseline: tuple[dict[str, Any], ...], plan_digest: str,
        roles_executed: list[str], role_results: list[dict[str, Any]],
        classification: str, failure_detail: str,
    ) -> None:
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, baseline,
            lease.owner, lease.epoch,
        )
        try:
            self.store._fenced_classify_failure(
                lease.run_id, task_id,
                classification=classification,
                detail=f"durable sequential team failed:{failure_detail}",
                owner=lease.owner, epoch=lease.epoch,
            )
        except TaskStoreError:
            pass
        try:
            self.store._fenced_add_event(
                lease.run_id, task_id,
                event_type="EXECUTOR_FINISHED",
                title="Durable sequential team failed",
                description=failure_detail,
                metadata={
                    "classification": classification,
                    "roles": roles_executed,
                    "run_id": lease.run_id,
                    "plan_digest": plan_digest,
                },
                owner=lease.owner, epoch=lease.epoch,
            )
        except TaskStoreError:
            pass

    # ---------------------------------------------------------------
    # Resume
    # ---------------------------------------------------------------

    def resume_sequential_team(
        self,
        task_id: str,
        *,
        workspace_root: str = "",
        lease_owner: str = "local",
        repository_base_sha: str = "",
        execution_authority_sha: str | None = None,
        planning_sha: str | None = None,
        checkpointer: Any | None = None,
    ) -> TaskExecutionOutcome:
        """Resume a durable sequential-team run from the last accepted checkpoint.

        Validates ALL identity invariants fail-closed. None/empty/whitespace
        authority or planning SHA fail before any recovery claim or epoch
        increment.
        """
        from .task_execution import TaskExecutionOutcome

        from .unknown_claim_isolation import refuse_held
        refuse_held(self.store, task_id)
        auth_sha, plan_sha = self._assert_trusted_identity_for_resume(
            execution_authority_sha=execution_authority_sha,
            planning_sha=planning_sha,
        )
        if repository_base_sha:
            repo_sha = repository_base_sha
        else:
            repo_sha = ""

        completed = self.store.get_task(task_id)
        if model_review_input(completed) and completed.status == "READY_FOR_REVIEW":
            row = self.store._conn.execute(
                "SELECT run_id FROM durable_runs WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if row is None:
                raise DurableResumeError(f"no_durable_run:{task_id}")
            completed_run = self.store._get_durable_run(row["run_id"])
            if (completed_run.execution_authority_sha != auth_sha or completed_run.planning_sha != plan_sha):
                raise DurableResumeError("model_review_authority_mismatch")
            return self._functional_checkpoint_outcome(task_id, completed_run)

        run = self.store._find_active_durable_run(task_id)
        if run is None:
            raise DurableResumeError(f"no_active_durable_run:{task_id}")

        run_obj = self.store._get_durable_run(run["run_id"])

        stored_task = self.store.get_task(task_id)

        if stored_task.executor_kind in {"opencode", "codex", "claude_code"}:
            try:
                resolve_repository_workspace(stored_task.repository)
            except RepositoryWorkspaceError as exc:
                raise DurableResumeError(
                    str(exc)
                )

        now_ms = _utc_now_ms()
        lease_expiry_ms = int(getattr(run_obj, "lease_expiry_ms", 0) or 0)
        existing_owner = getattr(run_obj, "lease_owner", "") or ""
        existing_epoch = int(getattr(run_obj, "lease_epoch", 0) or 0)

        if stored_task.status in ("READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE"):
            if self._has_functional_contract(task_id):
                return self._functional_checkpoint_outcome(task_id, run_obj)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run_obj.execution_id,
                success=True,
                validation_command_id=run_obj.validation_command_id or "git_diff_check",
                validation_exit_code=run_obj.validation_exit_code or 0,
            )

        if stored_task.orchestration_mode != "sequential_team":
            raise DurableResumeError(
                f"invalid_orchestration_mode:{stored_task.orchestration_mode}"
            )
        if stored_task.executor_kind != "opencode" and not model_review_input(stored_task):
            raise DurableResumeError(
                f"invalid_executor_kind:{stored_task.executor_kind}"
            )

        if auth_sha and run_obj.execution_authority_sha != auth_sha:
            raise DurableResumeError(
                f"authority_sha_mismatch:{run_obj.execution_authority_sha}!={auth_sha}"
            )
        if plan_sha and run_obj.planning_sha != plan_sha:
            raise DurableResumeError(
                f"planning_sha_mismatch:{run_obj.planning_sha}!={plan_sha}"
            )
        if repo_sha and run_obj.repository_base_sha != repo_sha:
            raise DurableResumeError(
                f"base_sha_mismatch:{run_obj.repository_base_sha}!={repo_sha}"
            )

        live_statuses = frozenset({
            "PREPARING_WORKSPACE", "RUNNING", "RUNNING_FIXTURE", "VALIDATING",
        })
        if (
            stored_task.status in live_statuses
            and lease_expiry_ms > now_ms
            and existing_owner
            and existing_epoch > 0
        ):
            raise DurableResumeError(
                f"durable_run_lease_live:{task_id}:"
                f"status={stored_task.status}:epoch={existing_epoch}:"
                f"owner={existing_owner}"
            )

        recovery_class = getattr(run_obj, "recovery_classification", "") or ""
        if stored_task.status != "INTERRUPTED":
            if stored_task.status not in ("BLOCKED", "FAILED", "CANCELLED"):
                raise DurableResumeError(
                    f"invalid_resume_status:{stored_task.status}"
                )

        if stored_task.status == "INTERRUPTED":
            if recovery_class not in ("orphan_stale_lease", "interrupted", "recovering"):
                raise DurableResumeError(
                    f"invalid_recovery_classification:{recovery_class}"
                )

        wt_path = run_obj.worktree_path
        if not wt_path:
            wt_path = workspace_root
        if workspace_root and run_obj.worktree_path != workspace_root:
            raise DurableResumeError(
                f"workspace_mismatch:{run_obj.worktree_path}!={workspace_root}"
            )

        if not Path(wt_path).exists():
            raise DurableResumeError(f"worktree_not_found:{wt_path}")

        actual_head = self._git_rev_parse_head(wt_path)
        stored_base = self._resume_base_head(stored_task, run_obj)
        if stored_base and actual_head != stored_base:
            raise DurableResumeError(
                f"repository_base_head_mismatch:{stored_base}!={actual_head}"
            )
        stored_wt_head = getattr(run_obj, "worktree_head_sha", "") or ""
        if stored_wt_head and actual_head != stored_wt_head:
            raise DurableResumeError(
                f"worktree_head_mismatch:{stored_wt_head}!={actual_head}"
            )

        accepted_cp = getattr(run_obj, "accepted_checkpoint", "") or ""
        if accepted_cp == "" and not model_review_input(stored_task):
            raise DurableResumeError(
                f"pre_pre_planner_no_reconstruction_path:{task_id}:"
                f"accepted_checkpoint_empty_fail_closed"
            )

        resume_owner = lease_owner or existing_owner or "task-api-resume"
        require_interrupted = stored_task.status == "INTERRUPTED"
        lease = self.store._recover_durable_lease(
            run_obj.run_id, resume_owner,
            expiry_ms=self.expiry_ms,
            require_interrupted=require_interrupted,
        )
        _hb = _HeartbeatContext(
            store=self.store,
            run_id=lease.run_id,
            owner=lease.owner,
            epoch=lease.epoch,
            expiry_ms=self.expiry_ms,
            heartbeat_window_ms=self.heartbeat_window_ms,
        )
        try:
            return _hb.heartbeat_during(
                lambda: self._resume_with_lease(
                    task_id, wt_path, run_obj, lease,
                    checkpointer=checkpointer,
                )
            )
        except _CrashSimulated:
            raise
        except Exception:
            self.store._release_durable_lease(lease.run_id, lease.owner, lease.epoch)
            raise

    # ---------------------------------------------------------------
    # Single-mode durable resume / recovery
    # ---------------------------------------------------------------

    def resume_single(
        self,
        task_id: str,
        *,
        workspace_root: str = "",
        lease_owner: str = "task-api-resume",
        repository_base_sha: str = "",
        execution_authority_sha: str | None = None,
        planning_sha: str | None = None,
    ) -> Any:
        """Resume/recover a durable single-mode run from the last accepted
        checkpoint. Uses same fencing, identity, and recovery semantics as
        sequential-team resume; executor dispatch is skipped when its result
        has already been durably accepted.
        """
        from .task_execution import TaskExecutionOutcome

        from .unknown_claim_isolation import refuse_held
        refuse_held(self.store, task_id)
        auth_sha, plan_sha = self._assert_trusted_identity_for_resume(
            execution_authority_sha=execution_authority_sha,
            planning_sha=planning_sha,
        )

        stored_task = self.store.get_task(task_id)
        if (self._has_functional_contract(task_id)
                and stored_task.status in ("READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE")):
            row = self.store._conn.execute("SELECT run_id FROM durable_runs WHERE task_id = ? ORDER BY created_at DESC LIMIT 1", (task_id,)).fetchone()
            if row is None:
                raise DurableResumeError(f"no_durable_run:{task_id}")
            completed_run = self.store._get_durable_run(row["run_id"])
            if model_review_input(stored_task) and (completed_run.execution_authority_sha != auth_sha
                                                    or completed_run.planning_sha != plan_sha):
                raise DurableResumeError("model_review_authority_mismatch")
            return self._functional_checkpoint_outcome(task_id, completed_run)
        if stored_task.status in ("READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE"):
            run_raw = self.store._find_active_durable_run(task_id)
            if run_raw is None:
                row = self.store._conn.execute(
                    "SELECT run_id, execution_id FROM durable_runs "
                    "WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if row is None:
                    raise DurableResumeError(f"no_durable_run:{task_id}")
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=row["execution_id"] or "",
                    success=True,
                    validation_command_id="git_diff_check",
                    validation_exit_code=0,
                )
            if isinstance(run_raw, dict):
                run_id = run_raw["run_id"]
            else:
                run_id = run_raw.run_id
            run_obj = self.store._get_durable_run(run_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run_obj.execution_id,
                success=True,
                validation_command_id=run_obj.validation_command_id or "git_diff_check",
                validation_exit_code=run_obj.validation_exit_code or 0,
            )

        run_raw = self.store._find_active_durable_run(task_id)
        if run_raw is None:
            raise DurableResumeError(f"no_active_durable_run:{task_id}")

        if isinstance(run_raw, dict):
            run_id = run_raw["run_id"]
        else:
            run_id = run_raw.run_id
        run_obj = self.store._get_durable_run(run_id)
        stored_task = self.store.get_task(task_id)

        if stored_task.status in ("READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE"):
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run_obj.execution_id,
                success=True,
                validation_command_id=run_obj.validation_command_id or "git_diff_check",
                validation_exit_code=run_obj.validation_exit_code or 0,
            )

        if stored_task.orchestration_mode != "single":
            raise DurableResumeError(
                f"invalid_orchestration_mode:{stored_task.orchestration_mode}"
            )

        if stored_task.executor_kind in {"opencode", "codex", "claude_code"}:
            try:
                resolve_repository_workspace(stored_task.repository)
            except RepositoryWorkspaceError as exc:
                raise DurableResumeError(
                    str(exc)
                )

        if auth_sha and run_obj.execution_authority_sha != auth_sha:
            raise DurableResumeError(
                f"authority_sha_mismatch:{run_obj.execution_authority_sha}!={auth_sha}"
            )
        if plan_sha and run_obj.planning_sha != plan_sha:
            raise DurableResumeError(
                f"planning_sha_mismatch:{run_obj.planning_sha}!={plan_sha}"
            )

        now_ms = _utc_now_ms()
        lease_expiry_ms = int(getattr(run_obj, "lease_expiry_ms", 0) or 0)
        existing_owner = getattr(run_obj, "lease_owner", "") or ""
        existing_epoch = int(getattr(run_obj, "lease_epoch", 0) or 0)

        live_statuses = frozenset({
            "PREPARING_WORKSPACE", "RUNNING", "RUNNING_FIXTURE", "VALIDATING",
        })
        fixture_validation_receipt = (
            stored_task.executor_kind == "deterministic_fixture"
            and run_obj.accepted_checkpoint == "POST_VALIDATION"
            and not self._has_functional_contract(task_id)
        )
        if (
            (stored_task.status in live_statuses or fixture_validation_receipt)
            and lease_expiry_ms > now_ms
            and existing_owner
            and existing_epoch > 0
        ):
            raise DurableResumeError(
                f"durable_run_lease_live:{task_id}:"
                f"status={stored_task.status}:epoch={existing_epoch}:"
                f"owner={existing_owner}"
            )

        recovery_class = getattr(run_obj, "recovery_classification", "") or ""
        if stored_task.status == "INTERRUPTED":
            if recovery_class not in ("orphan_stale_lease", "interrupted", "recovering"):
                raise DurableResumeError(
                    f"invalid_recovery_classification:{recovery_class}"
                )
        elif stored_task.status not in ("BLOCKED", "FAILED", "CANCELLED", "INTERRUPTED"):
            raise DurableResumeError(
                f"invalid_resume_status:{stored_task.status}"
            )

        # An accepted fixture result can only be revalidated in the checkout
        # it produced. A legacy row with no identity must not fall back to cwd.
        fixture_worktree_required = (
            stored_task.executor_kind == "deterministic_fixture"
            and not fixture_validation_receipt
            and run_obj.accepted_checkpoint in {"POST_PLANNER", "POST_CODER", "POST_REVIEWER", "POST_VALIDATION"}
        )
        if fixture_worktree_required and not (run_obj.worktree_path and run_obj.worktree_head_sha):
            raise DurableResumeError(f"fixture_worktree_identity_missing:{task_id}")

        wt_path = run_obj.worktree_path
        if not wt_path:
            wt_path = workspace_root
        if workspace_root and run_obj.worktree_path and run_obj.worktree_path != workspace_root:
            raise DurableResumeError(
                f"workspace_mismatch:{run_obj.worktree_path}!={workspace_root}"
            )

        if fixture_validation_receipt:
            # This checkpoint already accepted fixture hygiene. Read its saved
            # result even if the disposable checkout has since been removed.
            if (stored_task.status != "INTERRUPTED"
                    or run_obj.execution_id != stored_task.execution_id
                    or run_obj.validation_command_id != "git_diff_check"
                    or run_obj.validation_exit_code != 0
                    or not re.fullmatch(r"[0-9a-f]{64}", run_obj.validation_output_digest or "")):
                raise DurableResumeError(f"fixture_post_validation_receipt_invalid:{task_id}")
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run_obj.execution_id,
                success=True,
                validation_command_id=run_obj.validation_command_id,
                validation_exit_code=run_obj.validation_exit_code,
            )

        accepted_cp_pre = getattr(run_obj, "accepted_checkpoint", "") or ""
        if not Path(wt_path).exists() and accepted_cp_pre != "PRE_PLANNER":
            raise DurableResumeError(f"worktree_not_found:{wt_path}")

        fixture_before_dispatch = (
            stored_task.executor_kind == "deterministic_fixture"
            and accepted_cp_pre == "PRE_PLANNER" and not run_obj.worktree_path
        )
        if not fixture_before_dispatch and Path(wt_path).exists():
            actual_head = self._git_rev_parse_head(wt_path)
            if fixture_worktree_required and actual_head != run_obj.worktree_head_sha:
                raise DurableResumeError(f"fixture_worktree_head_mismatch:{task_id}")
            stored_base = self._resume_base_head(stored_task, run_obj)
            if stored_base and actual_head != stored_base:
                raise DurableResumeError(
                    f"repository_base_head_mismatch:{stored_base}!={actual_head}"
                )

        accepted_cp = getattr(run_obj, "accepted_checkpoint", "") or ""
        if accepted_cp == "POST_VALIDATION" and not self._has_functional_contract(task_id):
            stored = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run_obj.execution_id,
                success=True,
                validation_command_id=run_obj.validation_command_id or "git_diff_check",
                validation_exit_code=run_obj.validation_exit_code or 0,
            )

        if accepted_cp == "" and not model_review_input(stored_task):
            raise DurableResumeError(
                f"pre_pre_planner_no_reconstruction_path:{task_id}:"
                f"accepted_checkpoint_empty_fail_closed"
            )

        resume_owner = lease_owner or existing_owner or "task-api-resume"
        require_interrupted = stored_task.status == "INTERRUPTED"
        lease = self.store._recover_durable_lease(
            run_id, resume_owner,
            expiry_ms=self.expiry_ms,
            require_interrupted=require_interrupted,
        )
        assert lease.epoch > existing_epoch, "recovery epoch must be strictly newer"

        _hb = _HeartbeatContext(
            store=self.store,
            run_id=lease.run_id,
            owner=lease.owner,
            epoch=lease.epoch,
            expiry_ms=self.expiry_ms,
            heartbeat_window_ms=self.heartbeat_window_ms,
        )
        try:
            return _hb.heartbeat_during(
                lambda: self._resume_single_with_lease(
                    task_id, wt_path, run_obj, lease,
                )
            )
        except _CrashSimulated:
            raise
        except _FixtureCheckoutIdentityError as exc:
            # Dispatch finished, but there is no accepted checkout to resume.
            # A lease release alone would strand the task in RUNNING.
            self._fail_dispatch(task_id, lease, exc)
            raise
        except Exception:
            self.store._release_durable_lease(lease.run_id, lease.owner, lease.epoch)
            raise

    def _resume_single_with_lease(
        self,
        task_id: str,
        workspace_root: str,
        run: Any,
        lease: LeaseHandle,
    ) -> Any:
        """Resume a single-mode durable run using an explicit checkpoint
        state machine. Each accepted checkpoint has its own path:

        A. PRE_PLANNER  -> executor dispatch (direct, fenced) -> validation
        B. POST_PLANNER -> no dispatch -> collect changed -> POST_CODER -> POST_REVIEWER -> validation
        C. POST_CODER   -> no dispatch -> POST_REVIEWER -> validation
        D. POST_REVIEWER -> no dispatch -> validation only
        E. POST_VALIDATION -> return persisted terminal truth

        Executor dispatch count is exactly 0 for B, C, D, E.
        """
        from .task_execution import TaskExecutionOutcome
        from .task_runtime import LocalValidationRunner
        from .opencode_executor import (
            _collect_product_diff,
            _collect_final_product_files,
        )

        self.store._validate_durable_lease(lease.run_id, lease.owner, lease.epoch)

        if model_review_input(self.store.get_task(task_id)):
            return self._execute_model_review(task_id, workspace_root, lease)

        artifact_failure = self._admit_artifact_input(task_id, lease, resume=True)
        if artifact_failure is not None:
            return artifact_failure

        stored = self.store.get_task(task_id)
        if validation_only_input(stored):
            return self._validate_input_without_roles(task_id, lease)
        if stored.status == "INTERRUPTED":
            self.store._fenced_transition_to(
                lease.run_id, task_id, "RUNNING",
                lease.owner, lease.epoch,
            )

        accepted = run.accepted_checkpoint
        task = self.store.get_task(task_id)
        executor_kind = task.executor_kind
        review_status = (
            "READY_FOR_REVIEW_FIXTURE"
            if executor_kind == "deterministic_fixture"
            else "READY_FOR_REVIEW"
        )
        role_attempt = run.role_attempt

        if accepted == "POST_VALIDATION":
            if self._has_functional_contract(task_id):
                return self._functional_checkpoint_outcome(task_id, run, lease)
            stored = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run.execution_id,
                success=True,
                validation_command_id=run.validation_command_id or "git_diff_check",
                validation_exit_code=run.validation_exit_code or 0,
            )

        wt_path = str(run.worktree_path or workspace_root)
        prepared_path = Path(wt_path)
        if not (accepted == "PRE_PLANNER" and executor_kind == "deterministic_fixture"):
            baseline_product = (
                _collect_product_diff(prepared_path)
                if prepared_path.exists() else ()
            )
            self.store._fenced_set_changed_files(
                lease.run_id, task_id, baseline_product,
                lease.owner, lease.epoch,
            )

        if accepted == "PRE_PLANNER":
            return self._resume_single_pre_planner(
                task_id, workspace_root, run, lease,
                task, executor_kind, role_attempt,
                prepared_path, review_status,
            )
        elif accepted == "POST_PLANNER":
            return self._resume_single_post_planner(
                task_id, prepared_path, run, lease,
                role_attempt, review_status,
            )
        elif accepted == "POST_CODER":
            return self._resume_single_post_coder(
                task_id, prepared_path, run, lease,
                role_attempt, review_status,
            )
        elif accepted == "POST_REVIEWER":
            return self._resume_single_post_reviewer(
                task_id, prepared_path, run, lease,
                role_attempt, review_status,
            )
        else:
            raise DurableResumeError(
                f"unknown_accepted_checkpoint:{accepted}:{task_id}"
            )

    def _resume_single_pre_planner(
        self,
        task_id: str,
        workspace_root: str,
        run: Any,
        lease: LeaseHandle,
        task: Any,
        executor_kind: str,
        role_attempt: int,
        prepared_path: Path,
        review_status: str,
    ) -> Any:
        """Resume from PRE_PLANNER: executor dispatch is needed.

        For opencode: reconstruct prepared context, use execute_role_prepared.
        For deterministic_fixture: create executor, call execute() directly.
        Both paths use fenced callbacks and store facades.
        """
        from .task_execution import TaskExecutionOutcome
        from .task_runtime import LocalValidationRunner
        from .opencode_executor import (
            _collect_final_product_files,
        )

        executor_kwargs = self._build_executor_kwargs(task)
        idempotency_key = f"single-exec-{task_id}-{run.execution_id}"
        partial = self.store._conn.execute(
            "SELECT checkpoint_id FROM quota_partial_checkpoints WHERE run_id=? AND state='RESUMING'",
            (lease.run_id,)).fetchone()
        if partial:
            # Saved work is a distinct dispatch; the interrupted call remains journaled.
            idempotency_key += "-quota-" + partial[0]
        request_digest = _digest(_json_payload({
            "task_id": task_id,
            "execution_id": run.execution_id,
            "workspace_root": workspace_root,
            "repo_base": run.repository_base_sha,
        }))

        # Check for ambiguous external operation.
        if self.store._external_operation_prevents_dispatch(
            idempotency_key, request_digest,
            run_id=lease.run_id,
            owner=lease.owner,
            epoch=lease.epoch,
        ):
            self.store._fenced_classify_failure(
                lease.run_id, task_id,
                classification="ambiguous_external_operation",
                detail="external operation already recorded; refusing second dispatch",
                owner=lease.owner, epoch=lease.epoch,
            )
            self.store._fenced_terminalize(
                lease.run_id, task_id,
                terminal_status="FAILED",
                validation_command_id="",
                validation_exit_code=-1,
                validation_output_digest="",
                failure_classification="ambiguous_external_operation",
                failure_detail="external operation already recorded; refusing second dispatch",
                owner=lease.owner, epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False, validation_command_id="",
                validation_exit_code=-1,
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        if executor_kind == "deterministic_fixture":
            if partial:
                raise DurableResumeError(f"fixture_quota_checkpoint_unexpected:{task_id}")
            # PRE_PLANNER did not accept executor work. Use the same fixture
            # dispatch and checkout claims as a fresh run, after the PENDING
            # check above, instead of discovering an old directory by path.
            return self._dispatch_fixture_durable_single(
                task_id=task_id, run=run, lease=lease, task=task,
                workspace_root=workspace_root, executor_kwargs=executor_kwargs,
                idempotency_key=idempotency_key, request_digest=request_digest,
                role_attempt=role_attempt, revalidate_checkout=True,
            )

        ext_op = self.store._record_external_operation(
            operation_key=f"single-exec-{task_id}",
            idempotency_key=idempotency_key,
            request_digest=request_digest,
            run_id=lease.run_id,
            task_id=task_id,
            owner=lease.owner,
            epoch=lease.epoch,
        )

        try:
            executor = self.router.create_executor(
                executor_kind=executor_kind, **executor_kwargs
            )
        except Exception as exc:
            self.store._fenced_classify_failure(
                lease.run_id, task_id,
                classification="blocked", detail=str(exc),
                owner=lease.owner, epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False, validation_command_id="",
                validation_exit_code=-1,
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        store_facade = _DurableFencedExecutorStore(
            self.store, lease.run_id, task_id,
            lease.owner, lease.epoch,
        )
        fenced_cb = _DurableFencedCallback(
            self.store, lease.run_id, task_id,
            lease.owner, lease.epoch,
        )

        try:
            if executor_kind in {"opencode", "codex", "claude_code"}:
                from .opencode_executor import OpenCodeExecutor, RoleContext
                reconstruct = (executor.reconstruct_prepared_context if executor_kind in {"codex", "claude_code"}
                               else OpenCodeExecutor.reconstruct_prepared_context)
                prepared = reconstruct(
                    worktree_path=str(run.worktree_path or prepared_path),
                    base_sha=run.worktree_head_sha or run.repository_base_sha,
                    execution_id=run.execution_id,
                )
                exec_role_ctx = RoleContext(
                    role="executor",
                    task_id=task_id,
                    workspace=prepared.worktree,
                )
                exec_raw = executor.execute_role_prepared(
                    prepared,
                    store_facade,
                    role_context=exec_role_ctx,
                    event_callback=fenced_cb,
                )
                prepared_path = prepared.worktree
                wt_path = str(prepared_path)
                exec_result = {
                    "success": exec_raw.success,
                    "validation_command_id": exec_raw.validation_command_id,
                    "validation_exit_code": exec_raw.validation_exit_code,
                    "validation_output_digest": exec_raw.validation_output_digest,
                    "changed_files": exec_raw.changed_files or [],
                    "error": exec_raw.error,
                    "failure_classification": getattr(
                        exec_raw, "failure_classification", ""
                    ),
                    "failure_reset_at": getattr(exec_raw, "failure_reset_at", ""),
                }
            else:
                exec_raw = executor.execute(
                    task_id,
                    store_facade,
                    workspace_root=workspace_root,
                    event_callback=fenced_cb,
                )
                computed_wt = os.path.join(workspace_root, task_id)
                if Path(computed_wt).exists():
                    self.store._set_worktree_identity(
                        lease.run_id, computed_wt,
                        self._git_rev_parse_head(computed_wt),
                        lease.owner, lease.epoch,
                    )
                    wt_path = computed_wt
                    prepared_path = Path(wt_path)
                exec_result = {
                    "success": exec_raw.success,
                    "validation_command_id": exec_raw.validation_command_id,
                    "validation_exit_code": exec_raw.validation_exit_code,
                    "validation_output_digest": exec_raw.validation_output_digest,
                    "changed_files": exec_raw.changed_files or [],
                    "error": exec_raw.error,
                    "failure_classification": getattr(
                        exec_raw, "failure_classification", ""
                    ),
                    "failure_reset_at": getattr(exec_raw, "failure_reset_at", ""),
                }
        except Exception as exc:
            from .model_availability import availability_error
            unavailable = availability_error(str(exc))
            dispatch_class = "MODEL_UNAVAILABLE" if unavailable else "executor_dispatch_failed"
            dispatch_detail = unavailable or f"executor_dispatch_exception:{exc}"
            self.store._fenced_classify_failure(
                lease.run_id, task_id,
                classification=dispatch_class,
                detail=dispatch_detail,
                owner=lease.owner, epoch=lease.epoch,
            )
            self.store._fenced_terminalize(
                lease.run_id, task_id,
                terminal_status="FAILED",
                validation_command_id="",
                validation_exit_code=-1,
                validation_output_digest="",
                failure_classification=dispatch_class,
                failure_detail=dispatch_detail,
                owner=lease.owner, epoch=lease.epoch,
            )
            self.store._reconcile_external_operation(
                operation_id=ext_op.operation_id,
                external_operation_id=ext_op.operation_id,
                result_state="failure",
                run_id=lease.run_id,
                owner=lease.owner,
                epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False, validation_command_id="",
                validation_exit_code=-1,
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        if partial:
            self.store.quota_checkpoint(lease.run_id, partial[0], lease.owner, lease.epoch, state="RESUMED")

        if getattr(exec_raw, "quota_pause", None) is not None:
            pause = exec_raw.quota_pause
            self.store._reconcile_external_operation(
                operation_id=ext_op.operation_id, external_operation_id=ext_op.operation_id,
                result_state="failure", run_id=lease.run_id, owner=lease.owner, epoch=lease.epoch)
            self.store.interrupt_for_quota(lease.run_id, task_id, lease.owner, lease.epoch, pause)
            return TaskExecutionOutcome(task_id=task_id, execution_id=run.execution_id,
                success=False, validation_command_id="", validation_exit_code=-1,
                failure_classification="quota_paused" if pause["state"] == "PAUSED" else "quota_checkpoint_failed",
                failure_detail=_json_payload(pause), quota_pause=pause)

        from .model_availability import availability_error
        unavailable = availability_error(str(exec_result.get("failure_classification", "")) + " " + str(exec_result.get("error", "")))
        if unavailable:
            exec_result.update(success=False, failure_classification="MODEL_UNAVAILABLE", error=unavailable)
            fenced_cb(task_id, {"type": "MODEL_UNAVAILABLE", "title": "Model unavailable",
                                "metadata": {"reason": unavailable}})
        from .routing_inputs import model_refused
        finals = [event.metadata.get("final_text", "") for event in self.store.get_events(task_id)
                  if event.type == "EXECUTOR_COMPLETED"]
        explicit_refusal = exec_result.get("failure_classification") in {"policy_refusal", "MODEL_REFUSED"}
        if model_refused(finals[-1] if finals else "", changed_files=exec_result.get("changed_files"),
                         policy_refusal=explicit_refusal):
            exec_result.update(success=False, failure_classification="MODEL_REFUSED", error="MODEL_REFUSED")
            fenced_cb(task_id, {"type": "MODEL_REFUSED", "title": "Model declined task",
                                "metadata": {"content_class": next((e.metadata.get("content_class", "code")
                                    for e in self.store.get_events(task_id) if e.type == "MODEL_SELECTED"), "code")}})
        success_flag = exec_result["success"]
        self.store._reconcile_external_operation(
            operation_id=ext_op.operation_id,
            external_operation_id=ext_op.operation_id,
            result_state="success" if success_flag else "failure",
            run_id=lease.run_id,
            owner=lease.owner,
            epoch=lease.epoch,
        )

        if not success_flag:
            # Provider detail follows the trusted executor prefix; its
            # arbitrary text must not override the typed failure class here
            # either (resume path, review finding on the dispatch-path guard).
            classification = (
                "blocked"
                if "unapproved" in exec_result.get("error", "")
                and not exec_result.get("error", "").startswith("opencode_nonzero:exit=")
                else exec_result.get("failure_classification", "failed")
            ) or "failed"
            self.store._accept_checkpoint(
                lease.run_id, "POST_PLANNER",
                _digest(str(exec_result.get("error", ""))),
                role_attempt, lease.owner, lease.epoch,
            )
            self.store._accept_checkpoint(
                lease.run_id, "POST_CODER", "",
                role_attempt, lease.owner, lease.epoch,
            )
            self.store._accept_checkpoint(
                lease.run_id, "POST_REVIEWER", "",
                role_attempt, lease.owner, lease.epoch,
            )
            self.store._accept_checkpoint(
                lease.run_id, "POST_VALIDATION", "",
                role_attempt, lease.owner, lease.epoch,
            )
            self.store._fenced_terminalize(
                lease.run_id, task_id,
                terminal_status="FAILED",
                validation_command_id=exec_result.get("validation_command_id", ""),
                validation_exit_code=exec_result.get("validation_exit_code", -1),
                validation_output_digest=exec_result.get("validation_output_digest", ""),
                failure_classification=classification,
                failure_detail=exec_result.get("error", "executor failed"),
                failure_reset_at=exec_result.get("failure_reset_at", ""),
                owner=lease.owner, epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False,
                validation_command_id=exec_result.get("validation_command_id", ""),
                validation_exit_code=exec_result.get("validation_exit_code", -1),
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        # --- Success path: accept checkpoints through validation ---
        self.store._accept_checkpoint(
            lease.run_id, "POST_PLANNER",
            _digest(_json_payload(exec_result)),
            role_attempt, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_PLANNER")
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, tuple(exec_result.get("changed_files", [])),
            lease.owner, lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_CODER", "",
            role_attempt, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_CODER")

        exec_val_cmd = exec_result.get("validation_command_id", "git_diff_check")
        exec_val_exit = exec_result.get("validation_exit_code", 0)
        exec_val_digest = exec_result.get("validation_output_digest", "")
        self.store._set_validation_result(
            lease.run_id,
            command_id=exec_val_cmd,
            exit_code=exec_val_exit,
            output_digest=exec_val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_REVIEWER", "",
            role_attempt, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_REVIEWER")

        return self._resume_single_validate_and_terminal(
            task_id, prepared_path, run, lease,
            role_attempt, review_status,
        )

    def _resume_single_post_planner(
        self,
        task_id: str,
        prepared_path: Path,
        run: Any,
        lease: LeaseHandle,
        role_attempt: int,
        review_status: str,
    ) -> Any:
        """Resume from POST_PLANNER: no executor dispatch.

        Executor result already durably accepted. Collect changed files,
        persist, accept POST_CODER, then POST_REVIEWER, then validate.
        """
        from .task_execution import TaskExecutionOutcome
        from .opencode_executor import _collect_product_diff

        baseline_product = (
            _collect_product_diff(prepared_path)
            if prepared_path.exists() else ()
        )
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, tuple(baseline_product),
            lease.owner, lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_CODER", "",
            role_attempt, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_CODER")
        self.store._accept_checkpoint(
            lease.run_id, "POST_REVIEWER", "",
            role_attempt, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_REVIEWER")
        return self._resume_single_validate_and_terminal(
            task_id, prepared_path, run, lease,
            role_attempt, review_status,
        )

    def _resume_single_post_coder(
        self,
        task_id: str,
        prepared_path: Path,
        run: Any,
        lease: LeaseHandle,
        role_attempt: int,
        review_status: str,
    ) -> Any:
        """Resume from POST_CODER: no executor dispatch.

        Accept POST_REVIEWER, then validate.
        """
        self.store._accept_checkpoint(
            lease.run_id, "POST_REVIEWER", "",
            role_attempt, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_REVIEWER")
        return self._resume_single_validate_and_terminal(
            task_id, prepared_path, run, lease,
            role_attempt, review_status,
        )

    def _resume_single_post_reviewer(
        self,
        task_id: str,
        prepared_path: Path,
        run: Any,
        lease: LeaseHandle,
        role_attempt: int,
        review_status: str,
    ) -> Any:
        """Resume from POST_REVIEWER: no executor dispatch.

        Validate only.
        """
        return self._resume_single_validate_and_terminal(
            task_id, prepared_path, run, lease,
            role_attempt, review_status,
        )

    def _resume_single_validate_and_terminal(
        self,
        task_id: str,
        prepared_path: Path,
        run: Any,
        lease: LeaseHandle,
        role_attempt: int,
        review_status: str,
    ) -> Any:
        """Common validation + terminalization for all resume paths."""
        from .task_execution import TaskExecutionOutcome
        from .task_runtime import LocalValidationRunner
        from .opencode_executor import _collect_final_product_files

        val_command_id, val_exit, val_output, val_digest = self._validate_prepared_artifact(
            task_id, prepared_path, run, lease)

        self.store._set_validation_result(
            lease.run_id,
            command_id=val_command_id,
            exit_code=val_exit,
            output_digest=val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_VALIDATION", "",
            role_attempt, lease.owner, lease.epoch,
        )
        _check_crash_seam("POST_VALIDATION")

        self.store._fenced_set_task_validation(
            lease.run_id, task_id,
            command_id=val_command_id,
            exit_code=val_exit,
            output_digest=val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )

        final_changed = _collect_final_product_files(prepared_path)
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, tuple(final_changed),
            lease.owner, lease.epoch,
        )

        self.store._fenced_transition_to(
            lease.run_id, task_id, "VALIDATING",
            lease.owner, lease.epoch,
        )
        if val_exit == 0:
            self.store._fenced_transition_to(
                lease.run_id, task_id, review_status,
                lease.owner, lease.epoch,
            )
            self.store._fenced_add_event(
                lease.run_id, task_id,
                event_type="VALIDATED",
                title="Durable single execution validated (resume)",
                description="resume validation completed",
                metadata={
                    "validation_exit_code": val_exit,
                    "validation_command_id": val_command_id,
                    "run_id": lease.run_id,
                },
                owner=lease.owner, epoch=lease.epoch,
            )
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run.execution_id,
                success=True,
                validation_command_id=val_command_id,
                validation_exit_code=val_exit,
            )

        self.store._fenced_terminalize(
            lease.run_id, task_id,
            terminal_status="FAILED",
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            validation_output_digest=val_digest,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
            owner=lease.owner, epoch=lease.epoch,
        )
        return TaskExecutionOutcome(
            task_id=task_id,
            execution_id=run.execution_id,
            success=False,
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
        )

    def _resume_with_lease(
        self,
        task_id: str,
        workspace_root: str,
        run: Any,
        lease: LeaseHandle,
        *,
        checkpointer: Any | None = None,
    ) -> TaskExecutionOutcome:
        from .task_execution import TaskExecutionOutcome
        from .opencode_executor import _collect_product_diff

        if model_review_input(self.store.get_task(task_id)):
            return self._execute_model_review(task_id, workspace_root, lease)

        artifact_failure = self._admit_artifact_input(task_id, lease, resume=True)
        if artifact_failure is not None:
            return artifact_failure

        if validation_only_input(self.store.get_task(task_id)):
            return self._validate_input_without_roles(task_id, lease)

        if run.accepted_checkpoint == "POST_VALIDATION":
            if self._has_functional_contract(task_id):
                return self._functional_checkpoint_outcome(task_id, run, lease)
            stored = self.store.get_task(task_id)
            if stored.status == "READY_FOR_REVIEW":
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=run.execution_id,
                    success=True,
                    validation_command_id=run.validation_command_id or "git_diff_check",
                    validation_exit_code=run.validation_exit_code or 0,
                )

        if run.accepted_checkpoint == "":
            if not run.worktree_path:
                raise DurableResumeError(
                    f"pre_pre_planner_crash_no_prepared_worktree:{task_id}:"
                    f"cannot_dispatch_roles_from_workspace_root_fail_closed"
                )
            actual_head = self._git_rev_parse_head(run.worktree_path)
            stored_wt_head = getattr(run, "worktree_head_sha", "") or ""
            if stored_wt_head and actual_head != stored_wt_head:
                raise DurableResumeError(
                    f"pre_pre_planner_worktree_head_mismatch:{task_id}:"
                    f"stored={stored_wt_head}:actual={actual_head}"
                )
            if not stored_wt_head:
                raise DurableResumeError(
                    f"pre_pre_planner_no_worktree_identity:{task_id}:"
                    f"cannot_prove_prepared_worktree_fail_closed"
                )

        if run.accepted_checkpoint == "POST_REVIEWER":
            return self._resume_from_post_reviewer(task_id, run, lease, run.role_attempt)

        run_role_attempt = run.role_attempt

        # Interrupted Coder handling: if Coder started but POST_CODER was not accepted,
        # preserve partial diff, persist bounded digest, increment attempt.
        if run.accepted_checkpoint in ("PRE_PLANNER", "POST_PLANNER") and run.current_role == "coder":
            wt_path = run.worktree_path or workspace_root
            partial = _collect_product_diff(Path(wt_path)) if Path(wt_path).exists() else ()
            if partial:
                partial_digest = _digest(_json_payload(list(partial)))
                self.store._set_partial_coder_diff_digest(
                    lease.run_id, partial_digest, lease.owner, lease.epoch
                )
                self.store._set_coder_product_diff_digest(
                    lease.run_id, partial_digest, lease.owner, lease.epoch
                )
            run_role_attempt = run_role_attempt + 1
            self.store._set_role_attempt(
                lease.run_id, "coder", run_role_attempt, lease.owner, lease.epoch
            )
            self.store._set_recovery_classification(
                lease.run_id, "interrupted", lease.owner, lease.epoch
            )

        return self._resume_roles(
            task_id=task_id,
            workspace_root=workspace_root,
            run=run,
            lease=lease,
            executor=None,
            accepted=run.accepted_checkpoint,
            current_role=run.current_role,
            role_attempt=run_role_attempt,
            checkpointer=checkpointer,
        )

    def _resume_roles(
        self,
        *,
        task_id: str,
        workspace_root: str,
        run: Any,
        lease: LeaseHandle,
        executor: Any,
        accepted: str,
        current_role: str,
        role_attempt: int,
        checkpointer: Any | None = None,
    ) -> TaskExecutionOutcome:
        from .task_execution import TaskExecutionOutcome
        from .task_runtime import LocalValidationRunner
        from .opencode_executor import (
            _collect_product_diff,
            _collect_final_product_files,
            _handoff_digest,
            _remove_handoff,
            handoff_dir,
            redact_secrets,
        )
        from reverse_agent.workflows.team_graph import TeamGraphError

        self.store._validate_durable_lease(lease.run_id, lease.owner, lease.epoch)

        stored = self.store.get_task(task_id)
        if stored.status == "INTERRUPTED":
            self.store._fenced_transition_to(
                lease.run_id, task_id, "RUNNING",
                lease.owner, lease.epoch,
            )

        if accepted == "POST_REVIEWER":
            return self._resume_from_post_reviewer(task_id, run, lease, role_attempt)
        if accepted == "POST_VALIDATION":
            if self._has_functional_contract(task_id):
                return self._functional_checkpoint_outcome(task_id, run, lease)
            stored = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run.execution_id,
                success=True,
                validation_command_id=run.validation_command_id or "git_diff_check",
                validation_exit_code=run.validation_exit_code or 0,
            )

        if executor is None:
            task = self.store.get_task(task_id)
            try:
                executor = self.router.create_executor(
                    executor_kind="opencode", **self._build_executor_kwargs(task)
                )
            except Exception as exc:
                self.store._fenced_classify_failure(
                    lease.run_id, task_id,
                    classification="blocked", detail=str(exc),
                    owner=lease.owner, epoch=lease.epoch,
                )
                final = self.store.get_task(task_id)
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=final.execution_id,
                    success=False, validation_command_id="",
                    validation_exit_code=-1,
                    failure_classification=final.failure_classification,
                    failure_detail=final.failure_detail,
                )

        wt_path = run.worktree_path or workspace_root
        prepared_path = Path(wt_path)
        handoff = handoff_dir(prepared_path) if prepared_path.exists() else None

        # A restarted host must reconstruct the complete executor context from
        # the durable run identity.  Passing only a Path works for lightweight
        # test doubles, but the real OpenCode executor requires the persisted
        # base SHA, execution ID, and locally resolved CLI identity before it
        # can dispatch the remaining role.
        prepared_for_executor: Any = prepared_path
        reconstruct = getattr(executor, "reconstruct_prepared_context", None)
        if callable(reconstruct):
            try:
                prepared_for_executor = reconstruct(
                    worktree_path=wt_path,
                    base_sha=run.worktree_head_sha or run.repository_base_sha,
                    execution_id=run.execution_id,
                    opencode_exe=getattr(executor, "_opencode_exe", None),
                )
            except Exception as exc:
                detail = "resume_prepared_context_invalid:" + redact_secrets(
                    f"{exc.__class__.__name__}:{exc}"
                )[:1024]
                self.store._fenced_classify_failure(
                    lease.run_id,
                    task_id,
                    classification="resume_context_invalid",
                    detail=detail,
                    owner=lease.owner,
                    epoch=lease.epoch,
                )
                final = self.store.get_task(task_id)
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=final.execution_id,
                    success=False,
                    validation_command_id="",
                    validation_exit_code=-1,
                    failure_classification="resume_context_invalid",
                    failure_detail=detail,
                )

        baseline_product = _collect_product_diff(prepared_path) if prepared_path.exists() else ()
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, baseline_product,
            lease.owner, lease.epoch,
        )

        plan_digest = run.planner_handoff_digest
        review_digest = run.reviewer_handoff_digest
        coder_product_snapshot: tuple[dict[str, Any], ...] = ()

        if accepted == "POST_CODER":
            persisted_coder_digest = run.coder_product_diff_digest
            if persisted_coder_digest == "":
                self.store._fenced_classify_failure(
                    lease.run_id, task_id,
                    classification="coder_snapshot_missing",
                    detail="persistent Coder snapshot digest is empty; refusing to resume Reviewer",
                    owner=lease.owner, epoch=lease.epoch,
                )
                final = self.store.get_task(task_id)
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=final.execution_id,
                    success=False, validation_command_id="",
                    validation_exit_code=-1,
                    failure_classification="coder_snapshot_missing",
                    failure_detail="persistent Coder snapshot digest is empty; refusing to resume Reviewer",
                )
            reconstructed_digest = _digest(_json_payload(list(baseline_product)))
            if reconstructed_digest != persisted_coder_digest:
                self.store._fenced_classify_failure(
                    lease.run_id, task_id,
                    classification="coder_snapshot_mismatch",
                    detail=f"persisted Coder snapshot digest {persisted_coder_digest} does not match reconstructed worktree digest {reconstructed_digest}; refusing to resume Reviewer",
                    owner=lease.owner, epoch=lease.epoch,
                )
                final = self.store.get_task(task_id)
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=final.execution_id,
                    success=False, validation_command_id="",
                    validation_exit_code=-1,
                    failure_classification="coder_snapshot_mismatch",
                    failure_detail=f"persisted Coder snapshot digest {persisted_coder_digest} does not match reconstructed worktree digest {reconstructed_digest}; refusing to resume Reviewer",
                )
            coder_product_snapshot = baseline_product

        _graph_config = {"configurable": {"thread_id": lease.run_id}}

        # Resolve production checkpointer from persisted checkpoint_db_path
        _resume_saver = checkpointer
        if _resume_saver is None and run.checkpoint_db_path:
            cp_path = run.checkpoint_db_path
            if Path(cp_path).exists():
                import sqlite3 as _sq3
                _cp_conn = _sq3.connect(
                    cp_path, isolation_level=None, check_same_thread=False
                )
                _cp_conn.execute("PRAGMA journal_mode=WAL")
                _resume_saver = _make_strict_saver(_cp_conn)

        remaining_roles = [
            r for r, cp in [
                ("planner", "POST_PLANNER"),
                ("coder", "POST_CODER"),
                ("reviewer", "POST_REVIEWER"),
            ]
            if cp not in ("POST_PLANNER",) or accepted != "POST_PLANNER"
            if cp not in ("POST_PLANNER", "POST_CODER") or accepted != "POST_CODER"
        ]

        if accepted == "PRE_PLANNER":
            remaining_roles = ["planner", "coder", "reviewer"]
        elif accepted == "POST_PLANNER":
            remaining_roles = ["coder", "reviewer"]
        elif accepted == "POST_CODER":
            remaining_roles = ["reviewer"]
        elif accepted == "POST_REVIEWER":
            return self._resume_from_post_reviewer(task_id, run, lease, role_attempt)

        for role in remaining_roles:
            cp_name = _checkpoint_name_for_role(role)
            if not cp_name:
                continue

            result = self._execute_single_role(
                role=role,
                task_id=task_id,
                prepared=prepared_for_executor,
                handoff=handoff or Path(wt_path) / ".handoff",
                executor=executor,
                baseline=baseline_product,
                plan_digest=plan_digest,
                role_attempt=role_attempt,
                lease=lease,
                coder_product_snapshot=coder_product_snapshot,
                checkpointer=_resume_saver,
                graph_config=_graph_config,
            )

            if not result["success"]:
                self._complete_durable_failure(
                    task_id, run, lease, baseline_product, plan_digest,
                    roles_executed=result.get("roles_executed", []),
                    role_results=result.get("role_results", []),
                    classification=result.get("classification", "failed"),
                    failure_detail=result.get("detail", "role failed"),
                )
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=run.execution_id,
                    success=False, validation_command_id="",
                    validation_exit_code=result.get("val_exit", -1),
                    failure_classification=result.get("classification", "failed"),
                    failure_detail=result.get("detail", "role failed"),
                )

            if role == "planner":
                plan_digest = result["digest"]
                self.store._set_planner_handoff_digest(
                    lease.run_id, plan_digest, lease.owner, lease.epoch
                )
            elif role == "coder":
                coder_product_snapshot = result["snapshot"]
                coder_digest = _digest(_json_payload(list(coder_product_snapshot)))
                self.store._set_coder_product_diff_digest(
                    lease.run_id, coder_digest, lease.owner, lease.epoch
                )
                plan_digest = result.get("plan_digest", plan_digest)
            elif role == "reviewer":
                review_digest = result["digest"]
                self.store._set_reviewer_handoff_digest(
                    lease.run_id, review_digest, lease.owner, lease.epoch
                )

            self.store._accept_checkpoint(
                lease.run_id, cp_name,
                result.get("digest", ""),
                role_attempt, lease.owner, lease.epoch,
            )
            _check_crash_seam(cp_name)

        if handoff:
            _remove_handoff(handoff)
        val_command_id, val_exit, val_output, val_digest = self._validate_prepared_artifact(
            task_id, wt_path, run, lease)

        self.store._set_validation_result(
            lease.run_id, command_id=val_command_id,
            exit_code=val_exit, output_digest=val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_VALIDATION", "",
            role_attempt, lease.owner, lease.epoch,
        )

        self.store._fenced_set_task_validation(
            lease.run_id, task_id,
            command_id=val_command_id,
            exit_code=val_exit,
            output_digest=val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )

        final_changed = _collect_final_product_files(prepared_path)
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, final_changed,
            lease.owner, lease.epoch,
        )

        self.store._fenced_transition_to(
            lease.run_id, task_id, "VALIDATING",
            lease.owner, lease.epoch,
        )
        if val_exit == 0:
            self.store._fenced_transition_to(
                lease.run_id, task_id, "READY_FOR_REVIEW",
                lease.owner, lease.epoch,
            )
            self.store._fenced_add_event(
                lease.run_id, task_id,
                event_type="VALIDATED",
                title="Durable sequential team validated (resume)",
                description="resume per-role checkpoint acceptance completed",
                metadata={
                    "validation_exit_code": val_exit,
                    "validation_command_id": val_command_id,
                    "plan_digest": plan_digest,
                    "review_digest": review_digest,
                    "run_id": lease.run_id,
                },
                owner=lease.owner, epoch=lease.epoch,
            )
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run.execution_id,
                success=True,
                validation_command_id=val_command_id,
                validation_exit_code=val_exit,
            )

        self.store._fenced_terminalize(
            lease.run_id, task_id,
            terminal_status="FAILED",
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            validation_output_digest=val_digest,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
            owner=lease.owner, epoch=lease.epoch,
        )
        return TaskExecutionOutcome(
            task_id=task_id,
            execution_id=run.execution_id,
            success=False,
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
        )

    def _resume_from_post_reviewer(
        self, task_id: str, run: DurableRun, lease: LeaseHandle,
        role_attempt: int,
    ) -> TaskExecutionOutcome:
        from .task_execution import TaskExecutionOutcome
        stored = self.store.get_task(task_id)
        if stored.status == "READY_FOR_REVIEW":
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run.execution_id,
                success=True,
                validation_command_id=run.validation_command_id or "git_diff_check",
                validation_exit_code=run.validation_exit_code or 0,
            )
        workspace = run.worktree_path
        from .task_runtime import LocalValidationRunner
        from .opencode_executor import _remove_handoff, handoff_dir
        _remove_handoff(handoff_dir(Path(workspace)))
        val_command_id, val_exit, val_output, val_digest = self._validate_prepared_artifact(
            task_id, workspace, run, lease)

        self.store._fenced_transition_to(
            lease.run_id, task_id, "VALIDATING",
            lease.owner, lease.epoch,
        )
        if val_exit == 0:
            self.store._fenced_transition_to(
                lease.run_id, task_id, "READY_FOR_REVIEW",
                lease.owner, lease.epoch,
            )
            self.store._fenced_add_event(
                lease.run_id, task_id,
                event_type="VALIDATED",
                title="Sequential team validated (resume from POST_REVIEWER)",
                description="post-reviewer validation passed",
                metadata={"validation_exit_code": val_exit},
                owner=lease.owner, epoch=lease.epoch,
            )
            self.store._set_validation_result(
                lease.run_id,
                command_id=val_command_id,
                exit_code=val_exit,
                output_digest=val_digest,
                owner=lease.owner, epoch=lease.epoch,
            )
            self.store._accept_checkpoint(
                lease.run_id, "POST_VALIDATION", "",
                role_attempt, lease.owner, lease.epoch,
            )
            self.store._fenced_set_task_validation(
                lease.run_id, task_id,
                command_id=val_command_id,
                exit_code=val_exit,
                output_digest=val_digest,
                owner=lease.owner, epoch=lease.epoch,
            )
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run.execution_id,
                success=True,
                validation_command_id=val_command_id,
                validation_exit_code=val_exit,
            )
        self.store._fenced_terminalize(
            lease.run_id, task_id,
            terminal_status="FAILED",
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            validation_output_digest=val_digest,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
            owner=lease.owner, epoch=lease.epoch,
        )
        return TaskExecutionOutcome(
            task_id=task_id,
            execution_id=run.execution_id,
            success=False,
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
        )

    # ---------------------------------------------------------------
    # Lease management
    # ---------------------------------------------------------------

    def acquire_lease(
        self,
        *,
        task_id: str,
        lease_owner: str,
        repository_base_sha: str = "",
        worktree_path: str = "",
    ) -> LeaseHandle:
        task = self.store.get_task(task_id)
        return self.store._acquire_durable_lease(
            task_id=task_id,
            execution_id=task.execution_id,
            lease_owner=lease_owner,
            expiry_ms=self.expiry_ms,
            execution_authority_sha=self._trusted_authority_sha(),
            planning_sha=self._trusted_planning_sha(),
        )

    def heartbeat_lease(self, run_id: str, owner: str, epoch: int) -> None:
        self.store._heartbeat_durable_lease(run_id, owner, epoch, self.expiry_ms)

    def recover_lease(
        self, task_id: str, lease_owner: str
    ) -> LeaseHandle:
        run_raw = self.store._find_active_durable_run(task_id)
        if run_raw is None:
            raise DurableError(f"no_active_durable_run:{task_id}")
        if isinstance(run_raw, dict):
            run_id = run_raw["run_id"]
        else:
            run_id = run_raw.run_id
        return self.store._recover_durable_lease(
            run_id, lease_owner, expiry_ms=self.expiry_ms,
            require_interrupted=False,
        )

    # ---------------------------------------------------------------
    # Checkpoint
    # ---------------------------------------------------------------

    def accept_checkpoint(
        self,
        run_id: str,
        checkpoint_name: str,
        *,
        artifact_digest: str = "",
        owner: str,
        epoch: int,
        role_attempt: int = 1,
    ) -> DurableCheckpoint:
        if checkpoint_name not in ACCEPTED_CHECKPOINTS:
            raise DurableError(f"invalid_checkpoint_name:{checkpoint_name}")
        return self.store._accept_checkpoint(
            run_id, checkpoint_name, artifact_digest,
            role_attempt, owner, epoch
        )

    def get_checkpoints(self, run_id: str) -> tuple[DurableCheckpoint, ...]:
        return self.store._get_durable_checkpoints(run_id)

    # ---------------------------------------------------------------
    # External operations
    # ---------------------------------------------------------------

    def record_external_operation(
        self,
        *,
        operation_key: str,
        idempotency_key: str,
        request_digest: str,
        run_id: str = "",
        task_id: str = "",
        owner: str = "",
        epoch: int = 0,
    ) -> ExternalOperation:
        return self.store._record_external_operation(
            operation_key=operation_key,
            idempotency_key=idempotency_key,
            request_digest=request_digest,
            run_id=run_id,
            task_id=task_id,
            owner=owner,
            epoch=epoch,
        )

    def reconcile_external_operation(
        self,
        operation_id: str,
        *,
        external_operation_id: str,
        result_state: str,
        run_id: str = "",
        owner: str = "",
        epoch: int = 0,
    ) -> ExternalOperation:
        return self.store._reconcile_external_operation(
            operation_id=operation_id,
            external_operation_id=external_operation_id,
            result_state=result_state,
            run_id=run_id,
            owner=owner,
            epoch=epoch,
        )

    def prevent_duplicate_dispatch(
        self,
        *,
        idempotency_key: str,
        request_digest: str,
        run_id: str = "",
        owner: str = "",
        epoch: int = 0,
    ) -> bool:
        return self.store._external_operation_prevents_dispatch(
            idempotency_key, request_digest,
            run_id=run_id, owner=owner, epoch=epoch,
        )

    # ---------------------------------------------------------------
    # Stale-run reconciliation
    # ---------------------------------------------------------------

    def reconcile_expired_runs(
        self,
        *,
        now_ms: int | None = None,
        max_age_ms: int | None = None,
        live_owner: str = "",
        live_task_ids: Any = (),
    ) -> tuple[dict[str, Any], ...]:
        """Find expired active run leases, mark stale tasks INTERRUPTED,
        record orphan/stale-lease classification.

        Does NOT automatically launch models. Returns list of reconciliation records.
        """
        current_ms = now_ms or _utc_now_ms()
        quota_records = self.store.recover_quota_pauses(now_ms=current_ms)
        return quota_records + self.store._reconcile_expired_runs(
            now_ms=current_ms,
            max_age_ms=max_age_ms or self.expiry_ms,
            live_owner=live_owner,
            live_task_ids=live_task_ids,
        )

    # ---------------------------------------------------------------
    # Recovery info
    # ---------------------------------------------------------------

    def get_resume_context(self, task_id: str) -> ResumeContext:
        run_raw = self.store._find_active_durable_run(task_id)
        if run_raw is None:
            raise DurableError(f"no_active_durable_run:{task_id}")
        if isinstance(run_raw, dict):
            run = _row_to_durable_run(dict(run_raw))
        else:
            run = run_raw
        checkpoints = self.store._get_durable_checkpoints(run.run_id)
        return ResumeContext(
            run=run,
            lease=LeaseHandle(
                run_id=run.run_id,
                task_id=run.task_id,
                execution_id=run.execution_id,
                owner=run.lease_owner,
                epoch=run.lease_epoch,
                expiry_ms=run.lease_expiry_ms,
                worktree_path=run.worktree_path,
                repository_base_sha=run.repository_base_sha,
            ),
            accepted_checkpoint=run.accepted_checkpoint,
            current_role=run.current_role,
            role_attempt=run.role_attempt,
            checkpoints=checkpoints,
        )

    # ---------------------------------------------------------------
    # Digest helpers
    # ---------------------------------------------------------------

    def plan_handoff_digest(self, run_id: str) -> str:
        run = self.store._get_durable_run(run_id)
        return run.planner_handoff_digest

    def coder_product_diff_digest(self, run_id: str) -> str:
        run = self.store._get_durable_run(run_id)
        return run.coder_product_diff_digest

    def review_handoff_digest(self, run_id: str) -> str:
        run = self.store._get_durable_run(run_id)
        return run.reviewer_handoff_digest

    def checkpoint_sequence(self, run_id: str) -> tuple[str, ...]:
        cps = self.store._get_durable_checkpoints(run_id)
        return tuple(c.checkpoint_name for c in cps)


def _require_frozen_base(task: Any, prepared_base: str) -> None:
    """Refuse before any model call when the worktree was not prepared at the frozen base (#1526).

    An artifact consumer (review, repair) is bound to its producer's commit instead,
    which ``prepared_original_base`` has already checked.
    """
    if load_input_binding(task) is not None:
        return
    frozen = frozen_base(task)
    if frozen and prepared_base != frozen:
        raise TaskStoreError("functional_base_mismatch")


# ---------------------------------------------------------------------------
# Executor kwargs helper
# ---------------------------------------------------------------------------

def _build_resume_executor_kwargs(
    *,
    stored_task: Any,
    binding_resolver: Any | None = None,
    lease_provider: Any | None = None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if stored_task.executor_kind == "opencode":
        binding_ref = getattr(stored_task, "binding_ref", "") or ""
        if binding_ref:
            resolver = binding_resolver or __import__(
                "reverse_agent.platform_v1.binding_resolver",
                fromlist=["BindingResolver"],
            ).BindingResolver()
            kwargs["binding_resolution"] = resolver.resolve(
                binding_ref, task_executor="opencode"
            )
        else:
            model_id = (
                getattr(stored_task, "model_profile_ref", "") or ""
            ) or os.environ.get("REVERSE_AGENT_OPENCODE_MODEL", "")
            from .binding_resolver import BindingResolutionError
            from .subscription_gateway import BLOCKED, unbound_model_cause
            if unbound_model_cause(model_id):
                raise BindingResolutionError(BLOCKED)
            kwargs["model_id"] = model_id
        kwargs["repo_dir"] = opencode_repository_directory(getattr(stored_task, "repository", ""))
        kwargs["base_ref"] = getattr(stored_task, "branch", "") or frozen_base(stored_task)
        kwargs["transport_kind"] = os.environ.get(
            "REVERSE_AGENT_OPENCODE_TRANSPORT", "cli"
        ).strip() or "cli"
        if lease_provider is not None:
            kwargs["lease_provider"] = lease_provider
    return kwargs
