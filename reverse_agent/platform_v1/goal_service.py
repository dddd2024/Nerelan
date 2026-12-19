"""Persistent Goal -> Spec -> Plan -> Tasks workflow for Platform V2.

The artifact layout follows GitHub Spec Kit's separation of specification,
plan and executable tasks while retaining the existing TaskStore as execution
truth.  Planning is deterministic and editable; it makes no model call.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
import os
import inspect
import re
import json
import time
import math
import subprocess
import shutil

from .model_availability import (EXECUTOR_TERMINATED, HOST_RETRY_CLASSES, HOST_VERSION_CHANGED, UPSTREAM_CONNECTION,
                                 OWNER_WINDOW_POOL_MISROUTE, assistant_access_issue, transient_overload)
from .goal_source_issue import GoalSourceIssues
from typing import Any, Callable, Mapping, Sequence

from .control_store import GoalRecord, PlatformControlStore, encode_cursor, reject_sensitive_keys
from .repository_workspace import (
    RepositoryWorkspaceError,
    is_offline_app,
    resolve_repository_workspace,
)
from .run_store import ORPHANED_PREPARATION, TaskStore, TaskStoreError, _utc_now, pre_dispatch_interruption
from .functional_validation import (
    freeze_contract, functional_evidence, git_output, load_contract, normalize_allowed_paths, normalize_checks,
    repository_base,
)
from .quota_guard import LIMIT_HIT
from .model_router import task_traits
from .routing_inputs import requirements
from .required_review_artifact import normalize_required_artifacts, freeze_required_artifacts, load_required_artifacts
from .run_read_model import publication_projection

_INITIAL_WAIT = "initial_resource_wait"
INITIAL_MODEL_RECHECK_SECONDS = 60.0


def _goal_generated_at() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _initial_resource_wait(decision: Mapping[str, Any]) -> dict[str, Any] | None:
    """Host-owned opt-in marker, never a general retry of model refusal/failure."""
    if os.environ.get("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED") != "1":
        return None
    if decision.get("reason") not in {"no_runnable_model", "pinned_model_unavailable", "review_not_independent"}:
        return None
    if decision.get("temporary_resource_blocked") is not True:
        return None
    now = time.time()
    due = decision.get("retry_at")
    if type(due) not in (int, float) or not math.isfinite(due) or due <= now:
        due = now + INITIAL_MODEL_RECHECK_SECONDS
    return {"version": 1, "kind": "resource",
            "retry_at": max(now + 1, min(due, now + INITIAL_MODEL_RECHECK_SECONDS))}
from .artifact_handoff import (
    ACCEPTED_CATEGORY, _load_evidence, freeze_handoff_contract, load_handoff_contract, model_review_input,
    normalize_input, publication_blocker, published_plan_tasks, validate_plan_inputs,
    validate_review_dependency_cycles,
)
from .model_review import ABANDONED_NO_REPLY


def _resolve_orchestration_mode(payload: Mapping[str, Any]) -> str:
    """Goal routing mode: an explicit choice, else the legacy default.

    ``orchestration_mode`` is a *routing* contract, not an economic label:
    ``single`` runs every planned task on one binding and refuses the agent
    planner, so it cannot carry an independent review; ``agent_team`` routes
    each task by role (a review gets another model family). The break-even
    selector (#1267) compares one executing agent against several, which is a
    plan-shape question; mapping its answer onto this field would silently
    drop review independence. The former hook also only ever received ``{}``
    (no task count exists at creation), so it could never fire. Outcomes are
    recorded per Goal by ``control_store.refresh_goal_status``.
    """
    explicit = payload.get("orchestration_mode") if "orchestration_mode" in payload else None
    return str(explicit) if explicit else "sequential_team"


def _reroute_guard_skip(goal_service: Any, decision: Mapping[str, Any]) -> tuple[bool, Any]:
    """Seam C helper: should a quota-hold reroute onto the candidate account be skipped?

    Pure decision lifted out of ``GoalService._reroute_quota_held`` so it can be
    unit-tested without the full reroute fixture. Returns ``(skip, account_ref)``.
    It is flag-gated and best-effort: with the switch off, a missing provider or
    resolver, an unmappable binding, an unknown account, or any guard failure all
    return ``(False, None)`` so the legacy reroute still happens.
    """
    if os.environ.get("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED") != "1":
        return False, None
    provider = getattr(goal_service, "account_status_provider", None)
    resolver = getattr(goal_service, "binding_account_resolver", None)
    if provider is None or resolver is None:
        return False, None
    try:
        candidate_account = resolver(decision.get("binding_ref"))
        if candidate_account is None:
            return False, None
        from .multi_account.dispatch import reroute_guard
        verdict = reroute_guard(provider(), candidate_account)
        return bool(verdict.get("skip")), candidate_account
    except Exception:  # noqa: BLE001 - the guard must never block the reroute
        return False, None


@dataclass(frozen=True)
class PlannedTask:
    id: str
    title: str
    instruction: str
    dependencies: tuple[str, ...] = ()
    capability: str = "execute_task"
    validation_checks: tuple[dict[str, str], ...] = ()
    artifact_input: dict[str, str] | None = None
    validation_command_id: str = ""
    agent_role: str = ""
    difficulty: int = 3
    kind: str = "code"
    context_need: int = 0
    needs: tuple[str, ...] = ()
    required_artifacts: tuple[dict[str, str], ...] = ()
    allowed_paths: tuple[str, ...] = ()
    difficulty_signals: dict[str, Any] | None = None
    verifiability: str = ""
    change_risk: str = ""


AGENT_TASK_ROLES = frozenset({"planner", "complex", "coder", "simple", "reviewer"})
# Compatibility fallback for callers supplying only a legacy role resolver.
ESCALATION_LADDER = {"simple": "coder", "coder": "complex"}
# Failures a pricier agent would hit the same way (login, workspace, base,
# contract, artifact, budget, cancellation, transport) never escalate.
# Provider overload: bounded same-model retries with exponential backoff.
MAX_TRANSIENT_RETRIES = 2
TRANSIENT_BACKOFF_SECONDS = 120


def _parse_utc(value: str) -> float | None:
    from datetime import datetime
    try:
        return datetime.fromisoformat((value or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_NON_AGENT_FAILURE = re.compile(
    r"auth|login|readiness|unavailable|not_found|network|transport|dispatch|session|resume|workspace"
    r"|contract|artifact|budget|reservation|cancel|head_moved|base|ambiguous|coordinator|process_start"
    r"|rate_limit|quota|api_error")

_LEGACY_CLEANUP_UNCERTAIN_PREFIX = "opencode_timeout:cleanup_unconfirmed:"


_STOPPED_TASK_STATUSES = frozenset({"FAILED", "BLOCKED", "INTERRUPTED", "CANCELLED"})
_FAILURE_EVENT_TYPES = ("EXECUTOR_FINISHED", "VALIDATED")
_MAX_ATTEMPTS_SHOWN = 10


# Owner decision 2026-11-12 B: failures the host classifies as not the model's
# fault retry on the same model, at most MAX_TRANSIENT_RETRIES per plan step,
# and never consume the window's max_retries (task count and tokens still apply).
# HOST_RETRY_CLASSES (imported above) lives in model_availability; measured profiles share it.
HOST_RETRY_REASON = "host_retry"
# #1596: a stall (no output for the stall interval) is mostly a silent upstream refusal
# or hang, not the machine stopping the agent. It is still a free retry that keeps the
# retained tree, but it moves to another binding when one is eligible; the stalled
# binding cools down pool-wide (quota_guard.liveness_cooldown). EXECUTOR_TERMINATED
# keeps the same-model resume.
STALL_REROUTED = "rerouted"
STALL_NO_ALTERNATIVE = "no_alternative"
STALL_ROUTES_CHECKED_LIMIT = 1024
# Continuous run (#1538, #1553): a window that runs until the Owner stops it never ends
# a goal over provider or liveness failures (stall, host kill, overload, 429, quota).
# Past the free per-step cap such a step keeps retrying, on another binding when one
# is eligible, after a backoff that doubles up to this ceiling, and never spends
# max_retries. Model-judging failures (checks, timeouts, refusals) keep their budget.
PATIENT_BACKOFF_MAX_SECONDS = 15 * 60
PATIENT_REPEAT_BACKOFF_THRESHOLD = 6
PATIENT_REPEAT_BACKOFF_MULTIPLIER = 4
OWNER_RETRY_REASON = "owner_retry"
# A stop the host caused rather than the model's work: its own liveness/plumbing
# faults (Owner decision 2026-11-12 B) and its own gate defects. Once the host runs
# new code, such a stop is retried once without an Owner click (2026-11-26: #1504
# and #1552 stayed BLOCKED after their gate fixes shipped).
UPGRADE_RETRY_CLASSES = HOST_RETRY_CLASSES | frozenset({"patch_hygiene_failed", "review_not_independent"})
UPGRADE_RETRY_ORIGIN = "host_upgrade_sweep"
# Executors record a failed hygiene gate as a generic validation failure with
# this structured reason; ordinary failing tests carry other details.
_HYGIENE_GATE_DETAILS = ("functional_patch_hygiene_failed",)


def _upgrade_retryable(task: Any) -> bool:
    if task.failure_classification in UPGRADE_RETRY_CLASSES:
        return True
    return (task.failure_classification == "deterministic_validation_failure"
            and str(task.failure_detail or "").strip() in _HYGIENE_GATE_DETAILS)
UPGRADE_RETRY_LIMIT = 10
# Refusals that settle a step for this host version. Any other refusal (review
# intent unverifiable, run still recovering, no model available right now) may
# clear by itself, so the sweep stays unfinished and is tried again later.
UPGRADE_RETRY_FINAL_REFUSALS = frozenset({
    "owner_retry_step_not_stopped", "owner_retry_step_not_found", "owner_retry_not_agent_team",
    "owner_retry_host_check", "goal_revision_conflict", "goal_source_issue_closed"})
REVIEW_LOOP_REASONS = ("model_review_repair:", "model_review_refresh:")
# An INTERRUPTED attempt the Owner retry closed so it never runs beside its replacement (#1515).
OWNER_RETRY_SUPERSEDED = "owner_retry_superseded"


def _patient_backoff_seconds(free_used: int, *, quota_failure: bool = False) -> int:
    """Doubling backoff that escalates the ceiling for repeated non-quota loops."""
    cap = PATIENT_BACKOFF_MAX_SECONDS
    if not quota_failure and free_used >= PATIENT_REPEAT_BACKOFF_THRESHOLD:
        cap = PATIENT_BACKOFF_MAX_SECONDS * PATIENT_REPEAT_BACKOFF_MULTIPLIER
    return min(TRANSIENT_BACKOFF_SECONDS * (2 ** free_used), cap)


def _non_model_reason(reason: Any) -> bool:
    """An escalation that retried after a failure that was not the model's (decision B)."""
    reason = str(reason or "")
    return (reason in {"transient_overload", EXECUTOR_TERMINATED} or reason.startswith(HOST_RETRY_REASON)
            or bool(LIMIT_HIT.search(reason)))  # quota/rate limits are the account's answer


# A "failed:<class>" escalation names only the failed attempt's class; the attempt's
# honest cause (model_profiles.neutral_failure, #1677) decides whether it judged the model.
# Rows written before #1601/#1619 recorded stalls, host kills and reviewer silence this
# way, so a continuous window kept spending max_retries on them and parked every goal.
# Liveness/quota causes retry like host faults; other host plumbing (a base the host
# prepared wrong, a review it could not keep independent) shares the per-step free cap
# even in a continuous window, so a deterministic host defect never retries forever.
_PLUMBING_RETAIN_CAUSES = frozenset({
    "server_session_error",
    "server_role_deadline_exceeded",
    "claude_code_stream_limit_exceeded",
    "codex_stream_limit_exceeded",
})
_HOST_CAUSES = frozenset({*HOST_RETRY_CLASSES, "quota_or_rate_limit", "model_review_abandoned_no_reply",
                          ORPHANED_PREPARATION, *_PLUMBING_RETAIN_CAUSES})


_WALL_TIMEOUT = re.compile(r"(?:opencode|codex|claude_code)_timeout:(\d+)")


def _wall_timeout(classification: Any, detail: Any) -> str:
    """'wall_timeout' for an attempt the host cut at its fixed total limit (at most 1 h), else "".

    Owner decision 2026-11-15 (#1551): a fixed total duration is not a judgement of the
    model; #1552 lost its whole retry budget to three such cuts while still working.
    It counts as host plumbing (shares the per-step free cap), never as a model failure.
    A cut at the 24 h runaway guard or one whose cleanup was unconfirmed is not this.
    """
    from .durable_execution import MAX_EXECUTOR_TIMEOUT_SECONDS
    match = _WALL_TIMEOUT.fullmatch(str(detail or "").strip())
    if str(classification or "") == "timeout" and match and int(match.group(1)) <= MAX_EXECUTOR_TIMEOUT_SECONDS:
        return "wall_timeout"
    return ""


def _attempt_failure_cause(attempt: Any) -> str:
    from .model_profiles import neutral_failure

    return (neutral_failure(attempt.failure_classification, attempt.failure_detail)
            or _wall_timeout(attempt.failure_classification, attempt.failure_detail))


def _retry_kind(row: Mapping[str, Any]) -> str:
    """'owner', 'host' (liveness/quota), 'plumbing' (other host fault) or 'model'."""
    reason = str(row.get("reason") or "")
    if reason == OWNER_RETRY_REASON:
        return "owner"
    if _non_model_reason(reason):
        return "host"
    cause = str(row.get("cause") or "")
    if cause and reason.startswith("failed:"):
        return "host" if cause in _HOST_CAUSES else "plumbing"
    return "model"


def _free_retries_used(history: Sequence[Mapping[str, Any]], plan_task_id: str) -> int:
    """Non-model retries this plan step has used; all of them share one cap of MAX_TRANSIENT_RETRIES."""
    return sum(row["plan_task_id"] == plan_task_id and _retry_kind(row) in {"host", "plumbing"} for row in history)


def _routing_retries_spent(history: Sequence[Mapping[str, Any]], *, patient: bool = False) -> int:
    """Escalations that spent the window's max_retries.

    Decision B: the first MAX_TRANSIENT_RETRIES non-model retries of each plan step
    are free; any beyond that cap spend max_retries like a model failure. Owner
    retries (decision A) never do. Task count and tokens still bound all of them.
    In a continuous window (``patient``) transient host retries never spend max_retries,
    and neither do review repairs: max_review_rounds bounds those. One failed coding
    attempt otherwise left no budget to fix what the reviewer found (P0-D2 r8).
    Binding misroutes stop at the free cap and never spend max_retries, including
    any legacy misroute rows above the cap.
    """
    free: dict[str, int] = {}
    spent = 0
    for row in history:
        kind = _retry_kind(row)
        if kind == "owner":
            continue
        if patient and str(row.get("reason") or "").startswith(REVIEW_LOOP_REASONS):
            continue
        if kind in {"host", "plumbing"}:
            if patient and kind == "host":
                continue
            used = free.get(row["plan_task_id"], 0)
            free[row["plan_task_id"]] = used + 1
            if used < MAX_TRANSIENT_RETRIES or (patient and row.get("cause") == OWNER_WINDOW_POOL_MISROUTE):
                continue
        spent += 1
    return spent


REFUSED_SECOND_DISPATCH = "external operation already recorded; refusing second dispatch"
# Margin past the reviewer call timeout before a legacy no-reply review is settled (#1618).
NO_REPLY_GRACE_SECONDS = 240

# Receipts that prove an external call settled; anything else (PENDING, UNKNOWN,
# a state this code does not know) may still be running or have run remotely.
_SETTLED_EXTERNAL_STATES = ("SUCCESS", "RECONCILED")


def _unresolved_external_operations(conn: Any, task_id: str) -> list[dict[str, Any]]:
    """External calls of ``task_id`` with no settled receipt (#1515)."""
    return [dict(row) for row in conn.execute(
        "SELECT operation_id, operation_key, state FROM durable_external_operations "
        "WHERE task_id = ? AND state NOT IN (?, ?) ORDER BY created_at, operation_id",
        (task_id, *_SETTLED_EXTERNAL_STATES)).fetchall()]


def _stranded_source_refusal(conn: Any, task_id: str) -> str:
    """Why an interrupted or redeploy-closed attempt cannot be replaced yet, or "" (#1515).

    A replacement runs under a new task id, so nothing would fence it from a call
    the old attempt left unresolved: a live durable lease or coordinator claim
    means the old run may still be executing, and an unsettled external operation
    means its call may still be running or have completed remotely. All of these
    hold the step; uncertainty is never bypassed by starting a fresh attempt.
    """
    now_ms = int(time.time() * 1000)
    if conn.execute("SELECT 1 FROM durable_runs WHERE task_id = ? AND lease_owner != '' "
                    "AND lease_expiry_ms > ? LIMIT 1", (task_id, now_ms)).fetchone() is not None:
        return "lease_live"
    if conn.execute("SELECT 1 FROM platform_coordinator_claims WHERE task_id = ? AND status = 'ACTIVE' "
                    "AND expires_at_ms > ? LIMIT 1", (task_id, now_ms)).fetchone() is not None:
        return "claim_live"
    if _unresolved_external_operations(conn, task_id):
        return "external_operation_unresolved"
    return ""


ABANDONED_HOST_RESTART = "abandoned_host_restart"
_LOCAL_CLI_EXECUTORS = frozenset({"opencode", "codex", "claude_code"})


def _abandoned_local_executions(conn: Any, task: Any) -> list[dict[str, Any]]:
    """Local CLI calls of a restart/redeploy-stopped attempt that no process can still run (#1515, #1597, #1473).

    OpenCode, Codex and Claude Code CLIs all run inside a kill-on-close job object
    (or process group) owned by the host process, so when that host is gone the call
    is over: it has no remote job to finish or poll. Such a call is recognized only
    when every unresolved operation of the attempt is its own ``single-exec-<task id>``
    call, PENDING, with no external id, on a run a later host reconciled after its
    lease expired (``orphan_stale_lease``), and no lease or claim of the attempt is
    live. Any other call (remote, review, unknown state or key) keeps the hold.
    """
    if task.executor_kind not in _LOCAL_CLI_EXECUTORS:
        return []
    is_redeploy = task.status == "FAILED" and task.failure_classification == HOST_VERSION_CHANGED
    is_interrupted = task.status == "INTERRUPTED"
    is_refused_second = (
        task.status == "FAILED"
        and task.failure_classification == "ambiguous_external_operation"
        and (task.failure_detail or "") == REFUSED_SECOND_DISPATCH
    )
    if not (is_redeploy or is_interrupted or is_refused_second):
        return []
    if _stranded_source_refusal(conn, task.id) != "external_operation_unresolved":
        return []
    rows = [dict(row) for row in conn.execute(
        "SELECT o.operation_id, o.operation_key, o.state, o.external_operation_id, r.recovery_classification "
        "FROM durable_external_operations o LEFT JOIN durable_runs r ON r.run_id = o.run_id "
        "WHERE o.task_id = ? AND o.state NOT IN (?, ?) ORDER BY o.created_at, o.operation_id",
        (task.id, *_SETTLED_EXTERNAL_STATES)).fetchall()]
    local = [row for row in rows
             if row["state"] == "PENDING" and row["operation_key"] == f"single-exec-{task.id}"
             and not row["external_operation_id"] and row["recovery_classification"] == "orphan_stale_lease"]
    return local if rows and len(local) == len(rows) else []


def _stranded_source(task: Any) -> bool:
    """An attempt a redeploy or restart stopped mid-run, whose calls may be unresolved."""
    return task.status == "INTERRUPTED" or (task.status == "FAILED"
                                            and task.failure_classification == HOST_VERSION_CHANGED)


def _interrupted_dispatch(store: Any, failed: Any) -> bool:
    """A dispatch refused only because an interrupted run left its call PENDING (#1473).

    The refusal keeps a second executor out of the same worktree. A new task gets
    its own worktree; the interrupted executor is gone (a live one in this process
    is no longer reconciled away, and a restarted host's job object killed its
    children), so moving the plan task on is safe.
    """
    if (failed.status != "FAILED" or failed.failure_classification != "ambiguous_external_operation"
            or (failed.failure_detail or "") != REFUSED_SECOND_DISPATCH):
        return False
    row = store._conn.execute(
        "SELECT recovery_classification FROM durable_runs WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
        (failed.id,)).fetchone()
    return row is not None and row["recovery_classification"] == "orphan_stale_lease"


def _interrupted_preparation(store: Any, failed: Any) -> bool:
    """Workspace preparation that broke before anything was dispatched (#1473).

    A restart while ``git worktree add`` runs leaves an unregistered directory and a
    BLOCKED task. No model ran, so a new task (with a new worktree path) is a plain retry.
    A restart that stopped preparation before dispatch closes the task as FAILED
    ``orphaned_preparation`` (2026-11-17); it retries the same way while nothing of it
    can still be live or unresolved and it never prepared a worktree or accepted a
    checkpoint.
    """
    if failed.status == "FAILED" and failed.failure_classification == ORPHANED_PREPARATION:
        with store._lock:
            return (not _stranded_source_refusal(store._conn, failed.id)
                    and pre_dispatch_interruption(store._conn, failed))
    if (failed.status != "BLOCKED"
            or not (failed.failure_detail or "").startswith("worktree_preparation_failed:")):
        return False
    return store._conn.execute(
        "SELECT 1 FROM durable_external_operations WHERE task_id = ? LIMIT 1", (failed.id,)).fetchone() is None


def _explicit_cleanup_uncertainty(failed: Any) -> bool:
    if failed.failure_classification == "cleanup_unconfirmed":
        return True
    return (failed.failure_classification == "timeout"
            and (failed.failure_detail or "").startswith(_LEGACY_CLEANUP_UNCERTAIN_PREFIX))


def _plan_task_dict(task: "PlannedTask") -> dict[str, Any]:
    payload = asdict(task)
    if not payload["agent_role"]:
        # Keep the legacy role optional; difficulty and kind are always explicit.
        del payload["agent_role"]
    if not task.allowed_paths:
        del payload["allowed_paths"]
    if task.difficulty_signals is None:
        del payload["difficulty_signals"]
    if not task.verifiability:
        del payload["verifiability"]
    if not task.change_risk:
        del payload["change_risk"]
    return payload
DEFAULT_AGENT_ROLE = "coder"


@dataclass(frozen=True)
class GoalPlan:
    goal: GoalRecord
    planner: str
    spec_kit_available: bool
    quota_fit: dict[str, Any] | None = None


def goal_to_dict(goal: GoalRecord, *, links: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    payload = asdict(goal)
    payload["tasks"] = [dict(item) for item in goal.tasks]
    payload["acceptance_criteria"] = list(goal.acceptance_criteria)
    payload["task_links"] = [dict(item) for item in links]
    # Only offer a plain-language summary of the unchanged built-in wording.
    # Keep the stored plan, the user's edits and all execution inputs intact.
    if (goal.status in {"PLANNED", "APPROVED"} and len(goal.tasks) == 1
            and tuple(goal.acceptance_criteria) == GoalService._derive_acceptance(goal.objective)):
        default, = GoalService._derive_tasks(goal, goal.acceptance_criteria)
        if (goal.tasks[0].get("title"), goal.tasks[0].get("instruction")) == (default.title, default.instruction):
            payload["uses_default_plan_text"] = True
    # COMPLETED aggregates execution, not functional or remote acceptance.
    payload["completion_scope"] = "EXECUTION_ONLY"
    payload["remote_acceptance"] = "NOT_OBSERVED"
    if goal.status == "SUPERSEDED":
        payload["stop_reason"] = "source_issue_closed"
    return payload


class GoalService:
    """Owns persisted planning, approval and idempotent task materialization."""

    quota_reset_released: Any | None = None

    def __init__(self, *, store: TaskStore, control_store: PlatformControlStore,
                 roster_resolver: Any | None = None, task_resolver: Any | None = None, quota_forecaster: Any | None = None, max_review_rounds: int = 3,
                 account_status_provider: Any | None = None, binding_account_resolver: Any | None = None,
                 source_issues: GoalSourceIssues | None = None,
                 quota_reset_released: Any | None = None) -> None:
        # (binding, failed_at) -> the account reset after that refusal and has room again.
        self.quota_reset_released = quota_reset_released
        if type(max_review_rounds) is not int or max_review_rounds < 1:
            raise TaskStoreError("invalid_review_round_limit")
        self.max_review_rounds = max_review_rounds
        self.store = store
        self.control_store = control_store
        # role -> (executor_kind, binding_ref); supplied by the trusted host.
        self.roster_resolver = roster_resolver
        self.task_resolver = task_resolver
        self.quota_forecaster = quota_forecaster
        # Seam C (account-aware reroute guard): both are optional. When either is
        # None the guard is a no-op pass-through, so behaviour is unchanged.
        # ``account_status_provider`` yields live ``AccountStatus`` for the pool;
        # ``binding_account_resolver`` maps a candidate ``binding_ref`` to its
        # ``account_ref`` so the guard can judge whether that account is fit.
        self.account_status_provider = account_status_provider
        self.binding_account_resolver = binding_account_resolver
        self.source_issues = source_issues

    def stop_if_source_closed(self, goal_id: str, *, fresh: bool = False) -> bool:
        goal = self.control_store.get_goal(goal_id)
        if goal.status == "SUPERSEDED":
            return True
        if self.source_issues is not None and self.source_issues.closed(goal, fresh=fresh):
            return self.control_store.supersede_closed_issue_goal(goal_id, revision=goal.revision)
        return False

    def require_source_open_for_conflict_push(self, goal_id: str) -> None:
        from .goal_source_issue import source_issue

        goal = self.control_store.get_goal(goal_id)
        if goal.status == "SUPERSEDED":
            raise TaskStoreError("goal_source_issue_closed")
        number = source_issue(goal)
        if number is None:
            return
        state = self.source_issues.observe(goal, number) if self.source_issues is not None else None
        if state == "CLOSED":
            self.control_store.supersede_closed_issue_goal(goal_id, revision=goal.revision)
            raise TaskStoreError("goal_source_issue_closed")
        if state != "OPEN":
            raise TaskStoreError("goal_source_issue_state_unknown")

    def _iter_goals(self, *, start_cursor: str | None = None, fallback_limit: int = 500):
        """Yield ``(goal, cursor_after_goal, page_next_cursor)`` across stored goals."""
        list_page = getattr(self.control_store, "list_goals_page", None)
        if not callable(list_page):
            for goal in self.control_store.list_goals(limit=fallback_limit):
                yield goal, None, None
            return
        cursor = start_cursor
        while True:
            goals, _, next_cursor = list_page(limit=100, cursor=cursor)
            if not goals:
                break
            for idx, goal in enumerate(goals):
                at_store_end = next_cursor is None and idx == len(goals) - 1
                yield goal, None if at_store_end else encode_cursor("goals", goal.created_at, goal.id), next_cursor
            if next_cursor is None:
                break
            cursor = next_cursor

    def active_source_issue_goal(self, repository: str, issue_number: int) -> GoalRecord | None:
        """Return an existing non-terminal Goal for ``(repository, issue_number)``, if any."""
        from .goal_source_issue import source_issue

        for goal, _, _ in self._iter_goals():
            if goal.repository != repository:
                continue
            if goal.status not in {"DRAFT", "PLANNED", "APPROVED", "RUNNING"}:
                continue
            if source_issue(goal) == issue_number:
                return goal
        return None

    def reconcile_closed_source_goals(
        self,
        *,
        limit: int = 100,
        fresh: bool = False,
        stop_event: Any = None,
    ) -> list[str]:
        """Supersede goals whose source GitHub issue is closed across all/inactive windows.

        Uses a progressing page cursor across calls so stores with >100 goals are
        covered without starving older goals, while bounding each pass to ``limit``
        candidate source-issue checks and honoring ``stop_event``. Preserves
        existing attempts, evidence, receipts, and COMPLETE/merged landings
        (delegated to ``control_store.supersede_closed_issue_goal``).
        """
        if self.source_issues is None:
            return []
        from .goal_source_issue import source_issue

        budget = max(1, min(limit, 500))
        cursor = getattr(self, "_closed_source_reconcile_cursor", None)
        superseded: list[str] = []
        examined = 0
        # Historical COMPLETED goals must never be retroactively rewritten when their
        # source issues close (e.g. pre-landing_loop completed runs in stopped windows).
        eligible_states = {"DRAFT", "PLANNED", "APPROVED", "RUNNING", "BLOCKED"}
        last_resume_cursor = cursor
        reached_budget_or_stop = False

        for goal, cursor_after, _ in self._iter_goals(start_cursor=cursor, fallback_limit=budget):
            if stop_event is not None and stop_event.is_set():
                self._closed_source_reconcile_cursor = last_resume_cursor
                reached_budget_or_stop = True
                break
            if goal.status in eligible_states and source_issue(goal) is not None:
                examined += 1
                if self.source_issues.closed(goal, fresh=fresh):
                    if self.control_store.supersede_closed_issue_goal(goal.id, revision=goal.revision):
                        if self.control_store.get_goal(goal.id).status == "SUPERSEDED":
                            superseded.append(goal.id)
            last_resume_cursor = cursor_after
            if examined >= budget:
                self._closed_source_reconcile_cursor = cursor_after
                reached_budget_or_stop = True
                break

        if not reached_budget_or_stop:
            self._closed_source_reconcile_cursor = None
        return superseded

    def _task_route(self, goal: GoalRecord, plan_task: PlannedTask) -> tuple[str, str, str]:
        """(executor_kind, binding_ref, orchestration_mode) for one materialized task."""
        if goal.orchestration_mode != "agent_team":
            return goal.executor_kind, goal.binding_ref, goal.orchestration_mode
        if goal.binding_ref:
            return goal.executor_kind, goal.binding_ref, "single"
        if self.roster_resolver is None:
            raise TaskStoreError("agent_roster_unavailable")
        role = plan_task.agent_role or DEFAULT_AGENT_ROLE
        executor_kind, binding_ref = self.roster_resolver(role)
        if executor_kind not in {"opencode", "codex", "claude_code"} or not binding_ref:
            raise TaskStoreError(f"agent_role_unfilled:{role}")
        # Each role agent runs one task on its own; collaboration is across tasks.
        return executor_kind, binding_ref, "single"

    def create(self, payload: Mapping[str, Any]) -> GoalRecord:
        objective = str(payload.get("objective", "")).strip()
        title = str(payload.get("title", "")).strip() or self._title_from_objective(objective)
        repository = str(payload.get("repository", "dddd2024/reverse-agent")).strip()
        idempotency_key = str(payload.get("idempotency_key", "")).strip()
        if not idempotency_key:
            raise TaskStoreError("goal_idempotency_key_required")
        if payload.get("deduplicate_active_issue"):
            raw_num = payload.get("source_issue_number")
            issue_num = int(raw_num) if type(raw_num) is int and raw_num > 0 else None
            if issue_num is None:
                from .goal_source_issue import source_issue
                probe = GoalRecord(
                    id="", title=title, objective=objective, repository=repository, status="DRAFT",
                    revision=1, spec_markdown="", plan_markdown="", tasks=(), acceptance_criteria=(),
                    artifact_digest="", executor_kind="opencode", orchestration_mode="single",
                    binding_ref="", policy_ref="", window_id="", idempotency_key=idempotency_key,
                    created_at="", updated_at="",
                )
                issue_num = source_issue(probe)
            if issue_num is not None:
                active = self.active_source_issue_goal(repository, issue_num)
                if active is not None:
                    return active
        source = None
        if "continue_from" in payload:
            from .local_drafts import local_source
            if (not isinstance(payload["continue_from"], str) or not payload["continue_from"]
                    or _resolve_orchestration_mode(payload) != "single"
                    or payload.get("executor_kind") not in {"codex", "claude_code"}):
                raise TaskStoreError("local_source_unavailable")
            source = local_source(self.control_store, payload["continue_from"], repository)
        return self.control_store.create_goal(
            local_source=source,
            title=title,
            objective=objective,
            repository=repository,
            idempotency_key=idempotency_key,
            executor_kind=str(payload.get("executor_kind", "opencode")),
            orchestration_mode=_resolve_orchestration_mode(payload),
            binding_ref=str(payload.get("binding_ref", "")),
            policy_ref=str(payload.get("policy_ref", "")),
            window_id=str(payload.get("window_id", "")),
        )

    def plan(
        self,
        goal_id: str,
        *,
        expected_revision: int,
        acceptance_criteria: Sequence[str] = (),
        tasks: Sequence[Mapping[str, Any]] = (),
        expected_artifact_digest: str | None = None,
        can_dispatch: Callable[[], bool] | None = None,
    ) -> GoalPlan:
        if can_dispatch is not None:
            with self.store._lock:
                if self.store._conn.in_transaction:
                    raise TaskStoreError("guarded_planning_transaction_nested")
            if not can_dispatch():
                raise TaskStoreError("research_campaign_dispatch_closed")
        goal = self.control_store.get_goal(goal_id)
        if goal.revision != expected_revision:
            raise TaskStoreError("goal_revision_mismatch")
        if not isinstance(acceptance_criteria, (list, tuple)) or not isinstance(tasks, (list, tuple)):
            raise TaskStoreError("goal_plan_arrays_required")
        reject_sensitive_keys({"acceptance_criteria": list(acceptance_criteria), "tasks": list(tasks)})
        criteria = tuple(self._clean_lines(acceptance_criteria)) or self._derive_acceptance(goal.objective)
        planned = self._normalize_tasks(tasks) if tasks else self._derive_tasks(goal, criteria)
        validate_review_dependency_cycles(planned)
        spec = self._render_spec(goal, criteria)
        fit = self._quota_fit(goal, planned)
        plan = self._render_plan(goal, planned, fit)
        plan_changes = {
            "expected_revision": expected_revision,
            "spec_markdown": spec,
            "plan_markdown": plan,
            "tasks": tuple(_plan_task_dict(item) for item in planned),
            "acceptance_criteria": criteria,
            "expected_artifact_digest": expected_artifact_digest,
        }
        if can_dispatch is None:
            saved = self.control_store.save_goal_plan(goal_id, **plan_changes)
        else:
            # Preparation can take time. Keep authorization and publication
            # together at the writer boundary, including any wait for SQLite.
            with self.store._lock:
                conn = self.store._conn
                if conn.in_transaction:
                    raise TaskStoreError("guarded_planning_transaction_nested")
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if not can_dispatch():
                        raise TaskStoreError("research_campaign_dispatch_closed")
                    saved = self.control_store.save_goal_plan(goal_id, **plan_changes)
                    if not can_dispatch():
                        raise TaskStoreError("research_campaign_dispatch_closed")
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        return GoalPlan(
            goal=saved,
            planner="spec-kit-compatible/deterministic",
            spec_kit_available=shutil.which("specify") is not None,
            quota_fit=fit,
        )

    def approve(self, goal_id: str, *, expected_revision: int, policy_ref: str = "") -> GoalRecord:
        return self.control_store.approve_goal(
            goal_id, expected_revision=expected_revision, policy_ref=policy_ref
        )

    def amend(
        self, goal_id: str, *, expected_revision: int, objective: str,
        repository: str | None = None, executor_kind: str | None = None,
        orchestration_mode: str | None = None, binding_ref: str | None = None,
    ) -> GoalRecord:
        if self.control_store.local_goal_source(goal_id) and (
                (repository is not None and repository != self.control_store.get_goal(goal_id).repository)
                or (orchestration_mode is not None and orchestration_mode != "single")
                or (executor_kind is not None and executor_kind not in {"codex", "claude_code"})):
            raise TaskStoreError("local_source_unavailable")
        return self.control_store.amend_goal(
            goal_id, expected_revision=expected_revision, objective=objective,
            repository=repository, executor_kind=executor_kind,
            orchestration_mode=orchestration_mode, binding_ref=binding_ref,
        )

    def launch(
        self, goal_id: str, *, expected_revision: int, window_id: str,
        can_launch: Callable[[], bool] | None = None,
    ) -> GoalRecord:
        if self.stop_if_source_closed(goal_id, fresh=True):
            raise TaskStoreError("goal_source_issue_closed")
        # Serialize the approved snapshot with all materialization writes, including
        # against configuration updates made through another SQLite connection.
        with self.store._lock:
            self.store._conn.execute("BEGIN IMMEDIATE")
            try:
                if can_launch is not None:
                    if not can_launch():
                        raise TaskStoreError("research_campaign_dispatch_closed")
                    self.control_store._require_research_launch_slot(goal_id)
                goal = self._launch(goal_id, expected_revision=expected_revision, window_id=window_id)
                if can_launch is not None and not can_launch():
                    raise TaskStoreError("research_campaign_dispatch_closed")
                self.store._conn.execute("COMMIT")
                return goal
            except BaseException:
                self.store._conn.execute("ROLLBACK")
                raise

    def rebind(self, goal_id: str, *, window_id: str) -> dict[str, Any]:
        """Explicit Owner rebind of a stranded Goal to a new active window (#1277)."""
        outcome = self.control_store.rebind_goal_to_window(goal_id, window_id=window_id)
        return {**outcome, "goal": self.detail(goal_id)}

    def research_source_base(self, goal: GoalRecord) -> str:
        source = self.control_store.research_goal_source(goal.id)
        if source is None:
            return ""
        if source["repository"] != goal.repository:
            raise TaskStoreError("research_goal_source_conflict")
        commit = source["base_commit"]
        try:
            root = resolve_repository_workspace(goal.repository).repo_dir
            resolved = git_output(root, "rev-parse", "--verify", f"{commit}^{{commit}}")
        except (RepositoryWorkspaceError, TaskStoreError, OSError, subprocess.SubprocessError) as exc:
            raise TaskStoreError("research_goal_source_unavailable") from exc
        if resolved != commit:
            raise TaskStoreError("research_goal_source_unavailable")
        return commit

    def _launch(self, goal_id: str, *, expected_revision: int, window_id: str,
                probe_availability: bool = True, _owner_window_admission: bool = False) -> GoalRecord:
        goal = self.control_store.get_goal(goal_id)
        if goal.revision != expected_revision:
            raise TaskStoreError("goal_not_launchable")
        if goal.status == "RUNNING" and goal.window_id == window_id:
            return goal
        if goal.status != "APPROVED":
            raise TaskStoreError("goal_not_launchable")
        window = self.control_store.get_window(window_id)
        if window.status != "ACTIVE":
            raise TaskStoreError("goal_requires_active_window")
        if goal.repository not in window.repositories:
            raise TaskStoreError("goal_repository_outside_window")
        from .goal_source_issue import source_issue
        issue_num = source_issue(goal)
        if issue_num is not None:
            for existing_goal, _, _ in self._iter_goals():
                if (existing_goal.id == goal.id or existing_goal.repository != goal.repository
                        or existing_goal.status != "RUNNING" or not existing_goal.window_id):
                    continue
                if source_issue(existing_goal) == issue_num:
                    try:
                        if self.control_store.get_window(existing_goal.window_id).status == "ACTIVE":
                            raise TaskStoreError(f"active_source_issue_goal_already_running:{existing_goal.id}")
                    except TaskStoreError as exc:
                        if str(exc).startswith("active_source_issue_goal_already_running:"):
                            raise
        if self.control_store.is_owner_window(window) and not _owner_window_admission:
            # The Owner confirmed this window's Goals by name; nothing else is launched into it.
            raise TaskStoreError("owner_window_goal_not_confirmed")
        planned_tasks = tuple(self._normalize_task(raw, seq=seq) for seq, raw in enumerate(goal.tasks))
        if goal.executor_kind != "deterministic_fixture":
            from .task_prevalidation import prevalidate_task
            pv = prevalidate_task({
                "title": goal.objective,
                "repository": goal.repository,
                "context_need": max((item.context_need for item in planned_tasks), default=0),
            })
            if not pv["ok"]:
                raise TaskStoreError("pre_validation_failed:" + ",".join(pv["reasons"]))
        if self.control_store.is_strict_owner_window(window):
            if (goal.orchestration_mode != "single" or len(planned_tasks) != 1
                    or any(other.id != goal.id for other in self.control_store.list_window_goals(window_id))):
                raise TaskStoreError("strict_window_requires_one_single_task_goal")
        for item in planned_tasks:
            if item.capability not in window.capabilities:
                raise TaskStoreError(f"goal_window_missing_{item.capability}_capability")
            if item.validation_command_id:
                # A standalone check needs the retired delegated policy authority (#1575).
                raise TaskStoreError("unsupported_standalone_validation_command")
        research_base = self.research_source_base(goal)
        routes, decisions = self._route_tasks(goal, planned_tasks, window_id=window_id,
                                              probe_availability=probe_availability)
        if any(kind in {"opencode", "codex", "claude_code"} for kind, _, _ in routes):
            try:
                resolve_repository_workspace(goal.repository)
            except RepositoryWorkspaceError as exc:
                raise TaskStoreError(
                    str(exc)
                )

        from .local_drafts import checked_source
        local = checked_source(self.control_store, goal)
        if local and (not _owner_window_admission or research_base or window.max_tasks != 1 or window.max_retries):
            raise TaskStoreError("local_source_requires_once")
        functional_base = local["base_sha"] if local else research_base
        if not functional_base and (
            any(kind in {"codex", "claude_code"} for kind, _, _ in routes)
            or any(raw.get("validation_checks") for raw in goal.tasks)
            or any((decision or {}).get(_INITIAL_WAIT) for decision in decisions.values())
        ):
            functional_base = repository_base(goal.repository)
        for seq, raw in enumerate(goal.tasks):
            plan_task = self._normalize_task(raw, seq=seq)
            executor_kind, binding_ref, orchestration_mode = routes[seq]
            decision = decisions[seq]
            if (decision or {}).get(_INITIAL_WAIT):
                if re.fullmatch(r"[0-9a-f]{40}", functional_base):
                    decision[_INITIAL_WAIT] = {**decision[_INITIAL_WAIT], "base_commit": functional_base,
                        "goal_id": goal.id, "goal_revision": goal.revision,
                        "goal_artifact_digest": goal.artifact_digest, "plan_task_id": plan_task.id}
                else:
                    decision.pop(_INITIAL_WAIT)
            pinned_branch = research_base or executor_kind in {"codex", "claude_code"} or (decision or {}).get(_INITIAL_WAIT)
            task = self.store.create_task(
                title=self._execution_title(goal, plan_task),
                repository=goal.repository,
                executor_kind=executor_kind,
                binding_ref=binding_ref,
                branch=functional_base if pinned_branch else "",
                permission_profile="AUTONOMOUS_WINDOW",
                policy_ref=window.policy_id,
                idempotency_key=f"goal:{goal.id}:r{goal.revision}:{plan_task.id}",
                orchestration_mode=orchestration_mode,
            )
            if decisions[seq] is not None:
                if not decisions[seq].get("binding_ref"):
                    if decision.get(_INITIAL_WAIT):
                        decision[_INITIAL_WAIT]["task_id"] = task.id
                        decision[_INITIAL_WAIT]["execution_id"] = task.execution_id
                    self.store.block_model_selection(task.id, decision=decisions[seq])
                else:
                    self._record_model_selection(task, decisions[seq])
            if local:
                self.store._bind_artifact_evidence(task.id, category="LocalStart", label=task.execution_id,
                                                   document=local)
            freeze_contract(self.store, task, goal=goal, plan_task=plan_task, base_commit=functional_base)
            freeze_required_artifacts(self.store, task, goal=goal, plan_task=plan_task)
            freeze_handoff_contract(self.store, task, goal=goal, plan_task=plan_task, base_commit=functional_base)
            try:
                self.control_store.link_goal_task(
                    goal.id,
                    goal_revision=goal.revision,
                    plan_task_id=plan_task.id,
                    task_id=task.id,
                    dependencies=plan_task.dependencies,
                    seq=seq,
                )
            except Exception as exc:
                if "UNIQUE constraint failed" not in str(exc):
                    raise
        current = self.control_store.get_goal(goal_id)
        if current.status == "RUNNING" and current.window_id == window_id:
            return current
        running = self.control_store.mark_goal_running(goal.id, revision=goal.revision, window_id=window_id)
        if any(decision is not None and not decision.get("binding_ref") for decision in decisions.values()):
            return self.control_store.refresh_goal_status(goal.id)
        return running

    def _initial_contracts_match(self, task: Any, goal: Any, plan: PlannedTask,
                                 planned: Mapping[str, PlannedTask], base: str) -> bool:
        """Validate existing frozen proof against the approved plan; never create it."""
        try:
            functional, handoff, required = load_contract(task), load_handoff_contract(task), load_required_artifacts(task)
            checks = list(normalize_checks(plan.validation_checks))
            export = any(item.artifact_input == {"plan_task_id": plan.id} for item in planned.values())
            if (task.repository != goal.repository or bool(checks) != (functional is not None)
                    or (plan.artifact_input is not None or export) != (handoff is not None)
                    or bool(plan.required_artifacts) != (required is not None)):
                return False
            if functional and (functional["checks"] != checks
                    or functional["requires_implementation"] != (plan.capability == "execute_task")):
                return False
            if handoff and (handoff["version"] != 2 or handoff["artifact_input"] != plan.artifact_input
                    or handoff["export_required"] != export or handoff["capability"] != plan.capability
                    or handoff["kind"] != plan.kind or handoff["agent_role"] != plan.agent_role):
                return False
            identity = {"task_id": task.id, "goal_id": goal.id, "goal_revision": goal.revision,
                        "goal_artifact_digest": goal.artifact_digest, "plan_task_id": plan.id}
            for contract in (functional, handoff):
                if contract and (contract["base_commit"] != base
                        or any(contract.get(key) != value for key, value in identity.items())):
                    return False
            return not required or (required["task_id"] == task.id and required["goal_id"] == goal.id
                and required["goal_revision"] == goal.revision
                and required["files"] == list(normalize_required_artifacts(plan.required_artifacts)))
        except (KeyError, TypeError, ValueError, TaskStoreError):
            return False

    def _initial_selection_state(self, task: Any, goal: Any, plan: PlannedTask,
                                 planned: Mapping[str, PlannedTask]) -> tuple[dict, str] | None:
        """Prove a marked initial task never entered execution; caller holds store lock."""
        if (plan.validation_command_id or task.status != "BLOCKED" or _INITIAL_WAIT not in task.failure_detail
                or task.binding_ref or task.workspace or task.model_profile_ref
                or task.validation_command_id or task.validation_exit_code is not None or task.validation_output_digest
                or task.repository != goal.repository
                or task.permission_profile != "AUTONOMOUS_WINDOW"
                or self.store._has_execution_history_locked(task.id)):
            return None
        for table in ("task_usage_observations", "platform_usage_charges", "durable_external_operations",
                      "task_changed_files", "platform_quota_admissions"):
            if self.store._conn.execute(f"SELECT 1 FROM {table} WHERE task_id=? LIMIT 1", (task.id,)).fetchone():
                return None
        if self.store._conn.execute("SELECT 1 FROM task_events WHERE task_id=? "
                "AND type NOT IN ('DISCOVERED','MODEL_SELECTION_FAILED') LIMIT 1", (task.id,)).fetchone():
            return None
        if any(ref.get("status") != "APPROVED" for ref in task.evidence_refs):
            return None
        event = self.store._conn.execute("SELECT id,metadata FROM task_events WHERE task_id=? "
            "AND type='MODEL_SELECTION_FAILED' ORDER BY seq DESC LIMIT 1", (task.id,)).fetchone()
        try:
            decision = json.loads(task.failure_detail)
            marker = decision[_INITIAL_WAIT]
            if event is None or json.loads(event["metadata"]) != decision or not isinstance(marker, dict):
                return None
            if task.failure_classification != decision.get("reason"):
                return None
            identity = {"task_id": task.id, "execution_id": task.execution_id, "goal_id": goal.id, "goal_revision": goal.revision,
                        "goal_artifact_digest": goal.artifact_digest, "plan_task_id": plan.id}
            if (type(marker.get("version")) is not int or marker["version"] != 1
                    or type(marker.get("goal_revision")) is not int
                    or any(marker.get(key) != value for key, value in identity.items())
                    or marker.get("kind") not in {"resource", "author"}
                    or type(marker.get("retry_at")) not in (int, float) or not math.isfinite(marker["retry_at"])
                    or marker.get("base_commit") != task.branch or not re.fullmatch(r"[0-9a-f]{40}", task.branch)):
                return None
            if marker["kind"] == "author":
                ancestry = self._review_ancestry(plan, planned)
                if (not ancestry or marker.get("author_plan_ids") != list(ancestry)
                        or decision.get("reason") != "review_not_independent"):
                    return None
            elif (decision.get("temporary_resource_blocked") is not True
                    or decision.get("reason") not in {"no_runnable_model", "pinned_model_unavailable", "review_not_independent"}):
                return None
            if not self._initial_contracts_match(task, goal, plan, planned, task.branch):
                return None
            return marker, event["id"]
        except (KeyError, TypeError, ValueError, TaskStoreError):
            return None

    def _initial_window_live(self, goal: Any, window_id: str) -> bool:
        with self.store._lock:
            window = self.control_store.get_window(window_id)
            active = self.store._conn.execute("SELECT id FROM platform_autonomous_windows WHERE id=? AND status='ACTIVE' "
                "AND julianday(starts_at)<=julianday('now') AND ((confirmation_mode='OWNER_WINDOW' AND expires_at='') OR julianday(expires_at)>julianday('now'))",
                (window_id,)).fetchone()
            return bool(active and goal.window_id == window_id
                and goal.status in {"RUNNING", "BLOCKED"} and goal.repository in window.repositories
                and (window.continuous or window.tasks_started < window.max_tasks))

    def _commit_initial_selection(self, goal: Any, plan: PlannedTask, task_id: str, event_id: str,
                                  decision: Mapping[str, Any], authors: Mapping[str, Any], autonomy: Any) -> bool:
        """CAS task, selection evidence and goal aggregation under one write transaction."""
        with self.store._lock:
            self.store._conn.execute("BEGIN IMMEDIATE")
            try:
                current = self.control_store.get_goal(goal.id)
                task = self.store.get_task(task_id)
                links = self.control_store.list_goal_tasks(goal.id)
                planned = {item.id: item for item in
                           (self._normalize_task(raw, seq=i) for i, raw in enumerate(current.tasks))}
                state = self._initial_selection_state(task, current, plan, planned)
                if (current.revision != goal.revision or current.artifact_digest != goal.artifact_digest
                        or not self._initial_window_live(current, goal.window_id)
                        or not any(row["task_id"] == task_id and row["plan_task_id"] == plan.id
                                   and int(row["goal_revision"]) == current.revision for row in links)
                        or state is None or state[1] != event_id
                        or self._review_authors(plan, current, planned, require_frozen=True) != authors):
                    self.store._conn.execute("ROLLBACK")
                    return False
                window = self.control_store.get_window(goal.window_id)
                if task.policy_ref != window.policy_id or plan.capability not in window.capabilities:
                    self.store._conn.execute("ROLLBACK")
                    return False
                selected = bool(decision.get("binding_ref"))
                metadata = dict(decision)
                metadata.pop(_INITIAL_WAIT, None)
                if selected:
                    self.store._update_task_fields(task_id, {"status": "QUEUED",
                        "binding_ref": decision["binding_ref"], "executor_kind": decision["executor_kind"],
                        "failure_classification": "", "failure_detail": ""})
                    allowed = autonomy.authorize(window_id=goal.window_id, operation="execute_task",
                        repository=goal.repository, subject_id=task_id,
                        input_payload={"source": "initial_model_selection_recovery"})
                    if not allowed:
                        self.store._update_task_fields(task_id, {"status": "BLOCKED", "binding_ref": "",
                            "executor_kind": task.executor_kind})
                        metadata = {"reason": "initial_selection_authority_denied"}
                        selected = False
                else:
                    wait = _initial_resource_wait(metadata)
                    if wait:
                        metadata[_INITIAL_WAIT] = {**state[0], **wait}
                if not self._initial_window_live(current, goal.window_id):
                    self.store._conn.execute("ROLLBACK")
                    return False
                if selected:
                    metadata["selection_origin"] = "initial_resource_recovery"
                    self.store._append_event(task_id=task_id, event_type="MODEL_SELECTED", title="Initial model selected",
                        description=f"{decision['binding_ref']}: initial resource recovery", metadata=metadata)
                else:
                    self.store._update_task_fields(task_id, {"failure_classification": str(metadata["reason"]),
                        "failure_detail": json.dumps(metadata)})
                    self.store._append_event(task_id=task_id, event_type="MODEL_SELECTION_FAILED",
                        title="Initial model selection deferred", description=str(metadata["reason"]), metadata=metadata)
                self.control_store.refresh_goal_status(goal.id)
                self.store._conn.execute("COMMIT")
                return selected
            except BaseException:
                self.store._conn.execute("ROLLBACK")
                raise

    def reconsider_initial_models(self, window_id: str, *, autonomy: Any, limit: int = 25) -> tuple[str, ...]:
        """Reconsider only marked, never-dispatched initial waits in the existing window."""
        if (os.environ.get("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED") != "1" or self.task_resolver is None
                or getattr(autonomy, "control_store", None) is not self.control_store):
            return ()
        selected, checked = [], 0
        for goal in self.control_store.list_window_goals(window_id):
            if checked >= limit:
                break
            if (goal.orchestration_mode != "agent_team" or goal.status not in {"RUNNING", "BLOCKED"}
                    or not self._initial_window_live(goal, window_id)):
                continue
            planned = {item.id: item for item in
                       (self._normalize_task(raw, seq=i) for i, raw in enumerate(goal.tasks))}
            links = {row["plan_task_id"]: row["task_id"] for row in self.control_store.list_goal_tasks(goal.id)
                     if int(row["goal_revision"]) == goal.revision}
            visited = set()
            def reconsider(plan_id):
                nonlocal checked
                if plan_id in visited or plan_id not in links or checked >= limit:
                    return
                visited.add(plan_id)
                plan = planned[plan_id]
                task_id = links[plan_id]
                with self.store._lock:
                    state = self._initial_selection_state(self.store.get_task(task_id), goal, plan, planned)
                if state is None:
                    return
                if state[0]["kind"] == "author":
                    for source in self._review_ancestry(plan, planned):
                        reconsider(source)
                elif state[0]["retry_at"] > time.time():
                    return
                if checked >= limit:
                    return
                try:
                    with self.store._lock:
                        authors = self._review_authors(plan, goal, planned, require_frozen=True)
                except TaskStoreError:
                    return  # no author identity is guessed from an unbound source
                checked += 1
                try:
                    arguments = {key: value for key, value in authors.items() if key != "_initial_author_snapshot"}
                    decision = self._resolve_with_review(plan, goal=goal, probe_availability=False, **arguments)
                    if (not isinstance(decision, Mapping)
                            or decision.get("executor_kind") not in {"opencode", "codex", "claude_code"}
                            or any(not isinstance(decision.get(key), str) or not decision[key]
                                   or decision[key] != decision[key].strip() for key in ("binding_ref", "model_id", "reason"))):
                        decision = {"reason": "initial_selection_route_invalid"}
                except TaskStoreError as exc:
                    code = str(exc)
                    detail = getattr(exc, "decision", {})
                    decision = dict(detail) if isinstance(detail, Mapping) else {}
                    if code not in {"no_runnable_model", "pinned_model_unavailable", "review_not_independent", "no_willing_model"}:
                        decision = {"reason": "initial_selection_resolver_error", "error_type": type(exc).__name__}
                    else:
                        decision["reason"] = code
                    decision.pop("binding_ref", None)
                    decision.pop(_INITIAL_WAIT, None)
                except Exception as exc:
                    decision = {"reason": "initial_selection_resolver_error", "error_type": type(exc).__name__}
                if self._commit_initial_selection(goal, plan, task_id, state[1], decision, authors, autonomy):
                    selected.append(task_id)
            for plan_id in planned:
                reconsider(plan_id)
        return tuple(selected)

    def _route_tasks(self, goal: GoalRecord, planned_tasks: Sequence[PlannedTask], *, window_id: str,
                     probe_availability: bool = True) -> tuple[list[tuple[str, str, str]], dict[int, Any]]:
        """Route every planned task the way launch does, creating nothing.

        Returns ``(executor_kind, binding_ref, orchestration_mode)`` per task and the
        resolver decision per task (``None`` when the Goal is not routed). A task the
        resolver could not place gets an empty binding and its decision says why.
        Shared by launch and the Owner window preview so the two cannot drift.
        """
        # Resolve every task before creating any. Artifact authors are resolved first
        # so review independence also holds for plans saved in any order.
        decisions: dict[int, Any] = {}
        resolved: dict[int, tuple[str, str, str]] = {}
        indices = {item.id: i for i, item in enumerate(planned_tasks)}

        def resolve(seq: int) -> tuple[str, str, str]:
            if seq in resolved:
                return resolved[seq]
            item = planned_tasks[seq]
            if goal.orchestration_mode == "agent_team" and self.task_resolver is not None:
                pending_authors = ()
                try:
                    ancestry = self._review_ancestry(item, {t.id: t for t in planned_tasks})
                    author_bindings = tuple(resolve(indices[source])[1] for source in ancestry)
                    if ancestry and not all(author_bindings):
                        missing = [source for source, binding in zip(ancestry, author_bindings) if not binding]
                        if (os.environ.get("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED") == "1"
                                and all((decisions[indices[source]] or {}).get(_INITIAL_WAIT) for source in missing)):
                            pending_authors = ancestry
                        raise TaskStoreError("review_not_independent")
                    # Preserve the chosen identity even if binding configuration
                    # changes while resolving the rest of the plan.
                    author_models = tuple(decisions[indices[source]].get("model_id", "") for source in ancestry)
                    args = {"author_models": tuple(m for m in author_models if m),
                            "author_bindings": tuple(binding for binding, model in zip(author_bindings, author_models)
                                                     if not model)} if ancestry else {}
                    probe = {} if probe_availability else {"probe_availability": False}
                    def outlook_authors(review: PlannedTask) -> dict[str, Any]:
                        sources = [source for source in self._review_ancestry(
                            review, {t.id: t for t in planned_tasks}) if source != item.id]
                        routes = [resolve(indices[source]) for source in sources]
                        if any(not route[1] for route in routes):
                            raise TaskStoreError("review_not_independent")
                        return {"author_models": tuple(decisions[indices[source]].get("model_id", "")
                                                       for source in sources),
                                "author_bindings": tuple(route[1] for route in routes),
                                "author_executors": tuple(route[0] for route in routes)}
                    decision = dict(self._resolve_with_review(item, goal=replace(goal, window_id=window_id),
                                    _outlook_authors=outlook_authors, **args, **probe))
                    decision.pop(_INITIAL_WAIT, None)
                except TaskStoreError as exc:
                    if str(exc) not in {"no_willing_model", "no_runnable_model", "pinned_model_unavailable", "review_not_independent"}:
                        raise
                    decision = dict(getattr(exc, "decision", {"reason": str(exc)}))
                    decision.pop("binding_ref", None)
                    decision.pop(_INITIAL_WAIT, None)
                    wait = ({"version": 1, "kind": "author", "author_plan_ids": list(pending_authors),
                             "retry_at": time.time() + INITIAL_MODEL_RECHECK_SECONDS} if pending_authors
                            else _initial_resource_wait(decision))
                    if item.validation_command_id:
                        wait = None  # a fixed host checker is not model-selection work
                    if wait:
                        decision[_INITIAL_WAIT] = wait
                    decisions[seq] = decision
                    resolved[seq] = ("opencode", "", "single")
                    return resolved[seq]
                resolved[seq] = (decision["executor_kind"], decision["binding_ref"], "single")
                decisions[seq] = decision
            else:
                resolved[seq] = self._task_route(goal, item)
                decisions[seq] = None
            return resolved[seq]

        return [resolve(seq) for seq in range(len(planned_tasks))], decisions

    def _resolve_with_review(self, plan_task: PlannedTask, *, goal: Any,
                             _outlook_authors: Any = None, **kwargs: Any) -> dict[str, Any]:
        planned = tuple(self._normalize_task(raw, seq=seq) for seq, raw in enumerate(goal.tasks))
        reviews = tuple(item for item in planned
                        if item.artifact_input and item.artifact_input.get("plan_task_id") == plan_task.id
                        and (item.kind == "review" or item.agent_role == "reviewer"))
        if not reviews:
            return self.task_resolver(plan_task, goal=goal, **kwargs)

        def outlook(candidate: Mapping[str, Any]) -> dict[str, Any]:
            states = []
            for review in reviews:
                try:
                    authors = (_outlook_authors(review) if _outlook_authors else
                               self._review_authors(review, goal, {item.id: item for item in planned}))
                except TaskStoreError:
                    return {"state": "none"}
                authors = {key: tuple(value) for key, value in authors.items()}
                authors["author_models"] = (*authors.get("author_models", ()), candidate["model_id"])
                if not candidate.get("model_id"):
                    authors["author_bindings"] = (*authors.get("author_bindings", ()), candidate["binding_id"])
                authors["author_executors"] = (*authors.get("author_executors", ()), candidate["executor_id"])
                params = inspect.signature(self.task_resolver).parameters
                has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
                call_kwargs: dict[str, Any] = {}
                if has_varkw or "probe_availability" in params:
                    call_kwargs["probe_availability"] = False
                for key, value in authors.items():
                    if has_varkw or key in params:
                        call_kwargs[key] = value
                try:
                    selected = self.task_resolver(review, goal=goal, **call_kwargs)
                except TaskStoreError as exc:
                    selected = getattr(exc, "decision", {})
                if selected.get("review_availability"):
                    states.append(selected["review_availability"])
                    continue
                admission = selected.get("quota_admission") or {}
                held = admission.get("decision") == "quota_wait"
                ready = (selected.get("binding_ref") and not held
                         and (selected.get("score_breakdown") or {}).get("availability_rank", 0) == 0
                         and (selected.get("liveness") or {}).get("rank", 0) == 0)
                from .model_router import _parse_reset_ts

                waits = [admission.get("until")] if held else []
                if not selected.get("binding_ref"):
                    for row in selected.get("excluded_candidates", ()):
                        if row.get("filter") in {"quota_capacity", "quota_exhausted", "weekly_pace"}:
                            waits.append(
                                row["retry_at"]
                                if row.get("retry_at") is not None
                                else (row.get("quota_admission") or {}).get("until")
                            )
                state = "ready" if ready else "held" if waits else "none"
                untils = [ts for ts in (_parse_reset_ts(value) for value in waits) if ts is not None]
                states.append({"state": state, **({"until": min(untils)} if untils else {})})
            if all(row["state"] == "ready" for row in states):
                return {"state": "ready"}
            if all(row["state"] in {"ready", "held"} for row in states):
                from .model_router import _parse_reset_ts

                waits = [
                    ts for ts in (_parse_reset_ts(row.get("until")) for row in states if "until" in row)
                    if ts is not None
                ]
                return {"state": "held", **({"until": max(waits)} if waits else {})}
            return {"state": "none"}

        if "review_outlook" in inspect.signature(self.task_resolver).parameters:
            return self.task_resolver(plan_task, goal=goal, review_outlook=outlook, **kwargs)
        return self.task_resolver(plan_task, goal=goal, **kwargs)

    @staticmethod
    def _review_ancestry(task: PlannedTask, planned: Mapping[str, PlannedTask]) -> tuple[str, ...]:
        if not task.artifact_input or not (task.kind == "review" or task.agent_role == "reviewer"):
            return ()
        visited: set[str] = set()
        active: set[str] = set()
        def visit(task_id: str) -> None:
            if task_id in active or task_id not in planned:
                raise TaskStoreError("review_not_independent")
            if task_id in visited:
                return
            active.add(task_id)
            for dependency in planned[task_id].dependencies:
                visit(dependency)
            active.remove(task_id)
            visited.add(task_id)
        visit(task.artifact_input["plan_task_id"])
        return tuple(sorted(visited))

    def reroute_quota_held(self, goal_id: str) -> tuple[dict[str, Any], ...]:
        """Coordinator entry for quota holds; requires the original goal window."""
        if self.stop_if_source_closed(goal_id):
            return ()
        goal = self.control_store.get_goal(goal_id)
        if goal.orchestration_mode != "agent_team" or not goal.window_id or self.task_resolver is None:
            return ()
        window = self.control_store.get_window(goal.window_id)
        if window.status != "ACTIVE" or not self.store._conn.execute(
                "SELECT 1 FROM platform_autonomous_windows WHERE id = ? AND julianday(starts_at) <= julianday('now') "
                "AND ((confirmation_mode='OWNER_WINDOW' AND expires_at='') OR julianday(expires_at)>julianday('now'))", (window.id,)).fetchone():
            return ()
        planned = {item.id: item for item in (self._normalize_task(raw, seq=seq) for seq, raw in enumerate(goal.tasks))}
        return tuple(self._reroute_quota_held(goal, planned) + self._rebind_author_conflicted_reviews(goal, planned))

    @property
    def _stall_routes_checked(self) -> dict[str, str]:
        """Stalled attempts already looked at during their backoff: task id -> goal id."""
        return self.__dict__.setdefault("_stall_routes_checked_map", {})

    @property
    def _backoff_deadlines(self) -> dict[str, float]:
        """Seconds until the earliest active step backoff on a goal expires: goal id -> delay."""
        return self.__dict__.setdefault("_backoff_deadlines_map", {})

    def next_backoff_delay(self, goal_id: str) -> float | None:
        """Seconds until the earliest active step backoff on ``goal_id`` expires, or None."""
        return self._backoff_deadlines.get(goal_id)

    def _prune_stall_routes(self, goal_id: str) -> None:
        """Forget this goal's stalled attempts that are no longer its failed current links.

        The service lives as long as the host; an attempt leaves the map as soon as
        its step moves on, and the map never holds more than a bounded number of ids.
        """
        checked = self._stall_routes_checked
        if not checked:
            return
        current = {link["task_id"] for link in self.control_store.list_goal_tasks(goal_id)
                   if link["status"] == "FAILED"}
        for task_id in [t for t, g in checked.items() if g == goal_id and t not in current]:
            del checked[task_id]
        while len(checked) > STALL_ROUTES_CHECKED_LIMIT:
            del checked[next(iter(checked))]  # oldest first; forgetting only means one more look

    def _stalled_step_bindings(self, plan_task_id: str, history: Sequence[Mapping[str, Any]]) -> tuple[list[str], list[Any]]:
        """Bindings this plan step's earlier attempts stalled on, and those attempts.

        One fact for every reroute path: a step never moves back onto a binding it
        already stalled on while another route qualifies (#1596, #1533).
        """
        from .quota_guard import LIVENESS_STALL_CLASSES, is_stall_outcome
        stalled: list[str] = []
        attempts: list[Any] = []
        for row in history:
            if row["plan_task_id"] != plan_task_id or not row.get("from_task_id"):
                continue
            try:
                attempt = self.store.get_task(row["from_task_id"])
            except TaskStoreError:
                continue
            attempts.append(attempt)
            if ((attempt.failure_classification in LIVENESS_STALL_CLASSES
                 or is_stall_outcome(attempt.failure_classification, kind="review")
                 or _attempt_failure_cause(attempt) == UPSTREAM_CONNECTION)
                    and attempt.binding_ref not in stalled):
                stalled.append(attempt.binding_ref)
        return stalled, attempts

    @staticmethod
    def _no_change_step_bindings(plan_task_id: str, revision: int, history: Sequence[Mapping[str, Any]],
                                 attempts: Sequence[Any]) -> tuple[str, ...]:
        """Prefer other bindings after an unchanged output for the current input."""
        current = [row for row in history if row["plan_task_id"] == plan_task_id and row["goal_revision"] == revision]
        # Review repair and refresh supply new input to the step.
        boundary = max((row["step"] for row in current if row["reason"].startswith(REVIEW_LOOP_REASONS)), default=0)
        sources = {row["from_task_id"] for row in current if row["step"] > boundary}
        return tuple(dict.fromkeys(
            attempt.binding_ref for attempt in attempts
            if attempt.id in sources and attempt.binding_ref and attempt.failure_classification == "deterministic_validation_failure"
            and attempt.failure_detail in {"functional_implementation_missing", "artifact_consumer_implementation_missing"}
        ))

    def _prior_failed_review_bindings(self, plan_task: PlannedTask, goal_revision: int,
                                      history: Sequence[Mapping[str, Any]]) -> list[str]:
        """Prior failed reviewer bindings for this step in the current goal revision (#1937)."""
        from .artifact_handoff import _review_identity
        if not _review_identity(plan_task.kind, getattr(plan_task, "agent_role", "")):
            return []
        refs: list[str] = []
        for row in history:
            if (row["plan_task_id"] != plan_task.id
                    or int(row.get("goal_revision", goal_revision)) != goal_revision
                    or not row.get("from_task_id")):
                continue
            try:
                attempt = self.store.get_task(row["from_task_id"])
            except TaskStoreError:
                continue
            if attempt.binding_ref and attempt.binding_ref not in refs:
                refs.append(attempt.binding_ref)
        return refs

    def _stall_reroute(self, plan_task: PlannedTask, goal: Any, planned: Mapping[str, PlannedTask],
                       failed: Any, history: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any] | None, str]:
        """Another eligible binding for a stalled step, or None with the reason (#1596).

        Every binding this step stalled on is avoided; the router still prefers a
        different upstream account, and offers a stalled or cooling binding only as
        its last resort, which counts as no alternative.
        """
        if self.task_resolver is None:
            return None, "no_router"
        stalled, earlier = self._stalled_step_bindings(plan_task.id, history)
        avoided = [failed.binding_ref] + [ref for ref in stalled if ref != failed.binding_ref]
        no_change = [ref for ref in self._no_change_step_bindings(plan_task.id, goal.revision, history, earlier)
                     if ref not in avoided]
        prior_review = [ref for ref in self._prior_failed_review_bindings(plan_task, goal.revision, history)
                        if ref not in avoided and ref not in no_change]
        soft_avoid = [*no_change, *prior_review]
        # Exclude softly avoided non-stall unavailable reviewer attempts from the recorded
        # tier floor so a prior tier-5 MODEL_UNAVAILABLE does not block a fresh qualifying tier (#1937).
        prior_review_set = set(prior_review)
        floor_attempts = [failed] + [
            attempt for attempt in earlier
            if not (attempt.binding_ref in prior_review_set
                    and (attempt.failure_classification or "").split(":", 1)[0] == "MODEL_UNAVAILABLE")
        ]
        # The floor is the strongest tier this step was routed at: a stall never undoes an
        # escalation or moves the retained tree to a weaker model (#1596 review).
        tiers = [event.metadata.get("tier") for attempt in floor_attempts for event in self.store.get_events(attempt.id)
                 if event.type == "MODEL_SELECTED" and event.metadata.get("binding_ref") == attempt.binding_ref]
        tiers = [tier for tier in tiers if type(tier) is int and 1 <= tier <= 5]
        floor = max(tiers) if tiers else None
        try:
            review_args = self._review_authors(plan_task, goal, planned)
            floor_args = {"stall_floor_bindings": tuple(avoided)} if soft_avoid else {}
            decision = self._resolve_with_review(plan_task, goal=goal, avoid_bindings=tuple(avoided + soft_avoid),
                                                 stall_tier=floor, **review_args, **floor_args)
            if soft_avoid and (decision.get("liveness") or {}).get("fallback"):
                # Restore the original stall preference when soft avoidance left
                # only fallback candidates. This pass cannot trigger a probe.
                decision = self._resolve_with_review(plan_task, goal=goal, avoid_bindings=tuple(avoided),
                                                     stall_tier=floor, probe_availability=False, **review_args)
        except TaskStoreError as exc:
            return None, f"selection_failed:{exc}"
        if not decision.get("binding_ref") or decision["binding_ref"] in avoided:
            return None, "no_eligible_binding"
        tier = decision.get("tier")
        if floor is not None and type(tier) is int and tier < floor:
            # The router offers the strongest tier present when none reaches the floor
            # (e.g. the stalled binding itself became unavailable): never a weaker model.
            return None, "below_stall_tier"
        if (decision.get("liveness") or {}).get("fallback"):
            # Only bindings cooling down after their own stalls are left: another
            # stalling binding is no better than the one the retained tree came from.
            return None, "only_cooling_bindings"
        return decision, STALL_REROUTED

    def _reroute_quota_held(self, goal: Any, planned: Mapping[str, PlannedTask]) -> list[dict[str, Any]]:
        """Place a never-started task on a different model that meets its plan requirements.

        A pre-dispatch quota hold supplies no evidence of a capability failure.
        Each task can move once, so holds on both models cannot make it flap.
        """
        research_base = self.research_source_base(goal)
        moved = []
        history = None
        for link in self.control_store.list_goal_tasks(goal.id):
            if link["status"] != "QUEUED" or int(link["goal_revision"]) != goal.revision:
                continue
            plan_task = planned.get(link["plan_task_id"])
            if plan_task is None or plan_task.validation_command_id:
                continue
            hold = self.control_store.quota_hold(link["task_id"])
            if hold is None:
                continue
            task = self.store.get_task(link["task_id"])
            if self._review_intent_hold(task, plan_task):
                continue
            events = self.store.get_events(task.id)
            if any(event.type == "MODEL_SELECTED" and event.metadata.get("reroute_reason") == "quota_hold"
                   for event in events):
                continue
            selected = next((event.metadata for event in reversed(events) if event.type == "MODEL_SELECTED"
                             and event.metadata.get("binding_ref") == task.binding_ref), {})
            if not selected:
                continue
            held_tier = selected.get("tier")
            if history is None:
                history = self._escalations(goal.id)
            stalled = [
                ref for ref in dict.fromkeys([
                    *self._stalled_step_bindings(plan_task.id, history)[0],
                    *self._prior_failed_review_bindings(plan_task, goal.revision, history),
                ])
                if ref != task.binding_ref
            ]
            # Avoid the step's stalled bindings with the task's own floor: stall-tier rules stay with stall retries.
            avoid = {"avoid_bindings": tuple(stalled), "stall_tier": plan_task.difficulty} if stalled else {}
            try:
                decision = self._resolve_with_review(plan_task, goal=goal, quota_held_binding=task.binding_ref,
                                              quota_preferred_tier=held_tier if type(held_tier) is int else 0,
                                              probe_availability=False, **avoid,
                                              **self._review_authors(plan_task, goal, planned))
            except TaskStoreError:
                continue
            if decision.get("binding_ref") in stalled:
                continue  # only routes this step already stalled on: keep waiting for the held one
            from .model_router import model_identity, store_groups
            groups = store_groups(self.store)
            same_model = bool(selected.get("model_id")) and model_identity(
                str(decision.get("model_id") or ""), groups) == model_identity(str(selected["model_id"]), groups)
            if (decision.get("binding_ref") in {"", task.binding_ref} or same_model
                    or (decision.get("liveness") or {}).get("fallback")
                    or type(decision.get("tier")) is not int or decision["tier"] < plan_task.difficulty):
                continue  # another binding of the held model is not a different model
            native = decision["executor_kind"] in {"codex", "claude_code"}
            try:
                base = self._approved_base(task)
            except TaskStoreError:
                continue
            if native and not base:
                continue  # native executors need an exact launch base; without one, keep waiting
            # Seam C: account-aware reroute guard. The brain may already have
            # flagged the candidate account as EXHAUSTED/ABNORMAL; rerouting the
            # held task onto it would defeat the fault-tolerance purpose. When the
            # guard says "skip" we leave the task waiting (preserving stability)
            # instead of sending it to a bad account.
            skip, candidate_account = _reroute_guard_skip(self, decision)
            if skip:
                self.store.add_event(
                    task.id, event_type="MODEL_SELECTED", title="Model selection skipped",
                    description=f"{decision.get('binding_ref')}: reroute_guard_skip (unfit account)",
                    metadata={"reroute_reason": None, "guard": "account_health",
                              "account_ref": candidate_account, "health": "UNFIT"})
                continue
            if not self.control_store.reroute_held_task(
                    task.id, expected_binding=task.binding_ref, binding_ref=decision["binding_ref"],
                    executor_kind=decision["executor_kind"], branch=base if research_base or native else "",
                    selection=dict(decision, reroute_reason="quota_hold", from_binding=task.binding_ref,
                                   held_tier=held_tier, required_tier=plan_task.difficulty, hold=hold)):
                continue
            moved.append({"plan_task_id": plan_task.id, "task_id": task.id, "reason": "quota_hold_reroute",
                          "from_binding": task.binding_ref, "to_binding": decision["binding_ref"]})
        return moved

    def _rebind_author_conflicted_reviews(self, goal: Any, planned: Mapping[str, PlannedTask]) -> list[dict[str, Any]]:
        """Re-select a never-started review whose model has since become one of its authors.

        A review is placed when the Goal launches, before its authors run. A later quota
        reroute, stall reroute or escalation may move an author onto that same model; the
        review would then be refused at dispatch as not independent and wait for an Owner
        retry. Any author change converges here, so no reroute path needs its own rule.
        """
        from .model_router import model_identity, store_groups
        research_base = self.research_source_base(goal)
        moved = []
        groups = None
        for link in self.control_store.list_goal_tasks(goal.id):
            if link["status"] != "QUEUED" or int(link["goal_revision"]) != goal.revision:
                continue
            plan_task = planned.get(link["plan_task_id"])
            if plan_task is None or plan_task.validation_command_id or not self._review_ancestry(plan_task, planned):
                continue
            task = self.store.get_task(link["task_id"])
            selected = next((event.metadata for event in reversed(self.store.get_events(task.id))
                             if event.type == "MODEL_SELECTED" and event.metadata.get("binding_ref") == task.binding_ref), {})
            if not selected.get("model_id"):
                continue
            try:
                authors = self._review_authors(plan_task, goal, planned)
            except TaskStoreError:
                continue  # authorship not provable yet: dispatch keeps its own refusal
            groups = store_groups(self.store) if groups is None else groups
            review_model = model_identity(str(selected["model_id"]), groups)
            conflicted = (task.binding_ref in authors.get("author_bindings", ())
                          or any(model_identity(str(model), groups) == review_model
                                 for model in authors.get("author_models", ())))
            if not conflicted:
                continue
            try:
                decision = self._resolve_with_review(plan_task, goal=goal, probe_availability=False, **authors)
            except TaskStoreError:
                continue  # no independent reviewer now: the step waits, as dispatch would refuse it
            new_model = model_identity(str(decision.get("model_id") or ""), groups)
            if (decision.get("binding_ref") in {"", task.binding_ref} or not new_model
                    or any(model_identity(str(model), groups) == new_model for model in authors.get("author_models", ()))
                    or decision.get("binding_ref") in authors.get("author_bindings", ())
                    or type(decision.get("tier")) is not int or decision["tier"] < plan_task.difficulty):
                continue
            native = decision["executor_kind"] in {"codex", "claude_code"}
            try:
                base = self._approved_base(task)
            except TaskStoreError:
                continue
            if native and not base:
                continue
            if not self.control_store.reroute_held_task(
                    task.id, expected_binding=task.binding_ref, binding_ref=decision["binding_ref"],
                    executor_kind=decision["executor_kind"], branch=base if research_base or native else "",
                    require_hold=False,
                    selection=dict(decision, reroute_reason="review_author_conflict", from_binding=task.binding_ref,
                                   author_models=list(authors.get("author_models", ())))):
                continue
            moved.append({"plan_task_id": plan_task.id, "task_id": task.id, "reason": "review_author_conflict_rebind",
                          "from_binding": task.binding_ref, "to_binding": decision["binding_ref"]})
        return moved

    def _discarded_tree(self, attempt: Any, *, producer_id: str = "",
                        lineage_ids: set[str] | frozenset[str] = frozenset(), seen: frozenset[str] = frozenset(),
                        memo: dict[str, bool] | None = None) -> bool:
        """Prove this attempt's tree cannot reach the artifact, regardless of usage.

        Dispositions are immutable: a discarded tree can later be restored by a
        fix-up. Follow those source bindings before omitting it. Reused trees,
        missing/invalid evidence and cycles remain possible contributors.
        ``memo`` keeps each attempt's verdict for one call: a successor reached by
        several carry edges is evaluated once (a cycle only ever yields False,
        the conservative answer, so caching it is safe).
        """
        attempt_id = getattr(attempt, "id", "")
        memo = {} if memo is None else memo
        if attempt_id in memo:
            return memo[attempt_id]
        memo[attempt_id] = result = self._discarded_tree_uncached(
            attempt, producer_id=producer_id, lineage_ids=lineage_ids, seen=seen, memo=memo)
        return result

    def _discarded_tree_uncached(self, attempt: Any, *, producer_id: str,
                                 lineage_ids: set[str] | frozenset[str], seen: frozenset[str],
                                 memo: dict[str, bool]) -> bool:
        execution_id = getattr(attempt, "execution_id", "")
        attempt_id = getattr(attempt, "id", "")
        status = getattr(attempt, "status", "")
        if (status not in {"FAILED", "BLOCKED"} or not execution_id or not attempt_id
                or attempt_id == producer_id or attempt_id in seen
                or not hasattr(attempt, "evidence_refs")):
            return False
        if status == "BLOCKED":
            conn = getattr(self.store, "_conn", None)
            if conn is None:
                return False
            with getattr(self.store, "_lock", nullcontext()):
                ran = conn.execute(
                    "SELECT 1 FROM task_events WHERE task_id = ? AND type IN ('EXECUTOR_RUNNING', 'EXECUTOR_COMPLETED') LIMIT 1",
                    (attempt_id,),
                ).fetchone()
            if ran is not None:
                return False
        from .artifact_handoff import _load_evidence
        try:
            record = _load_evidence(attempt, "AttemptDisposition", execution_id)
            if (not isinstance(record, dict) or record.get("disposition") != "discarded"
                    or record.get("task_id") != attempt_id or record.get("execution_id") != execution_id):
                return False
            # Inspect every carry binding in this step, even when corrupted JSON
            # no longer names its source. Also retain legacy/out-of-chain carries
            # naming this attempt, whose route to the producer is uncertain.
            related = tuple(lineage_ids) or (attempt_id,)
            for task_id, category, label in self.store._conn.execute(
                    "SELECT task_id,category,label FROM task_evidence "
                    "WHERE category IN ('ContractFixup','FailedTreeRestored') "
                    "AND (instr(detail, ?) > 0 OR task_id IN (" + ",".join("?" for _ in related) + "))",
                    (attempt_id, *related)).fetchall():
                successor = self.store.get_task(task_id)
                carried = _load_evidence(successor, category, label)
                if (not isinstance(carried, dict) or carried.get("task_id") != task_id
                        or carried.get("execution_id") != successor.execution_id
                        or label != successor.execution_id
                        or not isinstance(carried.get("source_task_id"), str)
                        or not carried["source_task_id"]):
                    return False
                if carried["source_task_id"] != attempt_id:
                    continue
                if task_id not in lineage_ids or not self._discarded_tree(
                        successor, producer_id=producer_id, lineage_ids=lineage_ids, seen=seen | {attempt_id},
                        memo=memo):
                    return False
        except (TaskStoreError, ValueError, TypeError, KeyError):
            return False
        return True

    def _attempt_is_review_author(self, attempt: Any, observations: Sequence[Any], *,
                                  producer_id: str, lineage_ids: set[str] | frozenset[str],
                                  memo: dict[str, bool] | None = None) -> bool:
        """Shared routing/dispatch rule; the producer always remains an author.

        Pass one ``memo`` for all attempts of one producer's lineage, so a pass stays linear.
        """
        if getattr(attempt, "id", "") == producer_id:
            return True
        return not (self._discarded_tree(attempt, producer_id=producer_id, lineage_ids=lineage_ids, memo=memo)
                    or self._unchanged_without_usage(attempt, observations))

    def _unchanged_without_usage(self, attempt: Any, observations: Sequence[Any]) -> bool:
        """A failed attempt that called no model and left its input tree byte-identical.

        Unlike ``_discarded_tree``, ``contract_recovery`` marks a
        provider-interrupted attempt's ``AttemptDisposition`` as ``"reused"``
        when its tree snapshot is kept for recovery. When that attempt called no
        model (``observations == []``) and cryptographically changed nothing
        from its input tree (either ``FailedTreeRestored.recovery_tree`` or the
        approved ``base_commit`` tree), it authored nothing the reviewer will
        see. Any file modification or model observation stays an author.
        """
        execution_id = getattr(attempt, "execution_id", "")
        attempt_id = getattr(attempt, "id", "")
        status = getattr(attempt, "status", "")
        if (observations or status not in {"FAILED", "BLOCKED"} or not execution_id
                or not attempt_id or not hasattr(attempt, "evidence_refs")):
            return False
        if status == "BLOCKED":
            conn = getattr(self.store, "_conn", None)
            if conn is None:
                return False
            with getattr(self.store, "_lock", nullcontext()):
                ran = conn.execute(
                    "SELECT 1 FROM task_events WHERE task_id = ? AND type IN ('EXECUTOR_RUNNING', 'EXECUTOR_COMPLETED') LIMIT 1",
                    (attempt_id,),
                ).fetchone()
            if ran is not None:
                return False
        from .artifact_handoff import _load_evidence
        from .contract_recovery import FAILED
        from .functional_validation import git_output
        try:
            failed_tree = _load_evidence(attempt, FAILED, execution_id)
        except (TaskStoreError, ValueError, TypeError, KeyError):
            return False
        if (not isinstance(failed_tree, dict)
                or failed_tree.get("task_id") != attempt_id
                or failed_tree.get("execution_id") != execution_id
                or not isinstance(failed_tree.get("tree"), str)
                or not failed_tree["tree"]):
            return False
        try:
            restored = _load_evidence(attempt, "FailedTreeRestored", execution_id)
        except (TaskStoreError, ValueError, TypeError, KeyError):
            return False
        if restored is not None:
            return (isinstance(restored, dict)
                    and restored.get("task_id") == attempt_id
                    and restored.get("execution_id") == execution_id
                    and isinstance(restored.get("recovery_tree"), str)
                    and restored["recovery_tree"] == failed_tree["tree"])
        if failed_tree.get("changed_paths") != []:
            try:
                artifact_input = _load_evidence(attempt, "ArtifactInput", execution_id)
            except (TaskStoreError, ValueError, TypeError, KeyError):
                artifact_input = None
            producer = artifact_input.get("producer") if isinstance(artifact_input, dict) else None
            input_tree = producer.get("tree") if isinstance(producer, dict) else None
            if isinstance(input_tree, str) and input_tree and input_tree == failed_tree["tree"]:
                return True
            return False
        base_tree = failed_tree.get("base_tree")
        if isinstance(base_tree, str) and base_tree:
            return base_tree == failed_tree["tree"]
        base_commit = failed_tree.get("base_commit")
        if not isinstance(base_commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base_commit):
            return False
        try:
            root = resolve_repository_workspace(getattr(attempt, "repository", "")).repo_dir
            resolved_base_tree = git_output(root, "rev-parse", f"{base_commit}^{{tree}}")
        except (TaskStoreError, RepositoryWorkspaceError, OSError, ValueError, subprocess.SubprocessError):
            return False
        return resolved_base_tree == failed_tree["tree"]

    def _authored_nothing_without_usage(self, attempt: Any, observations: Sequence[Any]) -> bool:
        """True when a failed attempt neither called a model nor introduced tree changes."""
        return not observations and (self._discarded_tree(attempt)
                                     or self._unchanged_without_usage(attempt, observations))

    def _review_authors(self, task: PlannedTask, goal: Any, planned: Mapping[str, PlannedTask], *,
                        require_frozen: bool = False) -> dict[str, Any]:
        """Resolve authors from the artifact lineage, retaining uncertain contributors."""
        ancestry = self._review_ancestry(task, planned)
        if not ancestry:
            return {}
        links = {row["plan_task_id"]: row for row in self.control_store.list_goal_tasks(goal.id)
                 if int(row["goal_revision"]) == goal.revision}
        models, bindings, executors = set(), set(), set()
        snapshot = []
        history = self._escalations(goal.id)
        for source in ancestry:
            if source not in links:
                raise TaskStoreError("review_not_independent")
            ids = {links[source]["task_id"]}
            ids.update(row["from_task_id"] for row in history
                       if row["plan_task_id"] == source and int(row["goal_revision"]) == goal.revision)
            lineage_memo: dict[str, bool] = {}
            for task_id in ids:
                attempt = self.store.get_task(task_id)
                observations = self.store.list_usage_observations(task_id)
                from .model_review import _TRUNCATED_AUTHOR_FAILURES
                def _obs_authorship_settled(row: Any) -> bool:
                    if row.status == "OBSERVED":
                        return True
                    # Native CLIs (Codex / Claude Code) record concrete model_id with PARTIAL
                    # status because CLIs do not report dollar cost.
                    if row.status == "PARTIAL" and row.source_kind == "native_summary" and bool(row.model_id):
                        return True
                    # Truncated/timed-out/quota-failed prior attempts carry UNKNOWN usage
                    # while still recording their concrete model_id.
                    if (attempt.status == "FAILED" and row.status == "UNKNOWN" and bool(row.model_id)
                            and attempt.failure_classification in _TRUNCATED_AUTHOR_FAILURES):
                        return True
                    return False
                if require_frozen and (any(not _obs_authorship_settled(row) for row in observations)
                        or self.store._conn.execute("SELECT 1 FROM durable_external_operations WHERE task_id=? "
                            "AND state NOT IN ('SUCCESS','FAILED','RECONCILED') LIMIT 1", (task_id,)).fetchone()):
                    raise TaskStoreError("review_not_independent")
                if require_frozen:
                    if not self._initial_contracts_match(attempt, goal, planned[source], planned, self._approved_base(attempt)):
                        raise TaskStoreError("review_not_independent")
                    selected = self.store._conn.execute("SELECT id,metadata FROM task_events "
                        "WHERE task_id=? AND type='MODEL_SELECTED' ORDER BY seq", (task_id,)).fetchall()
                    usage = self.store._conn.execute("SELECT id,execution_id,model_id,status FROM task_usage_observations "
                        "WHERE task_id=? ORDER BY id", (task_id,)).fetchall()
                    snapshot.append((source, task_id, attempt.execution_id, attempt.executor_kind, attempt.binding_ref,
                                     tuple(tuple(row) for row in selected), tuple(tuple(row) for row in usage),
                                     tuple((ref["id"], ref["category"], ref["value"], ref["status"], ref["raw_json_digest"])
                                           for ref in attempt.evidence_refs)))
                if not self._attempt_is_review_author(attempt, observations,
                        producer_id=links[source]["task_id"], lineage_ids=ids, memo=lineage_memo):
                    continue
                executors.add(getattr(attempt, "executor_kind", "") or "")
                recorded = {row.model_id for row in observations if row.model_id}
                if not recorded:
                    for event in self.store.get_events(task_id):
                        if event.type == "MODEL_SELECTED":
                            model = event.metadata.get("model_id") or next((row.get("model_id")
                                for row in event.metadata.get("candidates", ())
                                if row.get("binding_id") == attempt.binding_ref), None)
                            if model:
                                recorded.add(model)
                if recorded:
                    models.update(recorded)
                elif attempt.binding_ref and attempt.status == "QUEUED" and not require_frozen:
                    bindings.add(attempt.binding_ref)
                else:
                    raise TaskStoreError("review_not_independent")
        result = {"author_models": tuple(sorted(models)), "author_bindings": tuple(sorted(bindings)),
                  "author_executors": tuple(sorted(executors))}
        if require_frozen:
            result["_initial_author_snapshot"] = tuple(sorted(snapshot))
        return result

    def _stranded_operation_hold(self, task: Any) -> bool:
        """True when a redeploy-closed attempt left an external call unresolved (#1515).

        The step stays parked with one typed hold event per distinct operation set;
        no replacement attempt is scheduled until the call is reconciled. If that
        event cannot be recorded, nothing new is scheduled either.
        """
        if not _stranded_source(task):
            return False
        self._settle_abandoned_local_executions(task)
        with self.store._lock:
            pending = _unresolved_external_operations(self.store._conn, task.id)
        if not pending:
            return False
        hold = ",".join(f"{row['operation_id']}:{row['state']}" for row in pending)
        description = (f"host_version_retry_held: external operation(s) {hold} of {task.execution_id} are not "
                       f"settled and may still be running or have completed remotely; task status remains "
                       f"{task.status}/{task.failure_classification or 'unclassified'}; no replacement attempt "
                       "is scheduled automatically; reconcile the operation first")
        try:
            if not any(event.type == "MODEL_SELECTION_FAILED"
                       and event.metadata.get("reason") == "external_operation_unresolved"
                       and event.metadata.get("hold") == hold for event in self.store.get_events(task.id)):
                self.store.add_event(task.id, event_type="MODEL_SELECTION_FAILED",
                                     title="Retry held: external call unresolved", description=description,
                                     metadata={"reason": "external_operation_unresolved", "hold": hold,
                                               "task_status": task.status,
                                               "failure_classification": task.failure_classification})
        except Exception as exc:
            raise TaskStoreError(f"external_operation_hold_unrecorded:{task.id}: {type(exc).__name__}; "
                                 "no replacement scheduled") from exc
        return True

    def _settle_abandoned_local_executions(self, task: Any) -> bool:
        """Settle as failures the local calls a dead host left PENDING (#1515).

        Without this a redeploy that closed an OpenCode attempt held its step
        forever (#1528, 2026-11-17/18): nothing else ever settles the call. One
        event per operation comes first, so a settle that fails is retried on the
        next tick without a second event.
        """
        with self.store._lock:
            rows = _abandoned_local_executions(self.store._conn, task)
        if not rows:
            return False
        recorded = {event.metadata.get("operation_id") for event in self.store.get_events(task.id)
                    if event.type == "MODEL_SELECTION_FAILED"
                    and event.metadata.get("reason") == ABANDONED_HOST_RESTART}
        for row in rows:
            if row["operation_id"] not in recorded:
                self.store.add_event(
                    task.id, event_type="MODEL_SELECTION_FAILED", title="Local call settled: host restarted",
                    description=(f"{ABANDONED_HOST_RESTART}: local execution {row['operation_id']} of "
                                 f"{task.execution_id} ran under a host that has since exited; its job object "
                                 "ended the process tree, so the call is settled as a failure and the step "
                                 "retries as a host fault"),
                    metadata={"reason": ABANDONED_HOST_RESTART, "operation_id": row["operation_id"],
                              "task_status": task.status, "failure_classification": task.failure_classification})
            self.store._reconcile_external_operation(operation_id=row["operation_id"], external_operation_id="",
                                                     result_state="failure")
        return True

    def _review_intent_hold(self, task: Any, plan_task: PlannedTask | None) -> bool:
        """True when a review execution's reviewer call may still be outstanding (#1191).

        FAILED does not prove the call settled: if parking BLOCKED itself failed,
        generic dispatch cleanup may have written FAILED over a PENDING intent.
        An unresolved or unreadable journal holds automatic replacement; the raw
        status stays as written, with one typed hold event per distinct reason.
        If that event cannot be recorded, nothing new is scheduled either.
        """
        from . import model_review, artifact_handoff as artifacts
        review = plan_task is not None and (plan_task.kind == "review" or plan_task.agent_role == "reviewer")
        if not review:
            try:
                review = artifacts.model_review_input(task)
            except Exception:
                review = True  # an unreadable contract cannot prove this is not a review
        if not review:
            return False
        try:
            with self.store._lock:
                rows = model_review._journal_rows(self.store, model_review.rpc_intent_key(task.execution_id))
                rows += [dict(row) for row in self.store._conn.execute(
                    "SELECT * FROM durable_external_operations WHERE task_id = ? AND operation_key = ?",
                    (task.id, model_review.RPC_OPERATION)).fetchall()]
            pending = [row for row in rows if row.get("state") not in model_review.SETTLED_STATES]
            if not pending:
                return False
            hold = f"intent_{str(pending[0].get('state')).lower()}:{pending[0].get('operation_id')}"
            detail = (f"reviewer call {pending[0].get('operation_id')} for {task.execution_id} is journaled "
                      f"{pending[0].get('state')} and may have been dispatched or completed remotely")
        except Exception as exc:
            hold = f"intent_unverifiable:{type(exc).__name__}"
            detail = (f"reviewer journal for {task.execution_id} could not be read ({type(exc).__name__}); "
                      "an earlier reviewer call may have been dispatched or completed remotely")
        description = (f"model_review_retry_held:{hold}: {detail}; task status remains "
                       f"{task.status}/{task.failure_classification or 'unclassified'} as written; no replacement "
                       "reviewer execution is scheduled automatically; reconcile manually")
        try:
            if not any(event.type == "MODEL_SELECTION_FAILED"
                       and event.metadata.get("reason") == "model_review_intent_unresolved"
                       and event.metadata.get("hold") == hold for event in self.store.get_events(task.id)):
                self.store.add_event(task.id, event_type="MODEL_SELECTION_FAILED",
                                     title="Review retry held: reviewer call unresolved", description=description,
                                     metadata={"reason": "model_review_intent_unresolved", "hold": hold,
                                               "task_status": task.status,
                                               "failure_classification": task.failure_classification})
        except Exception as exc:
            raise TaskStoreError(f"model_review_retry_hold_unrecorded:{task.id}: {type(exc).__name__}; "
                                 "no replacement scheduled") from exc
        return True

    def _abandoned_review_recovery(self, task: Any) -> bool:
        """Settle a pre-#1618 review parked BLOCKED after its call ended with no reply.

        Such a task holds ``model_review_completion_unknown:<cause>`` for a no-reply
        cause over its own single PENDING reviewer intent and no bound review. Once
        the call is surely over (intent older than the reviewer timeout plus a
        margin) and no lease or claim still runs it, the intent is settled as a
        failure exactly as the live path now does, with one event, and the review
        retries like a live no-reply failure. Anything else stays held.
        """
        from . import model_review
        from .model_review_transport import TIMEOUT_SECONDS
        detail = task.failure_detail or ""
        prefix = "model_review_completion_unknown:"
        if task.status != "BLOCKED" or not detail.startswith(prefix):
            return False
        cause = detail[len(prefix):].split(":", 1)[0]
        # A native CLI reviewer (Codex / Claude Code) ran as a local process in the
        # executor's own job; the executor recorded its failure only after tearing that
        # tree down, so the call is over (#1597). HTTP reviewers keep the narrower list.
        native_ended = (model_review.native_cli_failure(cause)
                        and getattr(task, "executor_kind", "") in {"codex", "claude_code"}
                        and any(event.type == "EXECUTOR_FINISHED"
                                and (event.metadata or {}).get("failure_classification") == "blocked"
                                and str((event.metadata or {}).get("detail", "")).startswith(prefix + cause)
                                for event in self.store.get_events(task.id)))
        if ((cause not in model_review.LEGACY_NO_REPLY_CAUSES and not native_ended)
                or "may have completed remotely; journal stays PENDING" not in detail):
            return False  # response_unsaved, receipt_*, intent_* and unknown causes keep the hold
        if any(row.get("category") == model_review.CATEGORY for row in task.evidence_refs):
            return False
        with self.store._lock:
            rows = model_review._journal_rows(self.store, model_review.rpc_intent_key(task.execution_id))
            others = self.store._conn.execute(
                "SELECT COUNT(*) FROM durable_external_operations WHERE task_id = ?", (task.id,)).fetchone()[0]
            refusal = _stranded_source_refusal(self.store._conn, task.id)
        if (len(rows) != 1 or others != 1 or rows[0]["operation_key"] != model_review.RPC_OPERATION
                or rows[0]["task_id"] != task.id or refusal not in {"", "external_operation_unresolved"}):
            return False
        row = rows[0]
        recorded = any(event.type == "MODEL_SELECTION_FAILED"
                       and event.metadata.get("reason") == model_review.ABANDONED_NO_REPLY
                       and event.metadata.get("operation_id") == row["operation_id"]
                       for event in self.store.get_events(task.id))
        if row["state"] == "RECONCILED" and row["result_state"] == "failure":
            return recorded  # settled by an earlier tick whose escalation did not complete
        started = _parse_utc(row["created_at"])
        if row["state"] != "PENDING" or started is None or time.time() < started + TIMEOUT_SECONDS + NO_REPLY_GRACE_SECONDS:
            return False
        if not recorded:  # the event comes first, so a failed settle is retried without a second event
            self.store.add_event(task.id, event_type="MODEL_SELECTION_FAILED",
                title="Review call settled: no reply received",
                description=(f"{model_review.ABANDONED_NO_REPLY}:{cause}: reviewer call {row['operation_id']} for "
                             f"{task.execution_id} ended with no reply and nothing was saved; its read-only intent "
                             "is settled as a failure and the review retries in a new execution"),
                metadata={"reason": model_review.ABANDONED_NO_REPLY, "operation_id": row["operation_id"],
                          "cause": cause, "task_status": task.status})
        self.store._reconcile_external_operation(operation_id=row["operation_id"], external_operation_id="",
                                                 result_state="failure")
        return True

    def _repair_rejected_reviews(self, goal_id: str) -> tuple[dict[str, Any], ...]:
        """Atomically admit bounded repairs per producer/revision.

        Escalation history counts review rounds separately from routing attempts;
        both replacement executions still spend an expiring window's retry budget. In a
        continuous run only max_review_rounds bounds them.
        """
        from . import model_review, artifact_handoff as artifacts
        from .conflict_review import CATEGORY as conflict_category
        outcomes = []
        with self.store._lock:
            owns_transaction = not self.store._conn.in_transaction
            if owns_transaction:
                self.store._conn.execute("BEGIN IMMEDIATE")
            try:
                goal = self.control_store.get_goal(goal_id)
                research_base = self.research_source_base(goal)
                active = self.store._conn.execute(
                    "SELECT 1 FROM platform_autonomous_windows WHERE id = ? AND status = 'ACTIVE' "
                    "AND julianday(starts_at) <= julianday('now') AND ((confirmation_mode='OWNER_WINDOW' AND expires_at='') OR julianday(expires_at)>julianday('now'))",
                    (goal.window_id,)).fetchone()
                if goal.orchestration_mode != "agent_team" or not active:
                    if owns_transaction:
                        self.store._conn.execute("COMMIT")
                    return ()
                window = self.control_store.get_window(goal.window_id)
                planned = {raw["id"]: self._normalize_task(raw, seq=seq) for seq, raw in enumerate(goal.tasks)}
                links = {row["plan_task_id"]: row for row in self.control_store.list_goal_tasks(goal_id)}
                history = self._escalations(goal_id)
                for review_id, link in links.items():
                    review_plan = planned[review_id]
                    failed = self.store.get_task(link["task_id"])
                    if artifacts._load_evidence(failed, conflict_category, failed.execution_id) is not None:
                        continue  # Exact merge review findings belong to this landing and head.
                    if review_plan.artifact_input and artifacts.model_review_input(failed):
                        source_id = review_plan.artifact_input["plan_task_id"]
                        producer = self.store.get_task(links[source_id]["task_id"])
                        rounds = [row for row in history if int(row["goal_revision"]) == goal.revision
                                  and row["plan_task_id"] == source_id and row["reason"].startswith("model_review_repair:")]
                        feedback = artifacts._load_evidence(producer, "ReviewRepair", producer.execution_id)
                        if (producer.status == "READY_FOR_REVIEW" and feedback is not None
                                and feedback["review_task_id"] == failed.id):
                            if self._review_intent_hold(failed, review_plan):
                                continue
                            if (not window.continuous
                                    and _routing_retries_spent(history) >= window.max_retries):
                                if failed.status != "BLOCKED":  # re-blocking a BLOCKED task raises
                                    self.store.block_model_selection(failed.id, decision={
                                        "reason": "routing_retry_budget_exhausted",
                                        "attempt_classification": failed.failure_classification})
                                continue
                            base = self._approved_base(producer)
                            decision = None
                            if self.task_resolver is not None:
                                import inspect
                                author_kwargs = dict(self._review_authors(review_plan, goal, planned))
                                if "prefer_binding" in inspect.signature(self.task_resolver).parameters:
                                    author_kwargs["prefer_binding"] = failed.binding_ref
                                try:
                                    decision = self.task_resolver(review_plan, goal=goal, **author_kwargs)
                                except TaskStoreError as exc:
                                    if failed.status != "BLOCKED":  # re-blocking a BLOCKED task raises
                                        self.store.block_model_selection(failed.id, decision=getattr(exc, "decision", {"reason": str(exc)}))
                                    continue
                            executor = decision["executor_kind"] if decision is not None else failed.executor_kind
                            binding_ref = decision["binding_ref"] if decision is not None else failed.binding_ref
                            fresh = self.store.create_task(title=self._execution_title(goal, review_plan), repository=goal.repository,
                                executor_kind=executor, binding_ref=binding_ref,
                                model_profile_ref="" if decision is not None else failed.model_profile_ref,
                                branch=base if research_base or executor in {"codex", "claude_code"} else "",
                                permission_profile=failed.permission_profile, policy_ref=failed.policy_ref,
                                idempotency_key=f"goal:{goal.id}:r{goal.revision}:{source_id}:review-round{len(rounds) + 1}:review")
                            if decision is not None:
                                self._record_model_selection(fresh, decision)
                            freeze_contract(self.store, fresh, goal=goal, plan_task=review_plan, base_commit=base)
                            freeze_handoff_contract(self.store, fresh, goal=goal, plan_task=review_plan, base_commit=base)
                            self.control_store.escalate_goal_task(goal.id, goal_revision=goal.revision, plan_task_id=review_id,
                                from_task_id=failed.id, to_task_id=fresh.id, from_role=review_plan.agent_role,
                                to_role=review_plan.agent_role, reason=f"model_review_refresh:{failed.id}")
                            outcomes.append({"plan_task_id": review_id, "from_task_id": failed.id, "to_task_id": fresh.id})
                            history = self._escalations(goal_id)
                            continue
                    # A rejection parked only because the budget looked spent is looked at again: a
                    # later reclassification of host-side history can free the budget (#1551, 2026-11-19).
                    budget_parked = (failed.status == "BLOCKED"
                                     and failed.failure_classification == "routing_retry_budget_exhausted")
                    if ((failed.status != "FAILED" or failed.failure_classification != "model_review_rejected")
                            and not budget_parked
                            or not artifacts.model_review_input(failed)):
                        continue
                    if self._review_intent_hold(failed, review_plan):
                        continue
                    try:
                        rows = [row for row in failed.evidence_refs if row.get("category") == "ModelReview"]
                        if len(rows) != 1:
                            continue
                        run = self.store._get_durable_run(json.loads(rows[0]["detail"])["run_id"])
                        evidence = model_review.verified_evidence(self.store, failed, run, require_accept=False)
                        if model_review.gate_decision(evidence["result"]) != "REJECT":
                            continue
                        binding = artifacts.load_input_binding(failed)
                    except (TaskStoreError, KeyError, ValueError, TypeError, OSError):
                        continue
                    source_id = review_plan.artifact_input["plan_task_id"]
                    producer = self.store.get_task(links[source_id]["task_id"])
                    landing = self.control_store.landing_progress(goal.id)
                    if (landing is not None
                            and (landing.get("phase") == "WAITING"
                                 or landing.get("phase") == "BLOCKED" and not landing.get("parking_reason"))
                            and landing.get("head_sha") == binding["producer"].get("commit")):
                        comment = self.control_store.landing_operation(landing["identity"], "review_comment")
                        if comment is None or comment.get("status") != "SUCCEEDED":
                            continue
                    rounds = [row for row in history if int(row["goal_revision"]) == goal.revision
                              and row["plan_task_id"] == source_id and row["reason"].startswith("model_review_repair:")]
                    if (len(rounds) + 1 >= self.max_review_rounds
                            or not window.continuous and _routing_retries_spent(history) + 2 > window.max_retries):
                        if not budget_parked:  # still parked: nothing to record again
                            round_limited = len(rounds) + 1 >= self.max_review_rounds
                            decision_payload: dict[str, Any] = {
                                "reason": "model_review_round_limit" if round_limited else "routing_retry_budget_exhausted"
                            }
                            if round_limited:
                                raw_open = list(evidence["result"].get("findings") or ())
                                kept_open = raw_open[:20]
                                decision_payload.update({
                                    "handoff_action": "open_draft_pr",
                                    "producer_task_id": producer.id,
                                    "open_findings": kept_open,
                                    "omitted_open_findings": max(0, len(raw_open) - len(kept_open)),
                                })
                            self.store.block_model_selection(failed.id, decision=decision_payload)
                        continue
                    source_plan = planned[source_id]
                    base = self._approved_base(producer)
                    try:
                        repair_decision = self._resolve_with_review(source_plan, goal=goal) if self.task_resolver is not None else None
                    except TaskStoreError as exc:
                        if not budget_parked:  # a parked review stays parked; re-blocking it raises
                            self.store.block_model_selection(failed.id, decision=getattr(exc, "decision", {"reason": str(exc)}))
                        continue
                    repair_executor =repair_decision["executor_kind"] if repair_decision else producer.executor_kind
                    repair = self.store.create_task(title=self._execution_title(goal, source_plan), repository=goal.repository,
                        executor_kind=repair_executor,
                        binding_ref=repair_decision["binding_ref"] if repair_decision else producer.binding_ref,
                        model_profile_ref="" if repair_decision else producer.model_profile_ref,
                        branch=base if research_base or repair_executor in {"codex", "claude_code"} else "",
                        permission_profile=producer.permission_profile, policy_ref=producer.policy_ref,
                        idempotency_key=f"goal:{goal.id}:r{goal.revision}:{source_id}:review-round{len(rounds) + 2}:repair")
                    if repair_decision is not None:
                        self._record_model_selection(repair, repair_decision)
                    freeze_contract(self.store, repair, goal=goal, plan_task=source_plan, base_commit=base)
                    freeze_handoff_contract(self.store, repair, goal=goal, plan_task=source_plan, base_commit=base)
                    self.store._bind_artifact_evidence(repair.id, category="ReviewRepair", label=repair.execution_id,
                        document={"review_task_id": failed.id, "review_digest": model_review.digest(evidence),
                                  "findings": evidence["result"]["findings"], "producer": binding["producer"]})
                    self.control_store.escalate_goal_task(goal.id, goal_revision=goal.revision, plan_task_id=source_id,
                        from_task_id=producer.id, to_task_id=repair.id, from_role=source_plan.agent_role,
                        to_role=source_plan.agent_role, reason=f"model_review_repair:{failed.id}")
                    outcomes.append({"plan_task_id": source_id, "from_task_id": producer.id, "to_task_id": repair.id})
                    history = self._escalations(goal_id)
                if owns_transaction:
                    self.store._conn.execute("COMMIT")
            except BaseException:
                if owns_transaction:
                    self.store._conn.execute("ROLLBACK")
                raise
        self.control_store.refresh_goal_status(goal_id)
        return tuple(outcomes)

    def request_failed_check_repair(
        self,
        goal_id: str,
        *,
        check_name: str,
        head_sha: str,
        failed_lines: Sequence[str] = (),
        identity: str = "",
    ) -> dict[str, Any] | None:
        """Create one bounded repair task reusing GoalService contracts when a PR check fails (#1895)."""
        from . import artifact_handoff as artifacts, model_review

        reason = f"model_review_repair:check:{head_sha}:{check_name}"
        outcome: dict[str, Any] | None = None
        with self.store._lock:
            owns_transaction = not self.store._conn.in_transaction
            if owns_transaction:
                self.store._conn.execute("BEGIN IMMEDIATE")
            try:
                self.control_store.require_github_goal(goal_id)
                goal = self.control_store.get_goal(goal_id)
                planned = {
                    raw["id"]: self._normalize_task(raw, seq=seq)
                    for seq, raw in enumerate(goal.tasks)
                    if isinstance(raw, Mapping) and raw.get("id")
                }
                links = {
                    row["plan_task_id"]: row
                    for row in self.control_store.list_goal_tasks(goal_id)
                    if int(row["goal_revision"]) == goal.revision
                }
                if not links:
                    if owns_transaction:
                        self.store._conn.execute("COMMIT")
                    return None
                review_pairs: list[tuple[str, str | None, str]] = []
                covered_sources: set[str] = set()
                for pid in links:
                    if pid in planned and planned[pid].kind == "review" and planned[pid].artifact_input:
                        sid = planned[pid].artifact_input["plan_task_id"]
                        if sid in links:
                            review_pairs.append((sid, pid, links[pid]["task_id"]))
                            covered_sources.add(sid)
                for pid in links:
                    if pid in covered_sources or pid == "review":
                        continue
                    if pid in planned and planned[pid].kind == "review":
                        continue
                    review_pairs.append((pid, None, links[pid]["task_id"]))

                matched: tuple[str, str | None, str, Any, Mapping[str, Any]] | None = None
                for sid, rev_id, rev_tid in review_pairs:
                    cand_producer = self.store.get_task(links[sid]["task_id"])
                    cand_accepted = artifacts._load_evidence(
                        cand_producer, artifacts.ACCEPTED_CATEGORY, cand_producer.execution_id
                    )
                    if (
                        isinstance(cand_accepted, Mapping)
                        and cand_accepted.get("task_id") == cand_producer.id
                        and cand_accepted.get("commit") == head_sha
                    ):
                        matched = (sid, rev_id, rev_tid, cand_producer, cand_accepted)
                        break
                if matched is None:
                    if owns_transaction:
                        self.store._conn.execute("COMMIT")
                    return None
                source_id, review_id, review_task_id, producer, accepted = matched

                history = self._escalations(goal_id)
                rounds = [
                    row for row in history
                    if int(row["goal_revision"]) == goal.revision
                    and row["plan_task_id"] == source_id
                    and row["reason"].startswith("model_review_repair:")
                ]
                if any(row["reason"] == reason for row in rounds):
                    if owns_transaction:
                        self.store._conn.execute("COMMIT")
                    return None
                if len(rounds) + 1 >= self.max_review_rounds:
                    raise TaskStoreError("model_review_round_limit")

                window = None
                if goal.window_id:
                    try:
                        window = self.control_store.get_window(goal.window_id)
                    except TaskStoreError:
                        window = None
                needed_retries = 2 if review_id is not None else 1
                if (
                    window is not None
                    and not window.continuous
                    and _routing_retries_spent(history) + needed_retries > window.max_retries
                ):
                    raise TaskStoreError("routing_retry_budget_exhausted")

                source_plan = planned.get(source_id)
                try:
                    base = self._approved_base(producer)
                except TaskStoreError:
                    base = head_sha
                repair_decision = None
                if self.task_resolver is not None and source_plan is not None:
                    repair_decision = self._resolve_with_review(source_plan, goal=goal)
                repair_executor = repair_decision["executor_kind"] if repair_decision else producer.executor_kind
                title = (
                    self._execution_title(goal, source_plan)
                    if source_plan is not None
                    else producer.title
                )
                idem = f"landing:{identity or goal.id}:head:{head_sha}:check:{check_name}:round:{len(rounds) + 1}"
                repair = self.store.create_task(
                    title=title,
                    repository=goal.repository,
                    executor_kind=repair_executor,
                    binding_ref=repair_decision["binding_ref"] if repair_decision else producer.binding_ref,
                    model_profile_ref="" if repair_decision else producer.model_profile_ref,
                    branch=base if repair_executor in {"codex", "claude_code"} else "",
                    permission_profile=producer.permission_profile,
                    policy_ref=producer.policy_ref,
                    idempotency_key=idem,
                )
                if repair_decision is not None:
                    self._record_model_selection(repair, repair_decision)
                if source_plan is not None and goal.artifact_digest:
                    freeze_contract(self.store, repair, goal=goal, plan_task=source_plan, base_commit=base)
                    freeze_handoff_contract(self.store, repair, goal=goal, plan_task=source_plan, base_commit=base)
                producer_identity = dict(accepted)
                nodeids = tuple(line for line in failed_lines if line.startswith("FAILED "))[:20]
                findings = [
                    {"severity": "high", "title": f"required check failed: {check_name}", "message": line}
                    for line in nodeids
                ] or [
                    {
                        "severity": "high",
                        "title": f"required check failed: {check_name}",
                        "message": f"CI check {check_name} failed on head {head_sha}",
                    }
                ]
                repair_doc = {
                    "review_task_id": review_task_id,
                    "findings": findings,
                    "producer": producer_identity,
                    "check_name": check_name,
                    "head_sha": head_sha,
                }
                repair_doc["review_digest"] = model_review.digest({"verdict": "REJECT", "findings": findings})
                self.store._bind_artifact_evidence(
                    repair.id,
                    category="ReviewRepair",
                    label=repair.execution_id,
                    document=repair_doc,
                )
                role = source_plan.agent_role if source_plan is not None else ""
                self.control_store.escalate_goal_task(
                    goal.id,
                    goal_revision=goal.revision,
                    plan_task_id=source_id,
                    from_task_id=producer.id,
                    to_task_id=repair.id,
                    from_role=role,
                    to_role=role,
                    reason=reason,
                )
                outcome = {
                    "plan_task_id": source_id,
                    "from_task_id": producer.id,
                    "to_task_id": repair.id,
                    "reason": reason,
                }
                if owns_transaction:
                    self.store._conn.execute("COMMIT")
            except BaseException:
                if owns_transaction:
                    self.store._conn.execute("ROLLBACK")
                raise
        self.control_store.refresh_goal_status(goal_id)
        return outcome

    def escalate_failed_tasks(self, goal_id: str) -> tuple[dict[str, Any], ...]:
        """Retry FAILED agent_team tasks by measured tier (legacy resolvers use roles).

        Only FAILED tasks escalate: BLOCKED (policy/blocker) and CANCELLED never do,
        and nothing escalates outside the Goal's still-active window. The failed task
        and its evidence stay in place; only the plan task's link moves on.
        """
        self._backoff_deadlines.pop(goal_id, None)
        earliest_delay: float | None = None
        if self.stop_if_source_closed(goal_id):
            return ()
        goal = self.control_store.get_goal(goal_id)
        research_base = self.research_source_base(goal)
        repairs = self._repair_rejected_reviews(goal_id)
        goal = self.control_store.get_goal(goal_id)
        if (goal.orchestration_mode != "agent_team" or not goal.window_id
                or (self.roster_resolver is None and self.task_resolver is None)):
            return repairs
        window = self.control_store.get_window(goal.window_id)
        if window.status != "ACTIVE" or not self.store._conn.execute(
                "SELECT 1 FROM platform_autonomous_windows WHERE id = ? AND julianday(starts_at) <= julianday('now') "
                "AND ((confirmation_mode='OWNER_WINDOW' AND expires_at='') OR julianday(expires_at)>julianday('now'))",
                (window.id,)).fetchone():
            return repairs
        history = self._escalations(goal_id)
        planned = {item.id: item for item in (self._normalize_task(raw, seq=seq) for seq, raw in enumerate(goal.tasks))}
        outcomes = list(repairs)
        self._prune_stall_routes(goal_id)
        if self.task_resolver is not None:
            outcomes.extend(self._reroute_quota_held(goal, planned))
            outcomes.extend(self._rebind_author_conflicted_reviews(goal, planned))
        for link in self.control_store.list_goal_tasks(goal_id):
            if link["status"] not in {"FAILED", "BLOCKED"} or int(link["goal_revision"]) != goal.revision:
                continue
            plan_task = planned.get(link["plan_task_id"])
            if plan_task is None or plan_task.validation_command_id:
                continue  # host validation is not model work; a stronger agent cannot fix it
            failed = self.store.get_task(link["task_id"])
            # Interrupted by the host (sleep, restart), not by the agent: retry in a new task.
            interrupted_dispatch = _interrupted_dispatch(self.store, failed)
            if interrupted_dispatch:
                self._settle_abandoned_local_executions(failed)
            interrupted_preparation = _interrupted_preparation(self.store, failed)
            # A reviewer call that ended with no reply retries like a host fault (#1618).
            no_reply = ((failed.status == "FAILED" and (failed.failure_classification or "")
                         == ABANDONED_NO_REPLY) or self._abandoned_review_recovery(failed))
            if failed.status == "BLOCKED" and not interrupted_preparation and not no_reply:
                continue  # other BLOCKED tasks are policy/blockers and never escalate
            if _explicit_cleanup_uncertainty(failed):
                continue
            if (failed.status == "FAILED" and failed.failure_classification == ORPHANED_PREPARATION
                    and not interrupted_preparation):
                # A restart-closed preparation that may still be live, called out, prepared a
                # worktree or accepted a checkpoint is never replaced automatically; it was
                # not the model's failure either, so it never routes as one.
                continue
            if self._stranded_operation_hold(failed):
                continue  # a redeploy-closed attempt's unresolved call is never retried under a new id
            if self._review_intent_hold(failed, plan_task):
                continue  # FAILED over an unresolved reviewer call never authorizes a second call
            from .contract_recovery import failed_snapshot, KINDS, FIXUP, record_attempt_disposition
            from .artifact_handoff import _load_evidence
            structured = functional_evidence(failed)
            all_results = [row for row in failed.evidence_refs if row.get("category") == "FunctionalValidation"]
            rows = [row for row in all_results if row.get("value") == failed.validation_output_digest]
            # A validation the host could not carry out itself (it prepared the wrong base, its
            # own observation failed) judged nothing. Its result can never verify, and skipping
            # it here parked the step forever with no event (#1525/#1551 goals, 2026-11-17/18).
            # It authorizes no fixup or tree reuse: the step retries fresh from its frozen base.
            cause = _attempt_failure_cause(failed) if failed.status == "FAILED" else ""
            host_side_failure = (failed.status == "FAILED"
                                 and failed.failure_classification == "deterministic_validation_failure"
                                 and bool(cause))
            if failed.status == "FAILED" and (
                    failed.failure_classification == "functional_check_not_run" or cause == "functional_check_not_run"):
                # #1505: runner missing / failed to start with 0 tests judged; park visibly without escalating.
                held = "automatic_retry_not_allowed:functional_check_not_run"
                if not any(e.type == "MODEL_SELECTION_FAILED" and e.metadata.get("reason") == held
                           for e in self.store.get_events(failed.id)):
                    self.store.add_event(
                        failed.id,
                        event_type="MODEL_SELECTION_FAILED",
                        title="Automatic retry not allowed",
                        description="Functional check could not run (missing or broken test runner). "
                                    "Fix the host environment and use Owner retry.",
                        metadata={"reason": held, "cause": "functional_check_not_run"},
                    )
                continue
            if (all_results and not host_side_failure
                    and (not rows or structured.get("result_digest") != failed.validation_output_digest)):
                continue
            miss = False
            if rows and not host_side_failure:
                try:
                    result = json.loads(rows[-1]["detail"])
                    miss = (structured.get("result_digest") == failed.validation_output_digest
                            and result.get("failure_kind") in KINDS)
                    if result.get("failure_kind") in KINDS and not miss:
                        continue
                    if result.get("failure_kind") == "check_timeout":
                        continue  # already re-run once on its explicit targets; never a capability signal
                except (ValueError, TypeError):
                    continue
            # The host stopped the agent (shutdown, closed console, stall with no output):
            # like provider overload it is neither the model's failure nor capability
            # evidence, so the same model resumes from the retained tree after a backoff.
            access = assistant_access_issue(failed.failure_classification, failed.failure_detail)
            host_failure = not access and not miss and cause in HOST_RETRY_CLASSES
            overloaded = not access and not miss and failed.status == "FAILED" and (host_failure or transient_overload(
                failed.failure_classification, failed.failure_detail))
            transient_reason = (f"{HOST_RETRY_REASON}:{cause}" if host_failure
                                else "transient_overload")
            from .quota_guard import LIVENESS_STALL_CLASSES
            # A broken upstream connection also moves to another binding at once.
            stalled = host_failure and (cause in LIVENESS_STALL_CLASSES or cause == UPSTREAM_CONNECTION)
            stall_route, stall_note = None, ""
            # One shared cap per plan step for every not-the-model's-fault retry (decision B).
            free_used = _free_retries_used(history, plan_task.id)
            # Continuous run: past the cap, provider/liveness failures wait and retry (#1553).
            patient = window.continuous and free_used >= MAX_TRANSIENT_RETRIES
            quota_failure = not access and not miss and cause == "quota_or_rate_limit"
            server_plumbing_failure = not miss and cause in _PLUMBING_RETAIN_CAUSES
            snapshot = None
            if (patient and not overloaded and not miss
                    and (((quota_failure or server_plumbing_failure) and failed.status == "FAILED")
                         or interrupted_dispatch or interrupted_preparation or no_reply)):
                # Quota answers and interrupted runs past the cap wait out the same doubling
                # backoff from the attempt's last update, so no failure that repeats in
                # seconds (e.g. a full disk at preparation) can retry on every tick.
                failed_at = _parse_utc(failed.updated_at)
                wait = _patient_backoff_seconds(free_used, quota_failure=quota_failure)
                now_wall = time.time()
                # The account reset after this refusal: its wait is over.
                released = (quota_failure and failed_at is not None and self.quota_reset_released is not None
                            and self.quota_reset_released(failed.binding_ref, failed_at,
                                                          _parse_utc(getattr(failed, "failure_reset_at", ""))))
                if not released and (failed_at is None or now_wall < failed_at + wait):
                    if failed_at is not None:
                        remaining = failed_at + wait - now_wall
                        earliest_delay = remaining if earliest_delay is None else min(earliest_delay, remaining)
                    continue  # wait, then route again; no budget spent
            if overloaded:
                transient = free_used
                if transient >= MAX_TRANSIENT_RETRIES and not patient:
                    overloaded = False  # persistent overload: ordinary routing may move on
                else:
                    failed_at = _parse_utc(failed.updated_at)
                    wait = _patient_backoff_seconds(transient, quota_failure=False)
                    now_wall = time.time()
                    in_backoff = failed_at is not None and now_wall < failed_at + wait
                    checked = self._stall_routes_checked
                    # Inside the free cap a stall may move to another binding at once (#1596).
                    # Past it (continuous run) every liveness class may move, but only once its
                    # backoff is over: a failure that repeats in seconds on each binding could
                    # otherwise bounce between bindings on every tick.
                    if ((stalled and not patient and (not in_backoff or failed.id not in checked))
                            or (patient and not in_backoff)):
                        # Another binding needs no backoff; look once on first sight and
                        # once more when the same-binding backoff is over. A found route
                        # is not remembered: if it is not taken now, the next tick looks again.
                        stall_route, stall_note = self._stall_reroute(plan_task, goal, planned, failed, history)
                        if stall_route is None:
                            checked[failed.id] = goal.id
                    if in_backoff and stall_route is None:
                        remaining = failed_at + wait - now_wall
                        earliest_delay = remaining if earliest_delay is None else min(earliest_delay, remaining)
                        continue  # backoff; a later tick retries without spending budget
                    if stalled or (patient and host_failure):
                        transient_reason = (f"{HOST_RETRY_REASON}:{cause}:"
                                            f"{STALL_REROUTED if stall_route is not None else STALL_NO_ALTERNATIVE}")
                    try:
                        from .contract_recovery import attempt_worktree, retain_interrupted_tree
                        worktree = attempt_worktree(self.store, failed)
                        if worktree is not None:
                            snapshot = retain_interrupted_tree(self.store, failed.id, worktree=worktree)
                    except (TaskStoreError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                        snapshot = None  # retried from the approved base when the tree is unavailable
            if miss:
                if any(row["plan_task_id"] == plan_task.id and row.get("reason") == "contract_fixup" for row in history):
                    record_attempt_disposition(self.store, failed, reused=False, snapshot_digest="")
                    continue
                try:
                    root = resolve_repository_workspace(failed.repository).repo_dir
                    snapshot = failed_snapshot(failed, root=root)
                except (TaskStoreError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    continue
            model_review = model_review_input(failed)
            # Rejections belong to the verified repair loop above, including when
            # their evidence is invalid. An attempt without a verdict retries the
            # review itself and must never authorize a producer repair.
            if model_review and failed.failure_classification == "model_review_rejected":
                continue
            if model_review and failed.failure_classification == "review_not_independent":
                held = f"automatic_retry_not_allowed:{failed.failure_classification}"
                if not any(e.type == "MODEL_SELECTION_FAILED" and e.metadata.get("reason") == held
                           for e in self.store.get_events(failed.id)):
                    self.store.add_event(failed.id, event_type="MODEL_SELECTION_FAILED",
                                         title="Automatic retry not allowed",
                                         description="Review authorship could not be proved independent. "
                                                     "Correct its cause and use Owner retry.",
                                         metadata={"reason": held, "cause": cause})
                continue
            refusal = failed.failure_classification == "MODEL_REFUSED"
            # Durable executors store "MODEL_UNAVAILABLE:<marker>" (#1460).
            unavailable = (access == "model" or
                           (not access and (failed.failure_classification or "").split(":", 1)[0] == "MODEL_UNAVAILABLE"))
            interrupted = interrupted_dispatch or interrupted_preparation
            if (not miss and not overloaded and not model_review and not refusal and not unavailable
                    and not quota_failure and not interrupted and not host_failure
                    and failed.failure_classification != "server_session_error"
                    and (access or _NON_AGENT_FAILURE.search(failed.failure_classification or ""))):
                # Never retried automatically, but never silently either: the step says why it waits.
                held = f"automatic_retry_not_allowed:{failed.failure_classification}"
                if not any(e.type == "MODEL_SELECTION_FAILED" and e.metadata.get("reason") == held
                           for e in self.store.get_events(failed.id)):
                    self.store.add_event(failed.id, event_type="MODEL_SELECTION_FAILED",
                                         title="Automatic retry not allowed",
                                         description="This failure is not retried automatically. Correct its cause "
                                                     "and use Owner retry.",
                                         metadata={"reason": held, "cause": cause})
                continue
            reason = ("contract_fixup" if miss else transient_reason if overloaded
                      else f"{HOST_RETRY_REASON}:interrupted" if interrupted
                      else f"{HOST_RETRY_REASON}:{ABANDONED_NO_REPLY}" if no_reply
                      else f"failed:{failed.failure_classification or 'unknown'}")
            retry = {"plan_task_id": plan_task.id, "reason": reason, "cause": cause}
            kind = _retry_kind(retry)
            if kind == "plumbing" and cause == OWNER_WINDOW_POOL_MISROUTE and patient:
                # Preserve the original failure classification for profiles and historical
                # accounting. The settled step can retry after an Owner fixes the host or pool.
                reason = "host_retry_limit_reached"
                if not any(e.type == "MODEL_SELECTION_FAILED" and e.metadata.get("reason") == reason
                           for e in self.store.get_events(failed.id)):
                    self.store.add_event(failed.id, event_type="MODEL_SELECTION_FAILED", title="Host retry limit reached",
                                         description="Correct the host or binding pool and use Owner retry.",
                                         metadata={"reason": reason, "cause": cause, "free_retries_used": free_used})
                continue
            exempt = ((kind == "host" and window.continuous)
                      or (kind in {"host", "plumbing"} and free_used < MAX_TRANSIENT_RETRIES))
            if not exempt and _routing_retries_spent(history, patient=window.continuous) >= window.max_retries:
                record_attempt_disposition(self.store, failed, reused=False, snapshot_digest="")
                if refusal or unavailable:
                    self.store.block_model_selection(failed.id, decision={"reason": "routing_retry_budget_exhausted",
                        "attempt_classification": failed.failure_classification})
                    self.control_store.refresh_goal_status(goal_id)
                break  # routing retries also remain inside the Owner's window budget
            previous = [row for row in history if row["plan_task_id"] == plan_task.id]
            role = previous[-1]["to_role"] if previous else (plan_task.agent_role or DEFAULT_AGENT_ROLE)
            decision = None
            if overloaded and stall_route is not None:
                # A stall: the retained tree continues on the eligible binding the router chose (#1596).
                decision = stall_route
                target = (role, decision["executor_kind"], decision["binding_ref"])
            elif miss or overloaded or interrupted_preparation or (no_reply and self.task_resolver is None):
                # Contract misses, provider overload and a preparation the host broke are
                # not capability failures: the same model retries, never a weaker one.
                target = (role, failed.executor_kind, failed.binding_ref)
            elif self.task_resolver is not None:
                # Compare with the tier actually selected for this attempt, rather
                # than a tier that fresh failure evidence may already have lowered.
                selected = next((event.metadata for event in reversed(self.store.get_events(failed.id))
                                 if event.type == "MODEL_SELECTED"), {})
                failed_tier = selected.get("tier")
                if type(failed_tier) is not int or not 1 <= failed_tier <= 5:
                    failed_tier = None
                refused_models = []
                attempt_ids = [row["from_task_id"] for row in previous] + [failed.id]
                for attempt_id in attempt_ids:
                    attempt = self.store.get_task(attempt_id)
                    events = self.store.get_events(attempt_id)
                    if attempt.failure_classification != "MODEL_REFUSED" and not any(e.type == "MODEL_REFUSED" for e in events):
                        continue
                    for event in events:
                        if event.type == "MODEL_SELECTED":
                            model = event.metadata.get("model_id") or next((row.get("model_id")
                                for row in event.metadata.get("candidates", ())
                                if row.get("binding_id") == attempt.binding_ref), None)
                            if model:
                                refused_models.append(model)
                # A channel fault (rate limit, quota answer, broken route) is no capability
                # evidence (#1533): it routes like a fresh selection at the task's own floor,
                # avoiding the faulted binding and the step's stalled ones without excluding
                # them, never as a capability retry that must reach a higher or proven tier.
                from .artifact_handoff import _review_identity
                from .quota_guard import is_stall_outcome
                is_review_step = _review_identity(plan_task.kind, getattr(plan_task, "agent_role", ""))
                channel_fault = kind != "model" and not (refusal or refused_models or unavailable or no_reply)
                review_stall_retry = (
                    is_review_step
                    and (no_reply or is_stall_outcome(failed.failure_classification, kind="review"))
                )
                prior_failed_reviewers = self._prior_failed_review_bindings(plan_task, goal.revision, history)
                avoid = {}
                if channel_fault or review_stall_retry:
                    stalled_refs, earlier = self._stalled_step_bindings(plan_task.id, history)
                    no_change = self._no_change_step_bindings(plan_task.id, goal.revision, history, earlier)
                    avoid = {"avoid_bindings": tuple(dict.fromkeys([
                        failed.binding_ref, *stalled_refs, *prior_failed_reviewers, *no_change,
                    ])), "stall_tier": plan_task.difficulty}
                elif is_review_step:
                    stalled_refs, _ = self._stalled_step_bindings(plan_task.id, history)
                    avoid_refs = tuple(dict.fromkeys([
                        *([failed.binding_ref] if unavailable else ()),
                        *stalled_refs,
                        *prior_failed_reviewers,
                    ]))
                    if avoid_refs:
                        if unavailable or refusal or refused_models:
                            avoid = {"avoid_bindings": avoid_refs, "stall_tier": plan_task.difficulty}
                        else:
                            avoid = {"avoid_bindings": avoid_refs, "stall_floor_bindings": ()}
                try:
                    retry_args = {"refused_models": refused_models} if refused_models else {}
                    retry_args.update(self._review_authors(plan_task, goal, planned))
                    # Non-model and review-stall failures avoid earlier faulted reviewers at the
                    # task's own floor rather than bouncing back via higher-tier escalation (#1937).
                    decision = self._resolve_with_review(plan_task, goal=goal,
                                                  failed_binding="" if (refusal or refused_models or unavailable
                                                                        or no_reply or channel_fault or review_stall_retry)
                                                  else failed.binding_ref,
                                                  failed_tier=failed_tier if kind == "model" and not unavailable and not review_stall_retry else 0,
                                                  **avoid, **retry_args)
                except TaskStoreError as exc:
                    if str(exc) == "review_not_independent":
                        self.store.block_model_selection(failed.id, decision=getattr(exc, "decision", {"reason": str(exc)}))
                        self.control_store.refresh_goal_status(goal_id)
                        continue
                    if refusal and str(exc) in {"no_willing_model", "pinned_model_unavailable", "no_runnable_model"}:
                        self.store.block_refused_task(failed.id, refusals=refused_models, decision=getattr(exc, "decision", None))
                        self.control_store.refresh_goal_status(goal_id)
                        continue
                    if unavailable:
                        self.store.block_model_selection(failed.id, decision=getattr(exc, "decision", {"reason": str(exc)}))
                        self.control_store.refresh_goal_status(goal_id)
                        continue
                    events = self.store.get_events(failed.id)
                    last = next((e for e in reversed(events) if e.type == "MODEL_SELECTION_FAILED"), None)
                    if last is None or last.metadata.get("reason") != str(exc):
                        # Record once per failure reason so repeated sweeps do not spam events or
                        # bump tasks.updated_at and defeat _sweep_escalations' repeat interval.
                        self.store.add_event(failed.id, event_type="MODEL_SELECTION_FAILED",
                                             title="Escalation model selection failed",
                                             description=str(exc), metadata={"reason": str(exc)})
                    continue
                target = (role, decision["executor_kind"], decision["binding_ref"])
            elif refusal:
                continue  # legacy role-only routing has no refusal evidence
            elif quota_failure:
                # The account was out of quota, not the agent out of skill: the same role moves to the
                # stand-in the quota guard now picks, never up the ladder. No stand-in: stays BLOCKED.
                try:
                    executor_kind, binding_ref = self.roster_resolver(role)
                except TaskStoreError:
                    continue
                if binding_ref == failed.binding_ref:
                    continue
                target = (role, executor_kind, binding_ref)
            else:
                target = self._stronger_route(role, failed.binding_ref)
            if (target is None and failed.failure_classification == "deterministic_validation_failure"
                    and not any(str(row.get("reason", "")).startswith("failed:deterministic_validation_failure")
                                and row.get("from_role") == row.get("to_role") for row in previous)):
                # No stronger agent: the same one retries once, now seeing which checks failed
                # (functional_feedback reaches it through the context packet).
                target = (role, failed.executor_kind, failed.binding_ref)
            if target is None:
                continue  # no stronger distinct agent: the Goal stays BLOCKED for the Owner
            next_role, executor_kind, binding_ref = target
            # Router avoidance is a preference. Never spend a retry on a denied
            # binding, even after another route failed or the cache expired.
            if ((access and binding_ref == failed.binding_ref)
                    or (previous and self.control_store.denied_step_binding(failed.id, binding_ref))):
                if failed.status == "FAILED":
                    self.store.block_model_selection(failed.id, decision={
                        "reason": "assistant_binding_unavailable", "attempt_classification": failed.failure_classification})
                    self.control_store.refresh_goal_status(goal_id)
                continue
            step = len(previous) + 1
            native = executor_kind in {"codex", "claude_code"}
            try:
                base = self._approved_base(failed)
            except TaskStoreError:
                continue
            if not base and native:
                # The approved plan pinned no base (no checks, no handoff, no native
                # agent), so the failed attempt itself ran against the live HEAD.
                base = repository_base(goal.repository)
            retained = (
                self._retain_recoverable_snapshot(failed)
                if (not miss and not overloaded and not model_review
                    # A wall-clock cut is not the model's failure: the next attempt continues
                    # its tree instead of redoing the work (#1584: 49 calls discarded, 2026-11-28).
                    and (quota_failure or cause in _PLUMBING_RETAIN_CAUSES or cause == "wall_timeout"))
                else None
            )
            if not miss and not (overloaded and snapshot is not None) and retained is None:
                record_attempt_disposition(self.store, failed, reused=False, snapshot_digest="")
            task = self.store.create_task(
                title=self._execution_title(goal, plan_task), repository=goal.repository,
                executor_kind=executor_kind, binding_ref=binding_ref,
                branch=base if research_base or native or miss or overloaded or retained is not None else "",
                permission_profile="AUTONOMOUS_WINDOW", policy_ref=window.policy_id,
                idempotency_key=f"goal:{goal.id}:r{goal.revision}:{plan_task.id}:e{step}",
                orchestration_mode="single",
            )
            if decision is None and (miss or overloaded):
                # The same binding retries: carry its selection evidence (context window,
                # context need, reservation) so the model-specific context check still applies.
                decision = next((event.metadata for event in reversed(self.store.get_events(failed.id))
                                 if event.type == "MODEL_SELECTED"
                                 and event.metadata.get("binding_ref") == failed.binding_ref), None)
            if decision is not None:
                self._record_model_selection(task, decision)
            freeze_contract(self.store, task, goal=goal, plan_task=plan_task, base_commit=base)
            freeze_required_artifacts(self.store, task, goal=goal, plan_task=plan_task)
            freeze_handoff_contract(self.store, task, goal=goal, plan_task=plan_task, base_commit=base)
            from .artifact_handoff import _load_evidence
            repair = _load_evidence(failed, "ReviewRepair", failed.execution_id)
            if repair is not None:
                self.store._bind_artifact_evidence(task.id, category="ReviewRepair", label=task.execution_id,
                                                 document=repair)
            if retained is not None:
                from .functional_validation import digest
                rerouted = binding_ref != failed.binding_ref or executor_kind != failed.executor_kind
                self.store._bind_artifact_evidence(task.id, category=FIXUP, label=task.execution_id,
                    document={"task_id": task.id, "execution_id": task.execution_id,
                              "source_task_id": failed.id, "snapshot_digest": digest(retained),
                              "feedback": retained["feedback"], "rerouted": rerouted})
                record_attempt_disposition(self.store, failed, reused=True, snapshot_digest=digest(retained))
                self.store.add_event(task.id, event_type="VALIDATED", title="Retry with retained workspace changes",
                                     description=retained["feedback"],
                                     metadata={"source_task_id": failed.id, "rerouted": rerouted})
            if overloaded and snapshot is not None:
                from .functional_validation import digest
                self.store._bind_artifact_evidence(task.id, category=FIXUP, label=task.execution_id,
                    document={"task_id": task.id, "execution_id": task.execution_id,
                              "source_task_id": failed.id, "snapshot_digest": digest(snapshot),
                              "feedback": snapshot["feedback"],
                              # The router moved this cut-off tree to another binding on purpose;
                              # restore accepts the binding change only when this says so.
                              "rerouted": stall_route is not None})
                record_attempt_disposition(self.store, failed, reused=True, snapshot_digest=digest(snapshot))
            if overloaded:
                # Events reach the context packet; evidence detail does not.
                feedback = ("The machine stopped your previous attempt (shutdown or closed console)"
                         if cause == EXECUTOR_TERMINATED
                         else "The host was redeployed while your previous attempt ran"
                         if cause == HOST_VERSION_CHANGED
                         else "The connection to the model provider failed" if cause == UPSTREAM_CONNECTION
                         else "Your previous attempt stopped producing output" if host_failure
                         else "The provider was at capacity")
                if stalled:
                    # The status says where the stalled step went and why (#1596).
                    verb, noun = (("lost its upstream connection", "a connection failure")
                                  if cause == UPSTREAM_CONNECTION else ("stalled", "a stall"))
                    self.store.add_event(
                        task.id, event_type="VALIDATED",
                        title=(f"Retry on another binding after {noun}" if stall_route is not None
                               else f"Retry on the same binding after {noun}"),
                        description=(f"{failed.binding_ref} {verb}; retrying on {binding_ref}"
                                     if stall_route is not None else
                                     f"{failed.binding_ref} {verb} and no other binding is eligible "
                                     f"({stall_note}); retrying it after backoff"),
                        metadata={"source_task_id": failed.id, "from_binding": failed.binding_ref,
                                  "binding_ref": binding_ref, "liveness_detail": stall_note,
                                  "liveness_retry": STALL_REROUTED if stall_route is not None
                                  else STALL_NO_ALTERNATIVE})
                self.store.add_event(task.id, event_type="VALIDATED",
                                     title="Retry after an upstream connection failure" if cause == UPSTREAM_CONNECTION
                                     else "Retry after the agent was stopped" if host_failure
                                     else "Retry after provider overload",
                                     description=(snapshot["feedback"] if snapshot is not None else
                                                  feedback + "; your previous attempt was cut "
                                                  "off and is not available. Start from the approved base."),
                                     metadata={"source_task_id": failed.id})
            if miss:
                from .functional_validation import digest
                self.store._bind_artifact_evidence(task.id, category=FIXUP, label=task.execution_id,
                    document={"task_id": task.id, "execution_id": task.execution_id,
                              "source_task_id": failed.id, "snapshot_digest": digest(snapshot),
                              "feedback": snapshot["feedback"]})
                self.store.add_event(task.id, event_type="VALIDATED", title="Contract fix-up required",
                                     description=snapshot["feedback"], metadata={"source_task_id": failed.id})
                record_attempt_disposition(self.store, failed, reused=True, snapshot_digest=digest(snapshot))
            self.control_store.escalate_goal_task(
                goal.id, goal_revision=goal.revision, plan_task_id=plan_task.id, from_task_id=failed.id,
                to_task_id=task.id, from_role=role, to_role=next_role, reason=reason)
            history = (*history, {**retry, "from_task_id": failed.id, "from_role": role, "to_role": next_role})
            outcomes.append({"plan_task_id": plan_task.id, "from_task_id": failed.id, "to_task_id": task.id,
                             "from_role": role, "to_role": next_role, "step": step, "reason": reason})
        if earliest_delay is not None:
            deadlines = self._backoff_deadlines
            while len(deadlines) >= STALL_ROUTES_CHECKED_LIMIT and goal_id not in deadlines:
                del deadlines[next(iter(deadlines))]
            deadlines[goal_id] = max(0.0, earliest_delay)
        if outcomes:
            self.control_store.refresh_goal_status(goal_id)
        return tuple(outcomes)

    def _owner_window_pool(self, goal: Any, window_id: str) -> tuple[Mapping[str, Any], ...] | None:
        """Pool entries this Goal may run on in its window; None when it is not an Owner window.

        The admission receipt's pool for a window with an expiry, the live pool for a
        continuous one (Owner decision 2026-11-17, #1667).
        """
        from .window_pool import goal_window_pool
        try:
            found = goal_window_pool(self.store, goal.id, window_id)
            if found is None:
                return None
            return tuple({**entry, "binding_ref": str(entry["binding_ref"])} for entry in found["pool"])
        except (ValueError, KeyError, TypeError) as exc:
            raise TaskStoreError("owner_retry_window_receipt_invalid") from exc

    def retry_options(self, goal_id: str) -> dict[str, Any]:
        """Read-only: whether the Owner can retry now, the models to pick from, and automatic retries left."""
        goal = self.control_store.get_goal(goal_id)
        options: dict[str, Any] = {"available": False, "reason": "", "revision": goal.revision, "pool": [],
                                   "automatic_retries_left": {}, "routing_retries_left": 0}
        if goal.status == "SUPERSEDED":
            options["reason"] = "goal_source_issue_closed"
            return options
        if goal.orchestration_mode != "agent_team":
            options["reason"] = "owner_retry_not_agent_team"
            return options
        window = self.control_store.get_window(goal.window_id) if goal.window_id else None
        if window is None or window.status != "ACTIVE" or not self.store._conn.execute(
                "SELECT 1 FROM platform_autonomous_windows WHERE id = ? AND julianday(starts_at) <= julianday('now') "
                "AND ((confirmation_mode='OWNER_WINDOW' AND expires_at='') OR julianday(expires_at)>julianday('now'))", (window.id,)).fetchone():
            options["reason"] = "owner_retry_no_active_window"
            return options
        history = self._escalations(goal_id)
        options["routing_retries_left"] = max(0, window.max_retries - _routing_retries_spent(history, patient=window.continuous))
        options["automatic_retries_left"] = {
            str(item.get("id")): max(0, MAX_TRANSIENT_RETRIES - _free_retries_used(history, str(item.get("id"))))
            for item in goal.tasks if isinstance(item, Mapping)}
        try:
            pool = self._owner_window_pool(goal, window.id) or ()
        except TaskStoreError:
            pool = ()  # owner_retry refuses a model pick then; the automatic choice is still offered
        options["pool"] = [{key: str(entry.get(key, "")) for key in ("binding_ref", "model_id", "executor_id")}
                           for entry in pool]
        options["available"] = True
        return options

    def retry_after_upgrade(self, window_id: str, *, host_version: str,
                            authorize: Callable[[Any, Any], bool],
                            limit: int = UPGRADE_RETRY_LIMIT) -> tuple[list[dict[str, Any]], bool]:
        """Once per host version, retry steps a host fault or host gate stopped.

        Reuses :meth:`owner_retry` unchanged (same window pool, budgets, base, review
        and stranded-run safety checks; it spends no ``max_retries``), so nothing new is
        authorized beyond a retry inside the active window. ``authorize`` is the
        coordinator's per-step policy check. An attempt that already ran on this
        version is skipped: only new code can change a host-caused outcome.
        """
        retried: list[dict[str, Any]] = []
        finished = True
        if not host_version:
            return retried, finished
        for goal in self.control_store.list_window_goals(window_id):
            if len(retried) >= limit:
                break
            if goal.orchestration_mode != "agent_team" or goal.status not in {"RUNNING", "BLOCKED"}:
                continue
            if goal.status == "BLOCKED":
                # A crash between a retry's commit and its status refresh leaves a
                # BLOCKED goal over a QUEUED attempt that nothing claims; re-derive it.
                goal = self.control_store.refresh_goal_status(goal.id)
            for link in self.control_store.list_goal_tasks(goal.id):
                if len(retried) >= limit:
                    break
                if int(link["goal_revision"]) != goal.revision or link["status"] not in {"FAILED", "BLOCKED"}:
                    continue
                failed = self.store.get_task(link["task_id"], event_limit=0)
                if not _upgrade_retryable(failed):
                    continue
                with self.store._lock:
                    ran_on = self.store._conn.execute(
                        "SELECT execution_authority_sha FROM durable_runs WHERE task_id = ? "
                        "ORDER BY created_at DESC LIMIT 1", (failed.id,)).fetchone()
                if ran_on is not None and ran_on[0] == host_version:
                    continue
                if self._upgrade_retried(goal, link["plan_task_id"], host_version):
                    continue  # at most one sweep retry per step and host code version
                if not authorize(goal, failed):
                    continue
                try:
                    result = self.owner_retry(
                        goal.id, link["plan_task_id"], expected_revision=goal.revision,
                        expected_source_task_id=failed.id,
                        origin_event={"title": "Retried after host upgrade",
                                      "description": (f"{failed.failure_classification} under earlier host code; "
                                                      f"retried once on {host_version[:12]}"),
                                      "metadata": {"origin": UPGRADE_RETRY_ORIGIN, "host_version": host_version,
                                                   "source_task_id": failed.id,
                                                   "failure_classification": failed.failure_classification}})
                except TaskStoreError as exc:
                    # The same refusals an Owner click would get leave it stopped; one that
                    # may clear by itself leaves the sweep unfinished. Storage faults raise
                    # sqlite3.Error and propagate.
                    if str(exc) not in UPGRADE_RETRY_FINAL_REFUSALS:
                        finished = False
                    continue
                retried.append(result)
                goal = self.control_store.get_goal(goal.id)  # the retry refreshed its status
        return retried, finished and len(retried) < limit

    def _upgrade_retried(self, goal: Any, plan_task_id: str, host_version: str) -> bool:
        """Whether a sweep on this host code already retried this step (durable, per step)."""
        for row in self.control_store.list_task_escalations(goal.id):
            if (int(row["goal_revision"]) != goal.revision or row["plan_task_id"] != plan_task_id
                    or row["reason"] != OWNER_RETRY_REASON):
                continue
            if any(event.type == "VALIDATED" and event.metadata.get("origin") == UPGRADE_RETRY_ORIGIN
                   and event.metadata.get("host_version") == host_version
                   for event in self.store.get_events(row["to_task_id"])):
                return True
        return False

    def owner_reconcile_operation(self, operation_id: str, *, reason: str, requested_by: str = "") -> dict[str, Any]:
        """Owner/supervisor settles one PENDING external operation that evidence cannot settle (#1597).

        Same authority as ``owner_retry``: the attempt's Goal must be in an active window.
        Only a PENDING operation of a stopped attempt (FAILED, BLOCKED or INTERRUPTED) with
        no live durable lease or coordinator claim qualifies, so nothing can still be
        running it. It settles as a failure, never a success: no result is invented and
        nothing binds from it. One event records who decided and why; the step then
        retries through the normal path (``retry_step``).
        """
        reason_text = " ".join(str(reason or "").split())[:300]
        who = " ".join(str(requested_by or "").split())[:120] or "supervisor"
        if not reason_text:
            raise TaskStoreError("owner_reconcile_reason_required")
        with self.store._lock:
            row = self.store._conn.execute(
                "SELECT * FROM durable_external_operations WHERE operation_id = ?", (operation_id,)).fetchone()
        if row is None:
            raise TaskStoreError("owner_reconcile_operation_not_found")
        row = dict(row)
        if row["state"] != "PENDING":
            raise TaskStoreError("owner_reconcile_operation_settled")
        task = self.store.get_task(row["task_id"])
        if task.status not in {"FAILED", "BLOCKED", "INTERRUPTED"}:
            raise TaskStoreError("owner_reconcile_task_not_stopped")
        goal_id = self.control_store.goal_id_for_task(task.id)
        goal = self.control_store.get_goal(goal_id) if goal_id else None
        window = self.control_store.get_window(goal.window_id) if goal is not None and goal.window_id else None
        if window is None or window.status != "ACTIVE":
            raise TaskStoreError("owner_reconcile_no_active_window")
        with self.store._lock:
            refusal = _stranded_source_refusal(self.store._conn, task.id)
        if refusal not in {"", "external_operation_unresolved"}:
            raise TaskStoreError(f"owner_reconcile_{refusal}")  # the old run may still be executing
        # The event comes first: a failed settle can be repeated without losing who decided it.
        self.store.add_event(task.id, event_type="VALIDATED", title="Operation reconciled by the Owner",
                             description=(f"{row['operation_key']} {operation_id} settled as a failure by {who}: "
                                          f"{reason_text}"),
                             metadata={"reason": "owner_reconciled_operation", "operation_id": operation_id,
                                       "operation_key": row["operation_key"], "requested_by": who,
                                       "owner_reason": reason_text, "task_status": task.status})
        self.store._reconcile_external_operation(operation_id=operation_id, external_operation_id="",
                                                 result_state="failure")
        return {"operation_id": operation_id, "task_id": task.id, "goal_id": goal_id, "state": "RECONCILED",
                "result_state": "failure", "requested_by": who}

    def owner_retry(self, goal_id: str, plan_task_id: str, *, expected_revision: int,
                    binding_ref: str = "", expected_source_task_id: str = "",
                    origin_event: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Owner decision 2026-11-12 A: the Owner retries a stopped plan step in the Goal's active window.

        The model is the router's choice (``binding_ref`` empty) or one the Owner picks;
        either must be in the window's confirmed pool. The retry starts from the approved
        base, counts against the window's task count and tokens when it starts, never
        spends ``max_retries`` and never widens the window. No active window: refused.
        """
        if self.stop_if_source_closed(goal_id, fresh=True):
            raise TaskStoreError("goal_source_issue_closed")
        goal = self.control_store.get_goal(goal_id)
        if goal.revision != expected_revision:
            raise TaskStoreError("goal_revision_conflict")
        if goal.orchestration_mode != "agent_team":
            raise TaskStoreError("owner_retry_not_agent_team")  # only planned steps have attempts to retry
        research_base = self.research_source_base(goal)
        if not goal.window_id:
            raise TaskStoreError("owner_retry_no_active_window")
        window = self.control_store.get_window(goal.window_id)
        if window.status != "ACTIVE" or not self.store._conn.execute(
                "SELECT 1 FROM platform_autonomous_windows WHERE id = ? AND julianday(starts_at) <= julianday('now') "
                "AND ((confirmation_mode='OWNER_WINDOW' AND expires_at='') OR julianday(expires_at)>julianday('now'))", (window.id,)).fetchone():
            raise TaskStoreError("owner_retry_no_active_window")
        planned = {item.id: item for item in (self._normalize_task(raw, seq=seq) for seq, raw in enumerate(goal.tasks))}
        plan_task = planned.get(plan_task_id)
        link = next((row for row in self.control_store.list_goal_tasks(goal_id)
                     if row["plan_task_id"] == plan_task_id and int(row["goal_revision"]) == goal.revision), None)
        if plan_task is None or link is None:
            raise TaskStoreError("owner_retry_step_not_found")
        if expected_source_task_id and link["task_id"] != expected_source_task_id:
            # The caller judged a specific attempt; a newer one is not its to retry.
            raise TaskStoreError("owner_retry_step_not_stopped")
        if plan_task.validation_command_id:
            raise TaskStoreError("owner_retry_host_check")  # host validation is not model work
        # INTERRUPTED is Owner-retryable when nothing of the old run can still be
        # live or unresolved: a redeploy can strand an in-flight run whose durable
        # resume then refuses on the old code identity (#1515).
        if link["status"] not in {"FAILED", "BLOCKED", "INTERRUPTED"}:
            raise TaskStoreError("owner_retry_step_not_stopped")
        failed = self.store.get_task(link["task_id"])
        if _stranded_source(failed):
            self._settle_abandoned_local_executions(failed)
            with self.store._lock:
                refusal = _stranded_source_refusal(self.store._conn, failed.id)
            if refusal:
                raise TaskStoreError(f"owner_retry_{refusal}")
        if _explicit_cleanup_uncertainty(failed):
            raise TaskStoreError("owner_retry_cleanup_unconfirmed")  # the host skips these too
        if self._review_intent_hold(failed, plan_task):
            raise TaskStoreError("owner_retry_review_unresolved")  # never authorize a second reviewer call
        entries = self._owner_window_pool(goal, window.id)
        pool = None if entries is None else {entry["binding_ref"] for entry in entries}
        binding_ref = str(binding_ref or "").strip()
        if binding_ref and pool is None:
            raise TaskStoreError("owner_retry_model_choice_unavailable")  # no Owner-confirmed pool to pick from
        if binding_ref and binding_ref not in pool:
            raise TaskStoreError("owner_retry_model_outside_window")
        history = self._escalations(goal_id)
        previous = [row for row in history if row["plan_task_id"] == plan_task.id]
        role = previous[-1]["to_role"] if previous else (plan_task.agent_role or DEFAULT_AGENT_ROLE)
        decision = None
        if self.task_resolver is not None:
            # The Owner's pick is a pin, so the router still checks it is runnable and records its evidence.
            routed_goal = replace(goal, binding_ref=binding_ref) if binding_ref else goal
            decision = self._resolve_with_review(plan_task, goal=routed_goal, failed_binding="",
                                          **self._review_authors(plan_task, goal, planned))
            if binding_ref and decision.get("binding_ref") != binding_ref:
                raise TaskStoreError("owner_retry_model_unavailable")
            if pool is not None and decision["binding_ref"] not in pool:
                raise TaskStoreError("owner_retry_no_model_in_window")
            binding_ref, executor_kind = decision["binding_ref"], decision["executor_kind"]
        elif binding_ref:
            raise TaskStoreError("owner_retry_model_choice_unavailable")
        elif self.roster_resolver is not None:
            executor_kind, binding_ref = self.roster_resolver(role)
            if pool is not None and binding_ref not in pool:
                raise TaskStoreError("owner_retry_no_model_in_window")
        else:
            raise TaskStoreError("owner_retry_no_model_in_window")
        native = executor_kind in {"codex", "claude_code"}
        base = self._approved_base(failed)
        if not base and native:
            base = repository_base(goal.repository)
        step = len(previous) + 1
        from .contract_recovery import record_attempt_disposition
        # Routing ran outside the write lock; re-check that nothing (the host's own
        # escalation, a second click) moved this step on before creating the attempt.
        with self.store._lock:
            owns_transaction = not self.store._conn.in_transaction
            if owns_transaction:
                self.store._conn.execute("BEGIN IMMEDIATE")
            try:
                current = next((row for row in self.control_store.list_goal_tasks(goal_id)
                                if row["plan_task_id"] == plan_task_id
                                and int(row["goal_revision"]) == goal.revision), None)
                source = self.store.get_task(failed.id)
                if (current is None or current["task_id"] != failed.id
                        or current["status"] not in {"FAILED", "BLOCKED", "INTERRUPTED"}
                        or source.status != failed.status
                        or self.control_store.get_goal(goal_id).revision != goal.revision):
                    raise TaskStoreError("owner_retry_step_not_stopped")
                if _stranded_source(source):
                    # Re-checked inside the write transaction: a resume or call that
                    # started while routing ran cannot be overtaken by the new attempt.
                    refusal = _stranded_source_refusal(self.store._conn, source.id)
                    if refusal:
                        raise TaskStoreError(f"owner_retry_{refusal}")
                if source.status == "INTERRUPTED":
                    # Close the stranded attempt in the same transaction, conditional on
                    # it still being INTERRUPTED, so it is never resumed beside its replacement.
                    now = _utc_now()
                    closed = self.store._conn.execute(
                        "UPDATE tasks SET status = 'FAILED', failure_classification = ?, failure_detail = ?, "
                        "failure_at = ?, updated_at = ? WHERE id = ? AND status = 'INTERRUPTED'",
                        (OWNER_RETRY_SUPERSEDED, "interrupted attempt superseded by an Owner retry",
                         now, now, source.id)).rowcount
                    if closed != 1:
                        raise TaskStoreError("owner_retry_step_not_stopped")
                    self.store._append_event(
                        task_id=source.id, event_type="EXECUTOR_FINISHED", title="Interrupted attempt superseded",
                        description=f"failure_classification={OWNER_RETRY_SUPERSEDED}", raw_log="",
                        metadata={"failure_classification": OWNER_RETRY_SUPERSEDED, "reason": OWNER_RETRY_REASON})
                    failed = self.store.get_task(source.id)
                non_review_step = (plan_task.kind != "review"
                                   and not model_review_input(failed))
                retained = self._retain_recoverable_snapshot(failed) if non_review_step else None
                if retained is not None:
                    from .functional_validation import digest
                    record_attempt_disposition(self.store, failed, reused=True, snapshot_digest=digest(retained))
                else:
                    record_attempt_disposition(self.store, failed, reused=False, snapshot_digest="")
                task = self.store.create_task(
                    title=self._execution_title(goal, plan_task), repository=goal.repository,
                    executor_kind=executor_kind, binding_ref=binding_ref,
                    branch=base if research_base or native or retained is not None else "",
                    permission_profile="AUTONOMOUS_WINDOW", policy_ref=window.policy_id,
                    idempotency_key=f"goal:{goal.id}:r{goal.revision}:{plan_task.id}:e{step}",
                    orchestration_mode="single",
                )
                if decision is not None:
                    self._record_model_selection(task, decision)
                freeze_contract(self.store, task, goal=goal, plan_task=plan_task, base_commit=base)
                freeze_required_artifacts(self.store, task, goal=goal, plan_task=plan_task)
                freeze_handoff_contract(self.store, task, goal=goal, plan_task=plan_task, base_commit=base)
                # A retried review repair keeps its findings and restored input, as the host's own retry does,
                # so the repaired work still goes back to a fresh review.
                from .artifact_handoff import _load_evidence
                repair = _load_evidence(failed, "ReviewRepair", failed.execution_id)
                if repair is not None:
                    self.store._bind_artifact_evidence(task.id, category="ReviewRepair", label=task.execution_id,
                                                     document=repair)
                if retained is not None:
                    from .contract_recovery import FIXUP
                    from .functional_validation import digest
                    rerouted = binding_ref != failed.binding_ref or executor_kind != failed.executor_kind
                    self.store._bind_artifact_evidence(task.id, category=FIXUP, label=task.execution_id,
                        document={"task_id": task.id, "execution_id": task.execution_id,
                                  "source_task_id": failed.id, "snapshot_digest": digest(retained),
                                  "feedback": retained["feedback"], "rerouted": rerouted})
                    self.store._append_event(
                        task_id=task.id, event_type="VALIDATED", title="Retry with retained workspace changes",
                        description=retained["feedback"], raw_log="",
                        metadata={"source_task_id": failed.id, "rerouted": rerouted})
                self.control_store.escalate_goal_task(
                    goal.id, goal_revision=goal.revision, plan_task_id=plan_task.id, from_task_id=failed.id,
                    to_task_id=task.id, from_role=role, to_role=role, reason=OWNER_RETRY_REASON)
                if origin_event is not None:
                    # Committed with the attempt it marks: an automatic retry is never left unmarked.
                    self.store._append_event(
                        task_id=task.id, event_type="VALIDATED", title=str(origin_event["title"]),
                        description=str(origin_event["description"]), raw_log="",
                        metadata=dict(origin_event["metadata"]))
                if owns_transaction:
                    self.store._conn.execute("COMMIT")
            except BaseException:
                if owns_transaction:
                    self.store._conn.execute("ROLLBACK")
                raise
        self.control_store.refresh_goal_status(goal_id)
        return {"plan_task_id": plan_task.id, "from_task_id": failed.id, "to_task_id": task.id,
                "binding_ref": binding_ref, "executor_kind": executor_kind, "step": step,
                "reason": OWNER_RETRY_REASON}

    def _record_model_selection(self, task: Any, decision: Mapping[str, Any]) -> None:
        if any(event.type == "MODEL_SELECTED" for event in self.store.get_events(task.id)):
            return
        self.store.add_event(task.id, event_type="MODEL_SELECTED", title="Model selected",
                             description=f"{decision['binding_ref']}: {decision['reason']}", metadata=decision)

    def _escalations(self, goal_id: str) -> tuple[dict[str, Any], ...]:
        """The goal's escalation rows, each "failed:<class>" row with its attempt's honest cause."""
        rows = []
        for row in self.control_store.list_task_escalations(goal_id):
            row = dict(row)
            if str(row.get("reason") or "").startswith("failed:"):
                try:
                    attempt = self.store.get_task(row["from_task_id"], event_limit=0)
                    row["cause"] = _attempt_failure_cause(attempt)
                except (TaskStoreError, KeyError):
                    row["cause"] = ""
            rows.append(row)
        return tuple(rows)

    def _retain_recoverable_snapshot(self, failed: Any) -> dict[str, Any] | None:
        """Retain or reuse a restorable non-empty worktree snapshot on FAILED attempts."""
        if failed.status != "FAILED":
            return None
        from .contract_recovery import (
            attempt_worktree,
            failed_snapshot,
            git_output,
            load_input_binding,
            require_reviewable_patch,
            retain_interrupted_tree,
            safe_recovery_tree,
        )
        try:
            workspace = resolve_repository_workspace(failed.repository)
            root = getattr(workspace, "repo_dir", None)
            if root is None:
                return None
            try:
                snapshot = failed_snapshot(failed, root=root)
            except (TaskStoreError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                worktree = attempt_worktree(self.store, failed)
                if worktree is None:
                    return None
                snapshot = retain_interrupted_tree(self.store, failed.id, worktree=worktree)
            if not snapshot.get("changed_paths"):
                return None
            base = snapshot["base_commit"]
            source_input = load_input_binding(failed)
            predecessor = source_input["producer"] if source_input else None
            apply_base = predecessor["commit"] if predecessor else base
            expected_tree = git_output(root, "rev-parse", f"{apply_base}^{{tree}}")
            if predecessor and (expected_tree != predecessor["tree"]
                    or git_output(root, "merge-base", apply_base, snapshot["head"]) != apply_base):
                return None
            recovery_tree = safe_recovery_tree(root, apply_base, snapshot["tree"])
            paths = tuple((load_contract(failed) or {}).get("allowed_paths", ()))
            require_reviewable_patch(root, base, recovery_tree, allowed_paths=paths, scope_base=apply_base)
        except (TaskStoreError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return None
        return snapshot

    def _approved_base(self, failed: Any) -> str:
        """The base the Goal's launch froze for this task, never the repository's current HEAD."""
        bases = {contract["base_commit"] for contract in (load_contract(failed), load_handoff_contract(failed))
                 if contract is not None}
        if failed.executor_kind in {"codex", "claude_code"} and re.fullmatch(r"[0-9a-f]{40}", failed.branch or ""):
            bases.add(failed.branch)
        try:
            goal_id = self.control_store.goal_id_for_task(failed.id)
        except TaskStoreError as exc:
            if str(exc) != f"goal_link_not_found:{failed.id}":
                raise
        else:
            source = self.control_store.research_goal_source(goal_id)
            if source is not None:
                bases.add(self.research_source_base(self.control_store.get_goal(goal_id)))
                if failed.branch:
                    bases.add(failed.branch)
        if len(bases) > 1:
            raise TaskStoreError("escalation_base_ambiguous")
        return next(iter(bases), "")

    def _stronger_route(self, role: str, current_binding: str) -> tuple[str, str, str] | None:
        """Next role up the ladder whose agent differs from the one that failed."""
        next_role = ESCALATION_LADDER.get(role)
        while next_role is not None:
            try:
                executor_kind, binding_ref = self.roster_resolver(next_role)
            except TaskStoreError:
                executor_kind, binding_ref = "", ""
            if binding_ref and binding_ref != current_binding and executor_kind in {"opencode", "codex", "claude_code"}:
                return next_role, executor_kind, binding_ref
            next_role = ESCALATION_LADDER.get(next_role)
        return None

    def list(self, *, limit: int = 100) -> list[dict[str, Any]]:
        goals = self.control_store.list_goals(limit=limit)
        payload: list[dict[str, Any]] = []
        for goal in goals:
            payload.append(self._response_snapshot(goal.id, forecast=False))
        return payload

    def list_page(self, *, limit: int = 100, cursor: str | None = None) -> dict[str, Any]:
        goals, total, next_cursor = self.control_store.list_goals_page(limit=limit, cursor=cursor)
        return {
            "goals": [self._response_snapshot(goal.id, forecast=False) for goal in goals],
            "total": total,
            "next_cursor": next_cursor,
        }

    def detail(self, goal_id: str) -> dict[str, Any]:
        return self._response_snapshot(goal_id)

    def timeline_snapshot(self, goal_id: str) -> dict[str, Any]:
        """The goal response without the routing forecast (the timeline is polled)."""
        return self._response_snapshot(goal_id, forecast=False)

    def _response_snapshot(self, goal_id: str, *, forecast: bool = True) -> dict[str, Any]:
        """Build one coherent goal response after durable status reconciliation.

        The quota forecast routes every task across the whole binding catalog.
        Lists are polled, so they carry ``quota_fit: None``; the detail view
        computes the forecast after the store lock is released, so a slow
        forecast can never hold up task execution.
        """

        response, goal = self._locked_snapshot(goal_id)
        if forecast and goal.tasks:
            response["quota_fit"] = self._quota_fit(goal, self._normalize_tasks(goal.tasks))
        response["generated_at"] = _goal_generated_at()
        return response

    def _locked_snapshot(self, goal_id: str) -> tuple[dict[str, Any], GoalRecord]:
        with self.store._lock:
            conn = self.store._conn
            owns_transaction = not conn.in_transaction
            if owns_transaction:
                # Reconciliation may update the Goal: obtain the write lock before
                # reading, including against other TaskStore connections.
                conn.execute("BEGIN IMMEDIATE")
            else:
                conn.execute("SAVEPOINT goal_response_snapshot")
            try:
                goal = self.control_store.refresh_goal_status(goal_id)
                history = self._escalations(goal_id)
                links = [
                    self._task_link_evidence(goal, link, history=history)
                    for link in self.control_store.list_goal_tasks(goal_id)
                ]
                if links:
                    statuses = {str(link["status"]) for link in links}
                    status = ("COMPLETED" if statuses <= {"READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE"}
                              else "BLOCKED" if statuses & {"FAILED", "BLOCKED", "CANCELLED"}
                              else "RUNNING")
                    if status != goal.status:
                        # Preserve coherence if an enclosing in-process operation
                        # changed a Task during reconciliation on this connection.
                        goal = self.control_store.refresh_goal_status(goal_id)
                response = goal_to_dict(goal, links=links)
                local = self.control_store.local_goal_source(goal.id)
                if local:
                    response["local_source"] = local
                if goal.status == "BLOCKED" and len(links) == 1 and not history:
                    recovery = self.desktop_recovery(goal, self.store.get_task(links[0]["task_id"], event_limit=0))
                    if recovery:
                        response["assistant_recovery"] = recovery
                outlooks = {link["plan_task_id"]: link["review_outlook"] for link in links if link.get("review_outlook")}
                if outlooks:
                    response["review_outlook"] = outlooks
                response["quota_fit"] = None
                response["account_accounting"] = self.control_store.account_budget_summary(goal.window_id) if goal.window_id else {}
                conn.execute("COMMIT" if owns_transaction else "RELEASE goal_response_snapshot")
                return response, goal
            except BaseException:
                if owns_transaction:
                    conn.execute("ROLLBACK")
                else:
                    conn.execute("ROLLBACK TO goal_response_snapshot")
                    conn.execute("RELEASE goal_response_snapshot")
                raise

    def desktop_recovery(self, goal, task) -> dict | None:
        """Both the task and goal pages must offer the same settled, one-step handoff."""
        from .local_drafts import draft_record, settled_desktop_task
        control = self.control_store
        with self.store._lock:
            if (goal.status not in {"RUNNING", "BLOCKED"} or not goal.window_id
                    or goal.orchestration_mode not in {"single", "agent_team"}
                    or task.status not in {"BLOCKED", "FAILED"} or task.orchestration_mode != "single"
                    or task.executor_kind not in {"codex", "claude_code"}
                    or _explicit_cleanup_uncertainty(task) or not control.single_run_for_task(task.id, settled=True)
                    or not settled_desktop_task(control, goal.window_id, task.id)
                    or _stranded_source_refusal(self.store._conn, task.id)
                    or len(goal.tasks) != 1 or tuple(goal.acceptance_criteria) != self._derive_acceptance(goal.objective)
                    or self._normalize_tasks(goal.tasks) != self._derive_tasks(goal, goal.acceptance_criteria)):
                return None
            issue = assistant_access_issue(task.failure_classification, task.failure_detail)
            if task.failure_classification in {"desktop_interrupted", "desktop_stopped"}:
                issue = "stopped" if task.failure_classification == "desktop_stopped" else "interrupted"
            offer = {"issue": issue or "unfinished", "task_id": task.id}
            draft = draft_record(task)
            if draft and (draft["draft_tree"] or issue in {"stopped", "interrupted"}):
                offer.update(source_task_id=task.id, file_count=len(draft["paths"]))
            elif issue and not task.changed_files and (draft or not self.store._conn.execute(
                    "SELECT 1 FROM durable_runs WHERE task_id=? AND worktree_path<>''", (task.id,)).fetchone()):
                local = control.local_goal_source(goal.id)
                if local:
                    offer["source_task_id"] = local["source_task_id"]
            else:
                return None
            if goal.orchestration_mode == "agent_team":
                offer.update(failed_executor=task.executor_kind, failed_binding=task.binding_ref)
            return offer

    def _failure_view(self, task: Any) -> dict[str, Any] | None:
        """Why a finished task stopped: its class plus the host's own last explanation."""
        if task.status not in _STOPPED_TASK_STATUSES:
            return None
        reason = self.store.latest_events(task.id, types=_FAILURE_EVENT_TYPES)
        message = ""
        if reason:
            message = reason[0]["title"]
            if reason[0]["description"]:
                message += ": " + reason[0]["description"]
        return {"classification": task.failure_classification or "",
                "detail": (task.failure_detail or "")[:400], "message": message[:400]}

    def _attempt_history(self, task: Any, plan_task_id: str,
                         history: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Earlier attempts of this plan task, oldest first (escalations keep them in place)."""
        previous = {row["to_task_id"]: row for row in history if row["plan_task_id"] == plan_task_id}
        chain: list[dict[str, Any]] = []
        current = task.id
        while current in previous and len(chain) < _MAX_ATTEMPTS_SHOWN:
            row = previous[current]
            try:
                earlier = self.store.get_task(str(row["from_task_id"]), event_limit=0)
            except TaskStoreError:
                break
            chain.append({
                "task_id": earlier.id, "status": earlier.status,
                "executor_kind": earlier.executor_kind, "binding_ref": earlier.binding_ref,
                "updated_at": earlier.updated_at, "retry_reason": str(row.get("reason") or ""),
                "failure": self._failure_view(earlier),
            })
            current = earlier.id
        return list(reversed(chain))

    def _task_link_evidence(self, goal: GoalRecord, link: Mapping[str, Any], *,
                            history: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
        task = self.store.get_task(str(link["task_id"]), event_limit=0)
        proof = functional_evidence(task)
        try:
            contract = load_contract(task)
            # In a multi-agent team each task runs on its role's executor, not the goal default.
            executor_matches = (task.executor_kind in {"opencode", "codex", "claude_code"}
                                if goal.orchestration_mode == "agent_team"
                                else task.executor_kind == goal.executor_kind)
            matches = (task.repository == goal.repository and executor_matches
                       and (contract is None or (
                           contract["goal_id"] == goal.id
                           and contract["goal_revision"] == goal.revision == link["goal_revision"]
                           and contract["goal_artifact_digest"] == goal.artifact_digest
                           and contract["plan_task_id"] == link["plan_task_id"])))
        except TaskStoreError:
            matches = False
        if not matches:
            proof = {"status": "UNVERIFIED", "verified": False,
                     "reason": "goal_functional_contract_mismatch"}
        publication = self.control_store.get_publication(task.id)
        if publication is not None and publication.repository != task.repository:
            publication = None
        blocked = ""
        if goal.window_id and publication is None and task.status == "READY_FOR_REVIEW":
            plan_task_id = str(link["plan_task_id"])
            blocked = publication_blocker(goal.tasks, plan_task_id)
            if not blocked and plan_task_id in published_plan_tasks(goal.tasks):
                try:
                    accepted = _load_evidence(task, ACCEPTED_CATEGORY, task.execution_id)
                except TaskStoreError:
                    accepted = None
                if accepted is None:
                    blocked = "functional_validation_not_accepted"
        selection = next((event.metadata for event in reversed(self.store.get_events(task.id))
                          if event.type == "MODEL_SELECTED" and event.metadata.get("binding_ref") == task.binding_ref), {})
        from .local_drafts import desktop_stop_state
        stop = desktop_stop_state(self.store, task) if task.status == "RUNNING" else ""
        return {
            **({"review_outlook": selection["review_outlook"]} if selection.get("review_outlook") else {}),
            **({"desktop_stop": stop} if stop else {}),
            **link, "executor_kind": task.executor_kind, "binding_ref": task.binding_ref,
            "functional_validation": proof,
            "publication": publication_projection(publication),
            # #1462: a finished task the host will not publish says why.
            "publication_blocked": blocked,
            # What the user needs at a glance: the newest event, why it stopped, earlier tries.
            "activity": next(iter(self.store.latest_events(task.id)), None),
            "failure": self._failure_view(task),
            "attempts": self._attempt_history(task, str(link["plan_task_id"]), history),
        }

    @staticmethod
    def _title_from_objective(objective: str) -> str:
        clean = re.sub(r"\s+", " ", objective).strip()
        return (clean[:77] + "...") if len(clean) > 80 else clean

    @staticmethod
    def _clean_lines(values: Sequence[str]) -> tuple[str, ...]:
        return tuple(str(value).strip() for value in values if str(value).strip())

    @staticmethod
    def _derive_acceptance(objective: str) -> tuple[str, ...]:
        return (
            f"The requested outcome is demonstrably delivered: {objective.strip()}",
            "Relevant deterministic checks pass on the exact implementation head.",
            "Changed paths and external operations remain inside the active policy.",
        )

    @staticmethod
    def _derive_tasks(goal: GoalRecord, criteria: Sequence[str]) -> tuple[PlannedTask, ...]:
        return (GoalService._default_task(goal, criteria, is_offline_app(goal.repository)),)

    @staticmethod
    def _default_task(goal: GoalRecord, criteria: Sequence[str], offline: bool) -> PlannedTask:
        acceptance = "; ".join(criteria)
        app = ""
        if offline:
            from .local_apps import APP_INSTRUCTION
            app = APP_INSTRUCTION + " "
        return PlannedTask(
            id="T001",
            title="Analyze, implement, and verify the goal",
            instruction=(
                f"Inspect {goal.repository} and analyze this objective before editing: {goal.objective}. {app}"
                "Implement the smallest complete approved outcome by reusing mature repository capabilities "
                "and preserving the existing architecture. Keep analysis, implementation, and verification "
                "inside this same runtime Task and prepared worktree. Verify the exact implementation artifact "
                "and diff produced by the coder; do not reconstruct or validate an independent repository "
                "baseline. Run the relevant deterministic checks and produce reviewable evidence against these "
                f"acceptance criteria: {acceptance}"
            ),
        )

    def _normalize_tasks(self, tasks: Sequence[Mapping[str, Any]]) -> tuple[PlannedTask, ...]:
        if not tasks or len(tasks) > 50:
            raise TaskStoreError("goal_tasks_count_invalid")
        result = tuple(self._normalize_task(item, seq=index) for index, item in enumerate(tasks))
        ids = {item.id for item in result}
        if len(ids) != len(result):
            raise TaskStoreError("duplicate_plan_task_id")
        for item in result:
            if item.id in item.dependencies or any(dep not in ids for dep in item.dependencies):
                raise TaskStoreError(f"invalid_plan_task_dependencies:{item.id}")
        graph = {item.id: item.dependencies for item in result}
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(task_id: str) -> None:
            if task_id in visiting:
                raise TaskStoreError("cyclic_plan_task_dependencies")
            if task_id in visited:
                return
            visiting.add(task_id)
            for dependency in graph[task_id]:
                visit(dependency)
            visiting.remove(task_id)
            visited.add(task_id)

        for task_id in graph:
            visit(task_id)
        validate_plan_inputs(result)
        return result

    @staticmethod
    def _normalize_task(raw: Mapping[str, Any], *, seq: int) -> PlannedTask:
        task_id = str(raw.get("id", f"T{seq + 1:03d}")).strip()
        title = str(raw.get("title", "")).strip()
        instruction = str(raw.get("instruction", "")).strip()
        dependencies = tuple(str(value).strip() for value in raw.get("dependencies", ()) if str(value).strip())
        capability = str(raw.get("capability", "execute_task")).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", task_id) or not title or not instruction:
            raise TaskStoreError("invalid_plan_task")
        if capability not in {"execute_task", "validate_task"}:
            raise TaskStoreError(f"unsupported_plan_task_capability:{capability}")
        checks = normalize_checks(raw.get("validation_checks", ()))
        allowed_paths = normalize_allowed_paths(raw.get("allowed_paths", ()))
        raw_signals = raw.get("difficulty_signals")
        if raw_signals is None:
            difficulty_signals = None
        elif isinstance(raw_signals, Mapping):
            difficulty_signals = dict(raw_signals)
        else:
            raise TaskStoreError("invalid_plan_task_difficulty_signals")
        artifact_input = normalize_input(raw.get("artifact_input"))
        command = raw.get("validation_command_id", "")
        if (not isinstance(command, str) or (command and
                (command != "git_diff_check" or capability != "validate_task" or artifact_input or checks))):
            raise TaskStoreError("unsupported_standalone_validation_command")
        required_artifacts = normalize_required_artifacts(raw.get("required_artifacts", ()))
        if required_artifacts and (capability != "execute_task" or checks or artifact_input or command):
            raise TaskStoreError("required_artifacts_require_standalone_execution")
        agent_role = str(raw.get("agent_role", "") or "").strip()
        if agent_role and agent_role not in AGENT_TASK_ROLES:
            raise TaskStoreError(f"unsupported_agent_role:{agent_role}")
        verifiability = str(raw.get("verifiability", "") or "").strip().lower()
        if verifiability not in {"", "high", "medium", "low"}:
            raise TaskStoreError("invalid_plan_task_verifiability")
        change_risk = str(raw.get("change_risk", "") or "").strip().upper()
        if change_risk not in {"", "R0", "R1", "R2", "R3"}:
            raise TaskStoreError("invalid_plan_task_change_risk")
        try:
            difficulty, kind = task_traits(raw)
            context_need, needs = requirements(raw)
        except ValueError as exc:
            raise TaskStoreError(str(exc)) from exc
        if kind == "review" or agent_role == "reviewer":
            if artifact_input is None:
                raise TaskStoreError("model_review_artifact_input_required")
            capability = "validate_task"
        if allowed_paths and (capability != "execute_task" or not checks):
            raise TaskStoreError("plan_path_scope_requires_functional_execution")
        return PlannedTask(
            id=task_id,
            title=title,
            instruction=instruction,
            dependencies=dependencies,
            capability=capability,
            validation_checks=checks,
            artifact_input=artifact_input,
            validation_command_id=command,
            agent_role=agent_role,
            difficulty=difficulty,
            kind=kind,
            context_need=context_need,
            needs=needs,
            required_artifacts=required_artifacts,
            allowed_paths=allowed_paths,
            difficulty_signals=difficulty_signals,
            verifiability=verifiability,
            change_risk=change_risk,
        )

    @staticmethod
    def _execution_title(goal: GoalRecord, task: PlannedTask) -> str:
        authorization = ("\n\nSecurity simulation scope: Owner-authorized research on locally hosted or open models "
                         "in the Owner research environment. No third-party system is targeted. "
                         "Perform only the authorized scope described below."
                         if "security_simulation" in task.needs else "")
        return (f"[{goal.title}] {task.id} {task.title}{authorization}\n\n{task.instruction}"
                + GoalService._execution_scope(task))

    @staticmethod
    def _execution_scope(task: PlannedTask) -> str:
        from .functional_validation import validation_guidance
        guidance = validation_guidance(task.validation_checks)
        paths = getattr(task, "allowed_paths", ())

        def target_names(items: Sequence[str]) -> str:
            return ", ".join("the repository root" if item == "." else item for item in items)

        targets = target_names(guidance["targets"])
        validation = ""
        if targets:
            if paths:
                from reverse_agent.executor_neutral.core import _path_allowed
                run_only, editable, partial = [], [], []
                for target in guidance["targets"]:
                    if _path_allowed(target, paths):
                        editable.append(target)
                    elif target.endswith(".py"):
                        # A descendant rule never grants edits to the test file itself.
                        run_only.append(target)
                    elif f"{target}/**" in paths:
                        editable.append(f"files under {target}")
                    elif target == "." or any(path.startswith(f"{target}/") for path in paths):
                        partial.append(target)
                    else:
                        run_only.append(target)
                validation = f"\n\nRun the approved validation using {targets}."
                if run_only:
                    validation += ("\nOutside allowed_paths, run existing tests only. "
                                   f"Leave {', '.join(run_only)} unchanged.")
                if editable:
                    validation += f"\nInside allowed_paths, you may edit or create {', '.join(editable)}."
                if partial:
                    validation += (f"\nUnder {target_names(partial)}, you may edit or create only files covered by "
                                   "allowed_paths. Leave files outside allowed_paths unchanged.")
            elif getattr(task, "capability", "") == "validate_task":
                validation = (f"\n\nRun the approved validation using {targets}. "
                              "Do not modify any files.")
            else:
                validation = f"\n\nyour tests must be in exactly these files: {targets}"
        scope = "\n\nModify only the approved paths " + ", ".join(paths) + "." if paths else ""
        return validation + scope

    @staticmethod
    def _render_spec(goal: GoalRecord, criteria: Sequence[str]) -> str:
        acceptance = "\n".join(f"- {criterion}" for criterion in criteria)
        return (
            f"# Specification: {goal.title}\n\n"
            f"## Objective\n\n{goal.objective}\n\n"
            f"## Repository\n\n`{goal.repository}`\n\n"
            f"## Acceptance criteria\n\n{acceptance}\n"
        )

    def _quota_fit(self, goal, tasks):
        if self.quota_forecaster is None:
            return {"status": "UNKNOWN", "uncertain": True, "forecast_only": True,
                    "availability_guaranteed": False, "accounts": {}}
        return self.quota_forecaster(goal, tasks)

    @staticmethod
    def _compact_quota_fit_for_plan(fit: Mapping[str, Any], *, _depth: int = 0) -> dict[str, Any]:
        """Compact read-only quota forecast for plan_markdown while preserving full API fields."""
        summary: dict[str, Any] = {
            key: fit[key]
            for key in (
                "status",
                "uncertain",
                "forecast_only",
                "availability_guaranteed",
                "estimated_at",
                "safety_buffer_percent",
            )
            if key in fit
        }
        if isinstance(fit.get("accounts"), Mapping):
            summary["accounts"] = {
                account_ref: (
                    {
                        key: entry[key]
                        for key in (
                            "state",
                            "decision",
                            "reason",
                            "blocking_windows",
                            "uncertain",
                            "until",
                        )
                        if key in entry
                    }
                    if isinstance(entry, Mapping)
                    else entry
                )
                for account_ref, entry in fit["accounts"].items()
            }
        if isinstance(fit.get("tasks"), Sequence) and not isinstance(fit["tasks"], (str, bytes)):
            summary["tasks"] = [
                (
                    {
                        key: item[key]
                        for key in ("task_id", "account_ref", "binding_ref", "reason")
                        if key in item
                    }
                    if isinstance(item, Mapping)
                    else item
                )
                for item in fit["tasks"]
            ]
        if "alternative" in fit:
            alt = fit["alternative"]
            if isinstance(alt, Mapping):
                summary["alternative"] = (
                    GoalService._compact_quota_fit_for_plan(alt, _depth=_depth + 1)
                    if _depth < 1
                    else ({key: alt[key] for key in ("status",) if key in alt})
                )
            else:
                summary["alternative"] = alt
        return summary

    @staticmethod
    def _render_plan(goal: GoalRecord, tasks: Sequence[PlannedTask], fit=None) -> str:
        lines = [f"# Plan: {goal.title}", "", "## Execution tasks", ""]
        for item in tasks:
            deps = ", ".join(item.dependencies) if item.dependencies else "none"
            lines.extend(
                [
                    f"### {item.id} — {item.title}",
                    "",
                    item.instruction,
                    "",
                    f"Dependencies: {deps}",
                    f"Capability: `{item.capability}`",
                    f"Difficulty: {item.difficulty}; kind: `{item.kind}`",
                    *(["Approved change paths " + ", ".join(f"`{path}`" for path in item.allowed_paths)]
                      if item.allowed_paths else []),
                    *([f"Host check: `{item.validation_command_id}` (patch hygiene only)"]
                      if item.validation_command_id else []),
                    "Functional checks: " + (", ".join(
                        f"`{check['profile_id']}` in `{check['working_directory']}`"
                        + (" on " + ", ".join(f"`{target}`" for target in check["targets"]) if check.get("targets") else "")
                        for check in item.validation_checks
                    ) or "not selected (patch hygiene alone is not functional verification)"),
                    *([f"Required review output: `{v['path']}` exact `{v['expected_sha']}`"
                       for v in item.required_artifacts]),
                    *([f"Accepted artifact input: `{item.artifact_input['plan_task_id']}`"]
                      if item.artifact_input else []),
                    "",
                ]
            )
        if fit is not None:
            compact_fit = (
                GoalService._compact_quota_fit_for_plan(fit)
                if isinstance(fit, Mapping)
                else fit
            )
            lines.extend(["## Quota fit forecast", "", "Read-only forecast; no capacity reserved or future availability promised.",
                          "", "```json", json.dumps(compact_fit, sort_keys=True), "```", ""])
        return "\n".join(lines)
