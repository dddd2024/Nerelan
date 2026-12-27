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
    _single_dispatch_idempotency_key,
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

from .durable_execution_resume import DurableResumeMixin
from .durable_execution_support import (
    _DurableFencedCallback,
    _DurableFencedExecutorStore,
    _FakePreparedCtx,
    _HeartbeatContext,
    _check_strict_serde_active,
    _make_strict_saver,
)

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


class DurableExecutionService(DurableResumeMixin):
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

        idempotency_key = _single_dispatch_idempotency_key(task_id, run.execution_id)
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
