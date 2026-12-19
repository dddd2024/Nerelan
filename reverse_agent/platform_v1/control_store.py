"""Durable product-control records stored beside TaskStore task truth.

This module deliberately reuses the existing TaskStore SQLite connection.  It
adds goal, autonomous-window, receipt, coordinator-claim and publication
tables to the same database; it does not introduce a second state store.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import base64
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .run_store import TERMINAL_STATUSES, TaskStore, TaskStoreError, memory_task_workspace_root
from .history_pagination import decode_cursor, encode_cursor, page_limit
from .repository_workspace import normalize_github_origin, normalize_repository_identity
from .usage_ledger import cost_equivalent_units, task_feedback_metrics


GOAL_STATES = frozenset(
    {"DRAFT", "PLANNED", "APPROVED", "RUNNING", "COMPLETED", "BLOCKED", "INVALIDATED"}
)
WINDOW_STATES = frozenset({"ACTIVE", "COMPLETED", "EXPIRED", "STOPPED", "BLOCKED"})
PUBLICATION_STATES = frozenset({"PENDING", "COMMIT_CREATED", "PUSHED", "COMPLETE", "FAILED"})
ARCHIVED_PUBLICATION_GOAL_STATES = frozenset({"BLOCKED", "COMPLETED", "INVALIDATED", "SUPERSEDED"})
INBOX_STATES = frozenset({"CAPTURED", "PROMOTED", "DISMISSED"})
SENSITIVE_KEY_PARTS = ("secret", "token", "password", "authorization", "api_key", "apikey")
SAFE_NUMERIC_CONTROL_FIELDS = frozenset(
    {
        "max_token_units",
        "max_cost_micro_units",
        "per_task_token_reservation",
        "per_task_cost_reservation",
    }
)
USAGE_ENFORCEMENT_CLASSES = frozenset(
    {"HARD_ADMISSION_ENFORCED", "POST_RUN_OBSERVED", "USAGE_UNKNOWN"}
)
PROVIDER_QUOTA_STATES = frozenset({"NOT_CONFIGURED", "OBSERVED", "UNKNOWN"})
# Tasks a window rebind may move (#1277); terminal tasks keep their original window.
REBINDABLE_TASK_STATES = frozenset({"QUEUED", "INTERRUPTED", "QUOTA_WAIT"})
# Shared-pool refusals before claim (#1533): forgotten when not seen again for this long.
DISPATCH_HOLD_TTL_SECONDS = 120.0
DISPATCH_HOLD_LIMIT = 1000
POOL_RATE_WINDOW_SECONDS = 60.0
# Owner-confirmed multi-Goal windows (owner_window.py, Owner decision 2026-11-07).
# Hard ceilings the store enforces whatever the caller asks for.
OWNER_WINDOW_MODE = "OWNER_WINDOW"
OWNER_WINDOW_RECEIPT = "owner_window_admission"
OWNER_TERMINAL_MECHANISM = "owner typed a one-time code at the host terminal"
OWNER_LANDING_CAPABILITY = "land_reviewed_pr"
OWNER_LANDING_RECOVERY_RECEIPT = "owner_landing_recovery"
OWNER_WINDOW_MAX_GOALS = 20
OWNER_WINDOW_MAX_MINUTES = 7 * 24 * 60
# Tasks that run at once across all concurrent Owner continuous runs (#1552).
OWNER_RUNS_MAX_CONCURRENT = 3
OWNER_WINDOW_CAPABILITIES = frozenset(
    {"execute_task", "resume_task", "reconcile_task", "validate_task", "open_draft_pr"})
TERMINAL_TASK_STATES = frozenset(
    {"READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE", "FAILED", "BLOCKED", "CANCELLED"}
)
_RESEARCH_CAMPAIGN_GOALS = """
    WITH bound_scopes AS (
        SELECT goal_id, campaign_id, repository, round_number FROM platform_research_goal_sources
        UNION ALL
        SELECT goal_id, campaign_id, repository, round_number FROM platform_research_goal_dispatch_scopes
    ), campaign_goals AS (
        SELECT b.goal_id AS id, b.round_number
        FROM bound_scopes b JOIN platform_goals g ON g.id = b.goal_id
        WHERE b.campaign_id = :campaign_id AND b.repository = :repository AND g.repository = b.repository
        UNION ALL
        SELECT g.id, CAST(substr(g.idempotency_key, length(:prefix) + 1) AS INTEGER)
        FROM platform_goals g
        WHERE g.repository = :repository AND g.orchestration_mode = 'agent_team'
          AND g.idempotency_key GLOB :pattern
          AND CAST(substr(g.idempotency_key, length(:prefix) + 1) AS INTEGER) > 0
          AND g.idempotency_key = :prefix || CAST(substr(g.idempotency_key, length(:prefix) + 1) AS INTEGER)
          AND g.title = :campaign_id || ' round ' || substr(g.idempotency_key, length(:prefix) + 1)
          AND NOT EXISTS (SELECT 1 FROM bound_scopes b WHERE b.goal_id = g.id)
    )
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _utc_now_precise() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _utc_now_ms() -> int:
    return int(time.time() * 1000)


# Host-generated PR comments: a review verdict, or a resolution of earlier REJECTs.
COMMENT_OPERATIONS = frozenset({"review_comment", "resolve_comment"})


def _id(prefix: str) -> str:
    return f"{prefix}-{_utc_now_ms()}-{uuid.uuid4().hex[:12]}"


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_json(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def reject_sensitive_keys(value: Any, *, path: str = "$") -> None:
    """Reject secret-shaped fields before they can enter durable control state."""

    if isinstance(value, Mapping):
        for key, child in value.items():
            normalized = str(key).lower().replace("-", "_")
            if normalized in SAFE_NUMERIC_CONTROL_FIELDS:
                if type(child) is not int or child < 0:
                    raise TaskStoreError(f"invalid_numeric_control_field:{path}.{key}")
                continue
            if any(part in normalized for part in SENSITIVE_KEY_PARTS):
                raise TaskStoreError(f"sensitive_control_field_rejected:{path}.{key}")
            reject_sensitive_keys(child, path=f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            reject_sensitive_keys(child, path=f"{path}[{index}]")


def _nonneg_int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _first_nonneg_int(mapping: Mapping[str, Any], *keys: str) -> int | None:
    for key in keys:
        val = _nonneg_int(mapping.get(key))
        if val is not None:
            return val
    return None


_ALLOWED_PLANNING_USAGE_KEYS = frozenset({
    "input_tokens", "input_units",
    "cached_input_tokens", "cache_read_units", "cache_read_tokens",
    "cache_write_input_tokens", "cache_write_units", "cache_write_tokens",
    "output_tokens", "output_units",
    "reasoning_output_tokens", "reasoning_units", "reasoning_tokens",
    "cost_micro_units",
})


def _sanitize_planning_error(error: Any) -> str:
    """Keep only allowlisted error codes so untrusted planner text or secrets never enter durable storage."""
    raw = str(error or "").strip()
    if not raw:
        return ""
    if raw.startswith("agent_planner_error:"):
        tail = raw.split(":", 1)[1].split(":", 1)[0]
        code = re.sub(r"[^A-Za-z0-9_.-]", "", tail)[:80]
        return f"agent_planner_error:{code}" if code else "agent_planner_error:unknown"
    head = raw.split(":", 1)[0]
    code = re.sub(r"[^A-Za-z0-9_.-]", "", head)[:80]
    return code or "planning_failed"


def _normalize_planning_usage(
    executor_kind: str,
    usage_status: str,
    usage: Mapping[str, Any] | None,
) -> tuple[int | None, int | None, int | None, int | None, int | None, int | None, str]:
    if usage_status == "confirmed_zero":
        return 0, 0, 0, 0, 0, 0, canonical_json({"input_tokens": 0, "output_tokens": 0})
    if not isinstance(usage, Mapping):
        return None, None, None, None, None, None, "{}"
    sanitized = {
        str(k): int(v)
        for k, v in usage.items()
        if isinstance(k, str) and k in _ALLOWED_PLANNING_USAGE_KEYS and type(v) is int and v >= 0
    }
    cached = _first_nonneg_int(usage, "cached_input_tokens", "cache_read_units", "cache_read_tokens")
    in_raw = _first_nonneg_int(usage, "input_tokens", "input_units")
    if executor_kind == "codex" and in_raw is not None and cached is not None:
        in_u: int | None = max(in_raw - cached, 0)
    else:
        in_u = in_raw
    cw_u = _first_nonneg_int(usage, "cache_write_input_tokens", "cache_write_units", "cache_write_tokens")
    out_u = _first_nonneg_int(usage, "output_tokens", "output_units")
    reas_u = _first_nonneg_int(usage, "reasoning_output_tokens", "reasoning_units", "reasoning_tokens")
    cost_u = _first_nonneg_int(usage, "cost_micro_units")
    return in_u, cached, cw_u, out_u, reas_u, cost_u, canonical_json(sanitized)


@dataclass(frozen=True)
class GoalRecord:
    id: str
    title: str
    objective: str
    repository: str
    status: str
    revision: int
    spec_markdown: str
    plan_markdown: str
    tasks: tuple[Mapping[str, Any], ...]
    acceptance_criteria: tuple[str, ...]
    artifact_digest: str
    executor_kind: str
    orchestration_mode: str
    binding_ref: str
    policy_ref: str
    window_id: str
    idempotency_key: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class AutonomousWindowRecord:
    id: str
    policy_id: str
    policy_revision: int
    policy_digest: str
    owner_identity: str
    confirmation: str
    starts_at: str
    expires_at: str
    status: str
    repositories: tuple[str, ...]
    capabilities: tuple[str, ...]
    max_concurrent_tasks: int
    max_tasks: int
    max_retries: int
    tasks_started: int
    tasks_completed: int
    retries_used: int
    max_token_units: int
    max_cost_micro_units: int
    per_task_token_reservation: int
    per_task_cost_reservation: int
    provider_quota_state: str
    enforcement_class: str
    observed_token_units: int
    observed_cost_micro_units: int
    unknown_observation_count: int
    stop_reason: str
    created_at: str
    updated_at: str
    canonical_policy_digest: str = ""
    confirmation_mode: str = ""
    instance_id: str = ""

    @property
    def continuous(self) -> bool:
        # Empty expiry is issued only by the atomic Owner admission path.
        return self.confirmation_mode == OWNER_WINDOW_MODE and self.expires_at == ""


@dataclass(frozen=True)
class OperationReceipt:
    id: str
    window_id: str
    operation_type: str
    capability: str
    repository: str
    subject_id: str
    decision: str
    reason: str
    input_digest: str
    external_id: str
    result: str
    remaining_tasks: int
    created_at: str
    policy_revision: int = 0
    policy_digest: str = ""
    actor: str = ""
    confirmation_mode: str = ""
    preconditions_digest: str = ""
    budget: dict[str, Any] | None = None
    evidence: dict[str, Any] | None = None


@dataclass(frozen=True)
class PublicationRecord:
    id: str
    task_id: str
    repository: str
    base_branch: str
    branch: str
    status: str
    commit_sha: str
    pr_number: int
    pr_url: str
    request_digest: str
    failure_classification: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class InboxItemRecord:
    """Display-only capture state; grants no execution authority."""

    id: str
    title: str
    objective: str
    repository: str
    status: str
    promoted_goal_id: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class RoadmapPhaseRecord:
    """Display metadata only; status is always derived from member goals."""

    id: str
    title: str
    position: int
    description: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class CatalogQuotaAdmission:
    """Native catalog quota input, staged in the claim rather than before it."""

    task_id: str
    binding_ref: str
    account_ref: str
    evidence: Mapping[str, Any]
    need: Mapping[str, Any]
    resume_route: Mapping[str, Any] | None
    authority: Callable[[], AbstractContextManager[bool]]


class PlatformControlStore:
    """Control-plane extension backed by the exact TaskStore SQLite database."""

    def __init__(self, task_store: TaskStore, *,
                 catalog_hold_current: Callable[[str, str, bool], bool] | None = None) -> None:
        self.task_store = task_store
        self._catalog_hold_current = catalog_hold_current
        self._conn = task_store._conn
        self._lock = task_store._lock
        # The host's API and research planners share this control store. This
        # counts local owners only, never unresolved usage rows from an old host.
        self._planning_paused = False
        self._inflight_planners = 0
        # Reconstructing a read view must not executescript/commit a caller's
        # admission transaction. Each TaskStore connection initializes once.
        with self._lock:
            if not getattr(task_store, "_platform_control_initialized", False):
                self._init_schema()
                task_store._platform_control_initialized = True

        with self._lock:
            columns = {r[1] for r in self._conn.execute("PRAGMA table_info(platform_landing_state)")}
            if "tick_lease_ms" not in columns:
                self._conn.execute("ALTER TABLE platform_landing_state ADD COLUMN tick_lease_ms INTEGER NOT NULL DEFAULT 0")
            if "parking_reason" not in columns:
                self._conn.execute("ALTER TABLE platform_landing_state ADD COLUMN parking_reason TEXT NOT NULL DEFAULT ''")

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS platform_landing_state (
                    identity TEXT PRIMARY KEY,
                    repository TEXT NOT NULL,
                    goal_id TEXT NOT NULL,
                    pr_number INTEGER NOT NULL,
                    head_sha TEXT NOT NULL,
                    review_round INTEGER NOT NULL,
                    phase TEXT NOT NULL DEFAULT 'PENDING',
                    next_attempt_ms INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS platform_landing_operations (
                    identity TEXT NOT NULL REFERENCES platform_landing_state(identity),
                    operation TEXT NOT NULL,
                    claim_id TEXT NOT NULL,
                    window_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    next_attempt_ms INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(identity, operation)
                );
                CREATE TABLE IF NOT EXISTS platform_landing_receipts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    identity TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    claim_id TEXT NOT NULL,
                    window_id TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS platform_goals (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    objective TEXT NOT NULL,
                    repository TEXT NOT NULL,
                    status TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    spec_markdown TEXT NOT NULL,
                    plan_markdown TEXT NOT NULL,
                    tasks_json TEXT NOT NULL,
                    acceptance_json TEXT NOT NULL,
                    artifact_digest TEXT NOT NULL,
                    executor_kind TEXT NOT NULL,
                    orchestration_mode TEXT NOT NULL,
                    binding_ref TEXT NOT NULL,
                    policy_ref TEXT NOT NULL,
                    window_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS platform_research_goal_sources (
                    goal_id TEXT PRIMARY KEY REFERENCES platform_goals(id),
                    campaign_id TEXT NOT NULL,
                    round_number INTEGER NOT NULL,
                    repository TEXT NOT NULL,
                    base_commit TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS platform_research_goal_dispatch_scopes (
                    goal_id TEXT PRIMARY KEY REFERENCES platform_goals(id),
                    campaign_id TEXT NOT NULL,
                    round_number INTEGER NOT NULL,
                    repository TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_platform_research_dispatch_repository
                    ON platform_research_goal_dispatch_scopes(repository, campaign_id);
                CREATE TABLE IF NOT EXISTS platform_goal_task_links (
                    goal_id TEXT NOT NULL REFERENCES platform_goals(id),
                    goal_revision INTEGER NOT NULL,
                    plan_task_id TEXT NOT NULL,
                    task_id TEXT NOT NULL REFERENCES tasks(id),
                    dependencies_json TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    PRIMARY KEY(goal_id, goal_revision, plan_task_id),
                    UNIQUE(task_id)
                );
                CREATE TABLE IF NOT EXISTS platform_local_goal_sources (
                    goal_id TEXT PRIMARY KEY REFERENCES platform_goals(id),
                    source_task_id TEXT NOT NULL REFERENCES tasks(id),
                    base_sha TEXT NOT NULL,
                    draft_tree TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS platform_task_escalations (
                    goal_id TEXT NOT NULL REFERENCES platform_goals(id),
                    goal_revision INTEGER NOT NULL,
                    plan_task_id TEXT NOT NULL,
                    step INTEGER NOT NULL,
                    from_task_id TEXT NOT NULL REFERENCES tasks(id),
                    to_task_id TEXT NOT NULL REFERENCES tasks(id),
                    from_role TEXT NOT NULL,
                    to_role TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(goal_id, goal_revision, plan_task_id, step),
                    UNIQUE(to_task_id)
                );
                CREATE TABLE IF NOT EXISTS platform_autonomous_windows (
                    id TEXT PRIMARY KEY,
                    policy_id TEXT NOT NULL,
                    policy_revision INTEGER NOT NULL,
                    policy_digest TEXT NOT NULL,
                    owner_identity TEXT NOT NULL,
                    confirmation TEXT NOT NULL,
                    starts_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    repositories_json TEXT NOT NULL,
                    capabilities_json TEXT NOT NULL,
                    max_concurrent_tasks INTEGER NOT NULL,
                    max_tasks INTEGER NOT NULL,
                    max_retries INTEGER NOT NULL,
                    tasks_started INTEGER NOT NULL DEFAULT 0,
                    tasks_completed INTEGER NOT NULL DEFAULT 0,
                    retries_used INTEGER NOT NULL DEFAULT 0,
                    max_token_units INTEGER NOT NULL DEFAULT 0,
                    max_cost_micro_units INTEGER NOT NULL DEFAULT 0,
                    per_task_token_reservation INTEGER NOT NULL DEFAULT 0,
                    per_task_cost_reservation INTEGER NOT NULL DEFAULT 0,
                    provider_quota_state TEXT NOT NULL DEFAULT 'NOT_CONFIGURED',
                    enforcement_class TEXT NOT NULL DEFAULT 'POST_RUN_OBSERVED',
                    observed_token_units INTEGER NOT NULL DEFAULT 0,
                    observed_cost_micro_units INTEGER NOT NULL DEFAULT 0,
                    unknown_observation_count INTEGER NOT NULL DEFAULT 0,
                    stop_reason TEXT NOT NULL DEFAULT '',
                    cost_cohort_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(policy_id, policy_revision)
                );
                CREATE TABLE IF NOT EXISTS platform_operation_receipts (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    window_id TEXT NOT NULL,
                    operation_type TEXT NOT NULL,
                    capability TEXT NOT NULL,
                    repository TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    input_digest TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    result TEXT NOT NULL,
                    remaining_tasks INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS platform_coordinator_claims (
                    task_id TEXT PRIMARY KEY REFERENCES tasks(id),
                    window_id TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    epoch INTEGER NOT NULL,
                    expires_at_ms INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS platform_budget_reservations (
                    task_id TEXT NOT NULL REFERENCES tasks(id),
                    claim_epoch INTEGER NOT NULL,
                    window_id TEXT NOT NULL,
                    reserved_token_units INTEGER NOT NULL,
                    reserved_cost_micro_units INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    observed_token_units INTEGER,
                    observed_cost_micro_units INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    reconciled_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(task_id, claim_epoch)
                );
                CREATE INDEX IF NOT EXISTS idx_platform_budget_active
                    ON platform_budget_reservations(window_id, state, task_id);
                CREATE TABLE IF NOT EXISTS platform_usage_charges (
                    observation_id TEXT PRIMARY KEY REFERENCES task_usage_observations(id),
                    window_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    claim_epoch INTEGER NOT NULL,
                    charged_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS platform_publications (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
                    repository TEXT NOT NULL,
                    base_branch TEXT NOT NULL,
                    branch TEXT NOT NULL,
                    status TEXT NOT NULL,
                    commit_sha TEXT NOT NULL,
                    pr_number INTEGER NOT NULL,
                    pr_url TEXT NOT NULL,
                    request_digest TEXT NOT NULL,
                    failure_classification TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS platform_inbox_items (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    objective TEXT NOT NULL,
                    repository TEXT NOT NULL DEFAULT 'dddd2024/reverse-agent',
                    status TEXT NOT NULL DEFAULT 'CAPTURED',
                    promoted_goal_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS platform_roadmap_phases (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS platform_roadmap_phase_goals (
                    phase_id TEXT NOT NULL REFERENCES platform_roadmap_phases(id),
                    goal_id TEXT NOT NULL REFERENCES platform_goals(id),
                    attached_at TEXT NOT NULL,
                    PRIMARY KEY(phase_id, goal_id)
                );
                """
            )
            self._conn.execute("CREATE TABLE IF NOT EXISTS platform_conflict_repair_attempts (identity TEXT NOT NULL, authority TEXT NOT NULL, failure_reason TEXT NOT NULL DEFAULT '', rearmed_from TEXT NOT NULL DEFAULT '', PRIMARY KEY(identity, authority))")
            self._conn.execute("CREATE TABLE IF NOT EXISTS platform_quota_admissions (task_id TEXT PRIMARY KEY REFERENCES tasks(id), binding_ref TEXT NOT NULL, account_ref TEXT NOT NULL, evidence_json TEXT NOT NULL, need_json TEXT NOT NULL, small_task INTEGER NOT NULL, safety_buffer REAL NOT NULL, verdict_json TEXT NOT NULL DEFAULT '{}')")
            # Owner-approved standing window policies (Governance v2.1 D, #1310).
            self._conn.execute("CREATE TABLE IF NOT EXISTS platform_standing_windows (policy_id TEXT PRIMARY KEY, window_hours INTEGER NOT NULL, renew_until TEXT NOT NULL, status TEXT NOT NULL, stop_reason TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
            self._conn.execute("CREATE TABLE IF NOT EXISTS platform_quota_observations (account_ref TEXT PRIMARY KEY, observed_at TEXT NOT NULL, evidence_json TEXT NOT NULL)")
            from .quota_resets import SCHEMA as QUOTA_RESET_SCHEMA
            for statement in QUOTA_RESET_SCHEMA:
                self._conn.execute(statement)
            self._conn.execute("CREATE TABLE IF NOT EXISTS platform_quota_calibrations (account_ref TEXT PRIMARY KEY, rates_json TEXT NOT NULL, evidence_json TEXT NOT NULL)")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS platform_goal_planning_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    goal_id TEXT NOT NULL REFERENCES platform_goals(id),
                    goal_revision INTEGER NOT NULL,
                    executor_kind TEXT NOT NULL,
                    binding_ref TEXT NOT NULL,
                    status TEXT NOT NULL,
                    usage_status TEXT NOT NULL,
                    input_units INTEGER,
                    cache_read_units INTEGER,
                    cache_write_units INTEGER,
                    output_units INTEGER,
                    reasoning_units INTEGER,
                    cost_micro_units INTEGER,
                    usage_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT NOT NULL DEFAULT '',
                    wall_seconds REAL,
                    created_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_platform_goal_planning_usage_goal "
                "ON platform_goal_planning_usage(goal_id, id)"
            )
            # When the attempt ended (#1300): routing reads planner failures as
            # availability evidence and needs their real time, not an estimate.
            planning_columns = {r["name"] for r in self._conn.execute(
                "PRAGMA table_info(platform_goal_planning_usage)")}
            for column in ("settled_at", "dispatch_lock_ref"):
                if column not in planning_columns:
                    self._conn.execute(
                        f"ALTER TABLE platform_goal_planning_usage ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            quota_columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(platform_budget_reservations)")}
            for column, definition in (("account_ref", "TEXT NOT NULL DEFAULT ''"), ("binding_ref", "TEXT NOT NULL DEFAULT ''"), ("quota_windows_json", "TEXT NOT NULL DEFAULT '{}'"), ("quota_state", "TEXT NOT NULL DEFAULT 'UNKNOWN'"), ("settlement_json", "TEXT NOT NULL DEFAULT '{}'"), ("estimate_json", "TEXT NOT NULL DEFAULT '{}'")):
                if column not in quota_columns:
                    self._conn.execute(f"ALTER TABLE platform_budget_reservations ADD COLUMN {column} {definition}")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_platform_quota_account ON platform_budget_reservations(account_ref, state)")
            window_columns = {
                row["name"]
                for row in self._conn.execute(
                    "PRAGMA table_info(platform_autonomous_windows)"
                )
            }
            for column, definition in (
                ("max_token_units", "INTEGER NOT NULL DEFAULT 0"),
                ("max_cost_micro_units", "INTEGER NOT NULL DEFAULT 0"),
                ("per_task_token_reservation", "INTEGER NOT NULL DEFAULT 0"),
                ("per_task_cost_reservation", "INTEGER NOT NULL DEFAULT 0"),
                ("provider_quota_state", "TEXT NOT NULL DEFAULT 'NOT_CONFIGURED'"),
                ("enforcement_class", "TEXT NOT NULL DEFAULT 'POST_RUN_OBSERVED'"),
                ("observed_token_units", "INTEGER NOT NULL DEFAULT 0"),
                ("observed_cost_micro_units", "INTEGER NOT NULL DEFAULT 0"),
                ("unknown_observation_count", "INTEGER NOT NULL DEFAULT 0"),
                ("canonical_policy_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("canonical_policy_digest", "TEXT NOT NULL DEFAULT ''"),
                ("confirmation_mode", "TEXT NOT NULL DEFAULT ''"),
                ("confirmation_provenance_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("delegation_slot_id", "TEXT NOT NULL DEFAULT ''"),
                ("policy_authority_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("cost_cohort_id", "TEXT NOT NULL DEFAULT ''"),
            ):
                if column not in window_columns:
                    self._conn.execute(
                        f"ALTER TABLE platform_autonomous_windows ADD COLUMN {column} {definition}"
                    )
            self._conn.execute(
                "UPDATE platform_autonomous_windows SET cost_cohort_id = id "
                "WHERE cost_cohort_id = '' AND confirmation_mode = ? AND expires_at = ''",
                (OWNER_WINDOW_MODE,),
            )
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_platform_window_delegation_slot "
                "ON platform_autonomous_windows(delegation_slot_id) WHERE delegation_slot_id <> ''"
            )
            receipt_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(platform_operation_receipts)")}
            for column, definition in (
                ("policy_revision", "INTEGER NOT NULL DEFAULT 0"),
                ("policy_digest", "TEXT NOT NULL DEFAULT ''"),
                ("actor", "TEXT NOT NULL DEFAULT ''"),
                ("confirmation_mode", "TEXT NOT NULL DEFAULT ''"),
                ("preconditions_digest", "TEXT NOT NULL DEFAULT ''"),
                ("budget_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("evidence_json", "TEXT NOT NULL DEFAULT '{}'"),
            ):
                if column not in receipt_columns:
                    self._conn.execute(f"ALTER TABLE platform_operation_receipts ADD COLUMN {column} {definition}")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_platform_receipt_window_seq ON platform_operation_receipts(window_id, seq)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_platform_claim_window ON platform_coordinator_claims(window_id, task_id)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_platform_goal_window ON platform_goals(window_id)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_platform_event_task_time ON task_events(task_id, timestamp)")

    # Goal records -----------------------------------------------------

    def landing_progress(self, goal_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM platform_landing_state WHERE goal_id=? ORDER BY rowid DESC LIMIT 1",
                (goal_id,)).fetchone()
        return dict(row) if row else None

    def recoverable_landing(self, goal_id: str) -> dict[str, Any]:
        """Only an execution-complete Goal parked at the authorization boundary."""
        with self._lock:
            goal = self.get_goal(goal_id)
            landing = self.landing_progress(goal_id)
            if (goal.status != "COMPLETED" or not goal.window_id or not landing
                    or landing["phase"] != "BLOCKED"
                    or landing["parking_reason"] != "landing_denied_by_window"
                    or landing["tick_lease_ms"] > _utc_now_ms()):
                raise TaskStoreError("landing_recovery_not_eligible")
            return landing

    def landing_recovery_identity(self, window: AutonomousWindowRecord | None) -> str:
        if window is None or window.capabilities != (OWNER_LANDING_CAPABILITY,) or not self.is_owner_window(window):
            return ""
        with self._lock:
            row = self._conn.execute(
                "SELECT subject_id FROM platform_operation_receipts WHERE window_id=? AND operation_type=? "
                "AND decision='allowed' AND confirmation_mode=? ORDER BY seq LIMIT 1",
                (window.id, OWNER_LANDING_RECOVERY_RECEIPT, OWNER_WINDOW_MODE)).fetchone()
            return str(row["subject_id"]) if row is not None else ""

    def lease_landing_tick(self, identity: str, now: int) -> bool:
        # A persisted lease also fences competing host processes. Remote writes
        # have their own non-expiring claims and must be reconciled after a crash.
        with self._lock:
            return self._conn.execute(
                "UPDATE platform_landing_state SET tick_lease_ms=? WHERE identity=? "
                "AND next_attempt_ms<=? AND tick_lease_ms<=? AND phase NOT IN ('BLOCKED','COMPLETE','SUPERSEDED')",
                (now + 300000, identity, now, now)).rowcount == 1

    def finish_landing_tick(self, identity: str, phase: str, reason: str, retry: int, *, lease: int | None = None) -> dict[str, Any]:
        with self._lock:
            self._conn.execute(
                "UPDATE platform_landing_state SET phase=?,parking_reason=?,next_attempt_ms=?,tick_lease_ms=0 "
                "WHERE identity=? AND (? IS NULL OR tick_lease_ms=?)",
                (phase, reason, retry, identity, lease, lease))
        return self.get_landing(identity)

    def ensure_landing(self, *, repository: str, goal_id: str, pr_number: int,
                       head_sha: str, review_round: int) -> dict[str, Any]:
        """Persist local intent, never a replica of GitHub state or authority."""
        if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
                or type(pr_number) is not int or pr_number <= 0
                or not re.fullmatch(r"[0-9a-f]{40}", head_sha)
                or type(review_round) is not int or review_round < 1):
            raise TaskStoreError("invalid_landing_identity")
        if self.get_goal(goal_id).repository != repository:
            raise TaskStoreError("landing_goal_repository_mismatch")
        identity = sha256_json([repository, goal_id, pr_number, head_sha, review_round])
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO platform_landing_state "
                "(identity,repository,goal_id,pr_number,head_sha,review_round) VALUES (?,?,?,?,?,?)",
                (identity, repository, goal_id, pr_number, head_sha, review_round))
        return self.get_landing(identity)

    def get_landing(self, identity: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM platform_landing_state WHERE identity=?",
                                     (identity,)).fetchone()
        if row is None:
            raise TaskStoreError("landing_not_found")
        return dict(row)

    def schedule_landing(self, identity: str, *, expected_phase: str, phase: str,
                         next_attempt_ms: int = 0) -> dict[str, Any]:
        """Compare-and-set local coordination state, never external completion."""
        if (phase not in {"PENDING", "WAITING", "RECONCILING", "BLOCKED"}
                or type(next_attempt_ms) is not int or next_attempt_ms < 0):
            raise TaskStoreError("invalid_landing_schedule")
        with self._lock:
            cur = self._conn.execute(
                "UPDATE platform_landing_state SET phase=?,next_attempt_ms=? "
                "WHERE identity=? AND phase=?",
                (phase, next_attempt_ms, identity, expected_phase))
            if cur.rowcount != 1:
                raise TaskStoreError("landing_state_changed")
            return self.get_landing(identity)

    def list_conflict_blocked_landings(self, *, limit: int = 10) -> tuple[dict[str, Any], ...]:
        """List BLOCKED/pull_request_merge_conflict landing rows under the store lock."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT identity, goal_id FROM platform_landing_state "
                "WHERE phase = 'BLOCKED' AND parking_reason = 'pull_request_merge_conflict' "
                "ORDER BY next_attempt_ms ASC, rowid ASC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return tuple(dict(row) for row in rows)

    # Parking reasons that are host failures by construction: a newer host authority may
    # re-arm each of them once (#1887), as may any ``conflict_repair_host_failure:<class>``
    # the resolver reports for a host/executor-class task failure (#1912).
    _HOST_CONFLICT_REPAIR_REASONS = (
        "conflict_repair_branch_unknown", "conflict_repair_repo_unavailable",
        "conflict_repair_commits_unavailable", "conflict_repair_worktree_add_failed",
        "conflict_repair_merge_failed_without_conflicts", "conflict_repair_resolver_exception",
    )
    _HOST_FAILURE_PREFIX = "conflict_repair_host_failure:"
    _LEGACY_RESOLVER_FALSE = "conflict_repair_resolver_returned_false"

    @staticmethod
    def _host_failure_classes() -> tuple[str, ...]:
        from .model_availability import HOST_RETRY_CLASSES
        from .model_profiles import HOST_PLUMBING_CLASSES
        from .conflict_repair import UNSETTLED_EXECUTION_CLASSES
        # An attempt whose execution is unsettled stays held: re-arming it could start a
        # second executor beside the first.
        return tuple(sorted((HOST_PLUMBING_CLASSES | HOST_RETRY_CLASSES) - UNSETTLED_EXECUTION_CLASSES))

    def _host_failure_reasons(self) -> tuple[str, ...]:
        """Every re-armable ``conflict_repair_host_failure:<class>`` reason: the suffix must
        be a current host failure class, so a persisted reason naming an unsettled class
        (or anything else) is never re-armed."""
        return tuple(self._HOST_FAILURE_PREFIX + name for name in self._host_failure_classes())

    def _rearmable_host_reason(self, reason: str) -> bool:
        return reason in self._HOST_CONFLICT_REPAIR_REASONS or reason in self._host_failure_reasons()

    def _legacy_host_failure_sql(self, alias: str) -> tuple[str, tuple[str, ...]]:
        """SQL for a landing parked before #1912 whose repair never failed on its merits.

        Before #1912 the resolver collapsed every non-success into
        ``conflict_repair_resolver_returned_false``. Such a landing is a host failure when its
        latest repair task either never executed (still QUEUED: the resolver gave up during
        host-side preparation) or FAILED with a host/executor class. A task that ran and
        failed for any other reason stays a logical failure and is never re-armed.
        """
        classes = self._host_failure_classes()
        marks = ",".join("?" * len(classes))
        sql = (
            f"({alias}.parking_reason='{self._LEGACY_RESOLVER_FALSE}' AND EXISTS ("
            "SELECT 1 FROM tasks t WHERE t.id=(SELECT t2.id FROM tasks t2 "
            f"WHERE t2.idempotency_key=('conflict-repair:'||{alias}.identity) "
            f"OR t2.idempotency_key LIKE ('conflict-repair:'||{alias}.identity||':%') "
            "ORDER BY t2.created_at DESC, t2.rowid DESC LIMIT 1) "
            f"AND (t.status='QUEUED' OR (t.status='FAILED' AND lower(t.failure_classification) IN ({marks})))))"
        )
        return sql, classes

    def rearm_host_conflict_repairs(self, window_id: str, authority: str) -> None:
        """Scan a bounded batch of eligible failures in the active window."""
        if not authority:
            return
        legacy_sql, legacy_args = self._legacy_host_failure_sql("s")
        reasons = (*self._HOST_CONFLICT_REPAIR_REASONS, *self._host_failure_reasons())
        host = ",".join("?" * len(reasons))
        with self._lock:
            rows = self._conn.execute(
                "SELECT s.identity FROM platform_landing_state s JOIN platform_goals g ON g.id=s.goal_id "
                "WHERE s.phase='BLOCKED' AND g.window_id=? AND ("
                f"(s.parking_reason IN ({host}) "
                "AND EXISTS (SELECT 1 FROM platform_conflict_repair_attempts a WHERE a.identity=s.identity "
                "AND a.failure_reason=s.parking_reason AND a.authority<>?)) "
                f"OR {legacy_sql}) "
                "AND NOT EXISTS (SELECT 1 FROM platform_conflict_repair_attempts a "
                "WHERE a.identity=s.identity AND a.authority=?) ORDER BY s.rowid LIMIT 10",
                (window_id, *reasons, authority, *legacy_args, authority)).fetchall()
        for row in rows:
            self.prepare_conflict_repair(row["identity"], authority)

    def prepare_conflict_repair(self, identity: str, authority: str) -> dict[str, Any]:
        """Re-arm known host failures once per authority and preserve the reason."""
        legacy_sql, legacy_args = self._legacy_host_failure_sql("s")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                landing = self.get_landing(identity)
                reason = landing["parking_reason"]
                prior = self._conn.execute(
                    "SELECT authority FROM platform_conflict_repair_attempts WHERE identity=? "
                    "AND failure_reason=? AND authority<>? ORDER BY rowid DESC LIMIT 1",
                    (identity, reason, authority)).fetchone()
                if authority and landing["phase"] == "BLOCKED":
                    rearmed_from = None
                    if reason == "pull_request_merge_conflict":
                        self._conn.execute(
                            "INSERT OR IGNORE INTO platform_conflict_repair_attempts(identity,authority) VALUES (?,?)",
                            (identity, authority))
                    elif prior is not None and self._rearmable_host_reason(reason):
                        rearmed_from = {"authority": prior["authority"], "reason": reason}
                    elif reason == self._LEGACY_RESOLVER_FALSE and self._conn.execute(
                            f"SELECT 1 FROM platform_landing_state s WHERE s.identity=? AND {legacy_sql}",
                            (identity, *legacy_args)).fetchone() is not None:
                        rearmed_from = {"authority": prior["authority"] if prior is not None else "",
                                        "reason": reason, "legacy": True}
                    if rearmed_from is not None:
                        inserted = self._conn.execute(
                            "INSERT OR IGNORE INTO platform_conflict_repair_attempts "
                            "(identity,authority,rearmed_from) VALUES (?,?,?)",
                            (identity, authority, json.dumps(rearmed_from)))
                        if inserted.rowcount == 1:
                            self._conn.execute(
                                "UPDATE platform_landing_state SET parking_reason='pull_request_merge_conflict', "
                                "next_attempt_ms=0 WHERE identity=? AND phase='BLOCKED' AND parking_reason=?",
                                (identity, reason))
                self._conn.commit()
                return self.get_landing(identity)
            except BaseException:
                self._conn.rollback()
                raise

    def count_conflict_repairs(self, goal_id: str, pr_number: int) -> int:
        """Count completed conflict repairs (pushed and superseded) for (goal_id, pr_number).

        A failed attempt parks only its own head and published nothing, so it must not
        consume the round allowance of a later head of the same PR.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM platform_landing_state "
                "WHERE goal_id = ? AND pr_number = ? AND phase = 'SUPERSEDED' "
                "AND parking_reason = 'conflict_repair_superseded'",
                (goal_id, int(pr_number)),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def transition_conflict_landing(
        self,
        identity: str,
        *,
        phase: str,
        parking_reason: str,
    ) -> dict[str, Any]:
        """Compare-and-set transition for a BLOCKED/pull_request_merge_conflict landing row."""
        if phase not in {"BLOCKED", "SUPERSEDED"} or not parking_reason.strip():
            raise TaskStoreError("invalid_landing_schedule")
        with self._lock:
            cur = self._conn.execute(
                "UPDATE platform_landing_state SET phase=?, parking_reason=?, next_attempt_ms=0 "
                "WHERE identity=? AND phase='BLOCKED' AND parking_reason='pull_request_merge_conflict'",
                (phase, parking_reason.strip(), identity),
            )
            if cur.rowcount != 1:
                raise TaskStoreError("landing_state_changed")
            self._conn.execute(
                "UPDATE platform_conflict_repair_attempts SET failure_reason=? WHERE identity=? "
                "AND rowid=(SELECT MAX(rowid) FROM platform_conflict_repair_attempts WHERE identity=?)",
                (parking_reason.strip(), identity, identity))
            return self.get_landing(identity)

    def complete_conflict_repair_landing(
        self,
        *,
        old_identity: str,
        repository: str,
        goal_id: str,
        pr_number: int,
        new_head_sha: str,
        review_round: int,
    ) -> dict[str, Any]:
        """Atomically supersede the conflict-blocked landing and register the repaired head."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "UPDATE platform_landing_state SET phase='SUPERSEDED', "
                    "parking_reason='conflict_repair_superseded', next_attempt_ms=0 "
                    "WHERE identity=? AND phase='BLOCKED' AND parking_reason='pull_request_merge_conflict'",
                    (old_identity,),
                )
                if cur.rowcount != 1:
                    raise TaskStoreError("landing_state_changed")
                new_state = self.ensure_landing(
                    repository=repository,
                    goal_id=goal_id,
                    pr_number=pr_number,
                    head_sha=new_head_sha,
                    review_round=review_round,
                )
                self._conn.execute("COMMIT")
                return new_state
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def claim_landing_operation(self, identity: str, operation: str, *, window_id: str,
                                conflict_intent: Mapping[str, str] | None = None) -> str | None:
        """Atomic cross-connection claim. Interrupted claims are never auto-replayed."""
        if operation not in {"review_comment", "resolve_comment", "update_branch", "mark_ready", "verdict", "merge",
                             "conflict_push"}:
            raise TaskStoreError("unsupported_landing_operation")
        conflict_push = operation == "conflict_push"
        intent = dict(conflict_intent) if conflict_intent is not None else {}
        if conflict_push or conflict_intent is not None:
            hashes = ("head_sha", "main_sha", "new_head_sha", "tree_sha")
            if (not conflict_push or set(intent) != {*hashes, "head_branch", "worktree"}
                    or any(not isinstance(intent.get(k), str) or not re.fullmatch(r"[0-9a-f]{40}", intent[k])
                           for k in hashes)
                    or len({intent["head_sha"], intent["main_sha"], intent["new_head_sha"]}) != 3
                    or not isinstance(intent["head_branch"], str) or not intent["head_branch"]
                    or intent["head_branch"] in {"main", "master"}
                    or not isinstance(intent["worktree"], str) or not os.path.isabs(intent["worktree"])):
                raise TaskStoreError("conflict_push_intent_invalid")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                state = self.get_landing(identity)
                if self.get_goal(state["goal_id"]).status == "SUPERSEDED":
                    raise TaskStoreError("goal_source_issue_closed")
                window = self.get_window(window_id)
                if (not self._window_current_locked(window_id)
                        or state["repository"] not in window.repositories
                        or not (OWNER_LANDING_CAPABILITY in window.capabilities
                                or operation in COMMENT_OPERATIONS and "open_draft_pr" in window.capabilities)
                        or window.confirmation_mode == "DELEGATED_CONTROLLER"
                        or self.window_policy_binding(window_id)["policy_digest_sha256"]):
                    raise TaskStoreError("landing_window_denied")
                if (self.is_owner_window(window) and window.capabilities == (OWNER_LANDING_CAPABILITY,)
                        and operation in {*COMMENT_OPERATIONS, "update_branch", "conflict_push"}):
                    raise TaskStoreError("landing_recovery_write_outside_scope")
                if operation not in COMMENT_OPERATIONS:
                    self.check_owner_landing_scope(window, state["goal_id"], identity=identity)
                now = _utc_now_ms()
                row = self._conn.execute(
                    "SELECT * FROM platform_landing_operations WHERE identity=? AND operation=?",
                    (identity, operation)).fetchone()
                if conflict_push:
                    if (state["phase"] != "BLOCKED" or state["parking_reason"] != "pull_request_merge_conflict"
                            or intent["head_sha"] != state["head_sha"]):
                        raise TaskStoreError("conflict_push_state_changed")
                elif state["phase"] in {"BLOCKED", "COMPLETE", "SUPERSEDED"}:
                    self._conn.commit()
                    return None
                if state["next_attempt_ms"] > now or (row and (
                        row["status"] != "ABSENT" or row["next_attempt_ms"] > now)):
                    self._conn.commit()
                    return None
                claim = _id("landing")
                self._conn.execute(
                    "INSERT INTO platform_landing_operations VALUES (?,?,?,?,?,0) "
                    "ON CONFLICT(identity,operation) DO UPDATE SET claim_id=excluded.claim_id, "
                    "window_id=excluded.window_id,status=excluded.status,next_attempt_ms=0",
                    (identity, operation, claim, window_id, "CLAIMED"))
                self._landing_receipt(identity, operation, claim, window_id, "CLAIMED", intent)
                self._conn.commit()
                return claim
            except BaseException:
                self._conn.rollback()
                raise

    def landing_operation(self, identity: str, operation: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM platform_landing_operations WHERE identity=? AND operation=?",
                (identity, operation)).fetchone()
            return dict(row) if row else None

    def conflict_push_intent(self, identity: str, claim_id: str) -> dict[str, str]:
        """Read the immutable parameters recorded before the matching push."""
        with self._lock:
            receipt = self._conn.execute(
                "SELECT evidence_json FROM platform_landing_receipts "
                "WHERE identity=? AND operation='conflict_push' AND claim_id=? AND outcome='CLAIMED'",
                (identity, claim_id),
            ).fetchone()
        if receipt is None:
            raise TaskStoreError("conflict_push_intent_missing")
        return json.loads(receipt["evidence_json"])

    def pending_landing_operations(self, identity: str) -> tuple[str, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT operation FROM platform_landing_operations WHERE identity = ? "
                "AND status IN ('CLAIMED', 'UNKNOWN') ORDER BY operation", (identity,),
            ).fetchall()
        return tuple(str(row["operation"]) for row in rows)

    def record_landing_outcome(self, identity: str, operation: str, claim_id: str, *,
                               outcome: str, evidence: Mapping[str, Any],
                               next_attempt_ms: int = 0) -> None:
        """Only reconciled external evidence can establish success or safe retry.

        UNKNOWN and FAILED remain blocked; ABSENT explicitly proves safe retry.
        Receipts record observations and never advance a loop to merged.
        """
        if (outcome not in {"SUCCEEDED", "ABSENT", "UNKNOWN", "FAILED"}
                or type(next_attempt_ms) is not int or next_attempt_ms < 0
                or not evidence):
            raise TaskStoreError("invalid_landing_outcome")
        reject_sensitive_keys(evidence)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "UPDATE platform_landing_operations SET status=?,next_attempt_ms=? "
                    "WHERE identity=? AND operation=? AND claim_id=? AND status IN ('CLAIMED','UNKNOWN')",
                    (outcome, next_attempt_ms, identity, operation, claim_id))
                if cur.rowcount != 1:
                    raise TaskStoreError("landing_claim_mismatch")
                row = self.landing_operation(identity, operation)
                self._conn.execute(
                    "UPDATE platform_landing_state SET next_attempt_ms=? WHERE identity=?",
                    (next_attempt_ms, identity))
                self._landing_receipt(identity, operation, claim_id, row["window_id"], outcome, evidence)
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    def _landing_receipt(self, identity, operation, claim, window, outcome, evidence):
        self._conn.execute(
            "INSERT INTO platform_landing_receipts "
            "(identity,operation,claim_id,window_id,outcome,evidence_json,created_at) VALUES (?,?,?,?,?,?,?)",
            (identity, operation, claim, window, outcome, canonical_json(evidence), _utc_now_precise()))

    def landing_receipts(self, identity: str) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return tuple(dict(row) for row in self._conn.execute(
                "SELECT * FROM platform_landing_receipts WHERE identity=? ORDER BY id", (identity,)))

    def local_goal_source(self, goal_id: str) -> dict[str, str] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT source_task_id,base_sha,draft_tree FROM platform_local_goal_sources WHERE goal_id=?",
                (goal_id,)).fetchone()
            return dict(row) if row else None

    def create_goal(
        self,
        *,
        title: str,
        objective: str,
        repository: str,
        idempotency_key: str,
        executor_kind: str = "opencode",
        orchestration_mode: str = "sequential_team",
        binding_ref: str = "",
        policy_ref: str = "",
        window_id: str = "",
        local_source: Mapping[str, str] | None = None,
    ) -> GoalRecord:
        title = title.strip()
        objective = objective.strip()
        repository = repository.strip()
        idempotency_key = idempotency_key.strip()
        if not title or not objective or "/" not in repository or not idempotency_key:
            raise TaskStoreError("invalid_goal_identity")
        if executor_kind not in {"opencode", "deterministic_fixture", "codex", "claude_code"}:
            raise TaskStoreError(f"unsupported_executor_kind:{executor_kind}")
        if orchestration_mode not in {"single", "sequential_team", "agent_team"}:
            raise TaskStoreError(f"unsupported_orchestration_mode:{orchestration_mode}")
        if orchestration_mode == "sequential_team" and executor_kind != "opencode":
            raise TaskStoreError("sequential_team_requires_opencode_executor")
        if orchestration_mode == "agent_team" and executor_kind == "deterministic_fixture":
            raise TaskStoreError("agent_team_requires_model_executor")
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM platform_goals WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if existing is not None:
                if (
                    existing["title"] == title
                    and existing["objective"] == objective
                    and existing["repository"] == repository
                    and existing["executor_kind"] == executor_kind
                    and existing["orchestration_mode"] == orchestration_mode
                    and existing["binding_ref"] == binding_ref
                    and self.local_goal_source(existing["id"]) == local_source
                ):
                    return self._row_to_goal(existing)
                raise TaskStoreError("goal_idempotency_key_reused_with_different_request")
            now = _utc_now()
            goal_id = _id("goal")
            self._conn.execute("SAVEPOINT create_local_goal")
            try:
                self._conn.execute(
                    "INSERT INTO platform_goals VALUES (?, ?, ?, ?, 'DRAFT', 1, '', '', '[]', '[]', '', ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        goal_id,
                        title,
                        objective,
                        repository,
                        executor_kind,
                        orchestration_mode,
                        binding_ref,
                        policy_ref,
                        window_id,
                        idempotency_key,
                        now,
                        now,
                    ),
                )
                if local_source:
                    self._conn.execute(
                        "INSERT INTO platform_local_goal_sources VALUES(?,?,?,?)",
                        (goal_id, local_source["source_task_id"], local_source["base_sha"], local_source["draft_tree"]))
            except BaseException:
                self._conn.execute("ROLLBACK TO create_local_goal")
                raise
            finally:
                self._conn.execute("RELEASE create_local_goal")
            return self.get_goal(goal_id)

    def create_research_goal(
        self, *, campaign_id: str, round_number: int, base_commit: str | None, objective: str,
        repository: str, executor_kind: str, binding_ref: str,
        can_reserve: Callable[[], bool] | None = None,
    ) -> GoalRecord:
        """Create the Goal and its trusted campaign binding in one writer transaction."""
        if (not isinstance(campaign_id, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,100}", campaign_id)
                or type(round_number) is not int or not 1 <= round_number <= (1 << 63) - 1
                or (base_commit is not None and (
                    not isinstance(base_commit, str) or not re.fullmatch(r"[0-9a-f]{40}", base_commit)))):
            raise TaskStoreError("research_goal_source_invalid")
        key = f"{campaign_id}-round-{round_number}"
        source = {"campaign_id": campaign_id, "round_number": round_number,
                  "repository": repository, "base_commit": base_commit}
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if can_reserve is not None:
                    if not can_reserve():
                        raise TaskStoreError("research_campaign_dispatch_closed")
                    if self.prior_research_work(
                            campaign_id=campaign_id, repository=repository, before_round=round_number):
                        raise TaskStoreError("research_campaign_dispatch_busy")
                existing = self._conn.execute(
                    "SELECT id FROM platform_goals WHERE idempotency_key = ?", (key,),
                ).fetchone()
                goal = self.create_goal(
                    title=f"{campaign_id} round {round_number}", objective=objective,
                    repository=repository, idempotency_key=key, executor_kind=executor_kind,
                    orchestration_mode="agent_team", binding_ref=binding_ref,
                )
                if base_commit is None:
                    self.bind_legacy_research_dispatch(goal.id, campaign_id, repository, round_number)
                elif existing is None:
                    self._conn.execute(
                        "INSERT INTO platform_research_goal_sources VALUES (?, ?, ?, ?, ?)",
                        (goal.id, campaign_id, round_number, repository, base_commit),
                    )
                elif self.research_goal_source(goal.id) != source:
                    raise TaskStoreError("research_goal_source_conflict")
                if can_reserve is not None and not can_reserve():
                    raise TaskStoreError("research_campaign_dispatch_closed")
                self._conn.execute("COMMIT")
                return goal
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def bind_legacy_research_dispatch(
        self, goal_id: str, campaign_id: str, repository: str, round_number: int,
    ) -> None:
        """Bind a trusted campaign's legacy Goal without giving it a frozen local source."""
        with self._lock:
            owns_transaction = not self._conn.in_transaction
            if owns_transaction:
                self._conn.execute("BEGIN IMMEDIATE")
            try:
                scope = (campaign_id, repository, round_number)
                current = self._legacy_dispatch_scope(goal_id)
                candidate = current or self._canonical_research_goal_key(goal_id, require_agent_team=False)
                if (type(round_number) is not int or candidate != scope
                        or self.research_goal_source(goal_id) is not None):
                    raise TaskStoreError("research_goal_source_conflict")
                self._conn.execute(
                    "INSERT OR IGNORE INTO platform_research_goal_dispatch_scopes "
                    "(goal_id, campaign_id, repository, round_number) VALUES (?, ?, ?, ?)",
                    (goal_id, *scope),
                )
                if self._legacy_dispatch_scope(goal_id) != scope:
                    raise TaskStoreError("research_goal_source_conflict")
                if owns_transaction:
                    self._conn.commit()
            except BaseException:
                if owns_transaction:
                    self._conn.rollback()
                raise

    def _legacy_dispatch_scope(self, goal_id: str) -> tuple[str, str, int] | None:
        current = self._conn.execute(
            "SELECT campaign_id, repository, round_number FROM platform_research_goal_dispatch_scopes "
            "WHERE goal_id = ?", (goal_id,),
        ).fetchone()
        return tuple(current) if current is not None else None

    def research_goal_source(self, goal_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT campaign_id, round_number, repository, base_commit "
                "FROM platform_research_goal_sources WHERE goal_id = ?", (goal_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def prior_research_work(
        self, *, campaign_id: str, repository: str, before_round: int,
    ) -> dict[str, Any] | None:
        """Read one in-flight task owned by an earlier round, including replaced attempts."""
        if before_round <= 1:
            return None
        return self._active_research_work(campaign_id=campaign_id, repository=repository, before_round=before_round)

    def _active_research_work(
        self, *, campaign_id: str, repository: str,
        before_round: int | None = None, except_round: int | None = None,
    ) -> dict[str, Any] | None:
        prefix = f"{campaign_id}-round-"
        with self._lock:
            row = self._conn.execute(
                _RESEARCH_CAMPAIGN_GOALS + """
                , earlier AS (
                    SELECT g.id, g.round_number FROM campaign_goals g
                    WHERE g.round_number > 0
                      AND (:before_round IS NULL OR g.round_number < :before_round)
                      AND (:except_round IS NULL OR g.round_number <> :except_round)
                ), owned_tasks AS (
                    SELECT g.id, g.round_number, l.task_id
                    FROM earlier g JOIN platform_goal_task_links l ON l.goal_id = g.id
                    UNION
                    SELECT g.id, g.round_number, e.from_task_id
                    FROM earlier g JOIN platform_task_escalations e ON e.goal_id = g.id
                    WHERE NOT EXISTS (
                        SELECT 1 FROM platform_goal_task_links l WHERE l.task_id = e.from_task_id
                    )
                )
                SELECT owned.round_number, owned.id AS goal_id, t.id AS task_id, t.status AS task_status,
                       c.task_id IS NOT NULL AS active_claim, d.task_id IS NOT NULL AS active_lease
                FROM owned_tasks owned JOIN tasks t ON t.id = owned.task_id
                LEFT JOIN platform_coordinator_claims c ON c.task_id = t.id
                    AND c.status = 'ACTIVE' AND c.expires_at_ms > :now
                LEFT JOIN durable_runs d ON d.task_id = t.id
                    AND d.lease_owner <> '' AND d.lease_expiry_ms > :now
                WHERE t.repository = :repository
                  AND (t.status IN ('PREPARING_WORKSPACE', 'RUNNING', 'RUNNING_FIXTURE', 'VALIDATING')
                       OR c.task_id IS NOT NULL OR d.task_id IS NOT NULL)
                ORDER BY owned.round_number, t.id LIMIT 1
                """,
                {"campaign_id": campaign_id, "repository": repository, "before_round": before_round,
                 "except_round": except_round,
                 "prefix": prefix, "pattern": prefix + "*", "now": _utc_now_ms()},
            ).fetchone()
        return dict(row) if row is not None else None

    def _canonical_research_goal_key(
        self, goal_id: str, *, require_agent_team: bool = True,
    ) -> tuple[str, str, int] | None:
        goal = self._conn.execute(
            "SELECT repository, title, idempotency_key, orchestration_mode FROM platform_goals WHERE id = ?",
            (goal_id,),
        ).fetchone()
        if goal is None or (require_agent_team and goal["orchestration_mode"] != "agent_team"):
            return None
        campaign_id, separator, number = str(goal["idempotency_key"]).rpartition("-round-")
        if (not separator or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,100}", campaign_id)
                or not re.fullmatch(r"[1-9][0-9]{0,18}", number) or int(number) > (1 << 63) - 1):
            return None
        if goal["title"] != f"{campaign_id} round {number}":
            return None
        return campaign_id, str(goal["repository"]), int(number)

    def _research_dispatch_scope(self, goal_id: str) -> tuple[str, str, int] | None:
        source = self.research_goal_source(goal_id)
        if source is not None:
            return str(source["campaign_id"]), str(source["repository"]), int(source["round_number"])
        legacy_scope = self._legacy_dispatch_scope(goal_id)
        if legacy_scope is not None:
            return legacy_scope
        candidate = self._canonical_research_goal_key(goal_id)
        if candidate is None:
            return None
        campaign_id, repository, _ = candidate
        # Historic Goals may have only the canonical key. A trusted bound
        # round in this repository identifies which campaign owns those keys.
        if self._conn.execute(
            "SELECT 1 FROM platform_research_goal_sources WHERE campaign_id = ? AND repository = ? "
            "UNION ALL SELECT 1 FROM platform_research_goal_dispatch_scopes "
            "WHERE campaign_id = ? AND repository = ? LIMIT 1",
            (campaign_id, repository, campaign_id, repository),
        ).fetchone():
            return candidate
        return None

    def set_planning_paused(self, paused: bool) -> None:
        with self._lock:
            self._planning_paused = paused

    def planning_dispatch_status(self) -> dict[str, Any]:
        with self._lock:
            return {"planning_paused": self._planning_paused,
                    "inflight_planner_count": self._inflight_planners}

    @contextmanager
    def planning_admission(self):
        """Serialize new planner starts with maintenance, without cancelling admitted work."""
        with self._lock:
            if self._planning_paused:
                raise TaskStoreError("planning_dispatch_paused")
            self._inflight_planners += 1
        try:
            yield
        finally:
            with self._lock:
                self._inflight_planners -= 1

    def _research_planning_lock_path(self, lock_ref: str) -> Path:
        memory_dir = memory_task_workspace_root(self.task_store.db_path)
        state_dir = Path(memory_dir) if memory_dir else Path(self.task_store.db_path).resolve().parent
        return state_dir / "research-planning-locks" / (lock_ref + ".lock")

    @contextmanager
    def research_planning_dispatch_lock(self, goal_id: str):
        """Hold ownership for one local planner invocation until it can no longer save a plan."""
        from .remote_jobs import _BrokerLock

        with self._lock:
            # Track local ownership before the first trusted frozen source is
            # written as well. The key alone does not impose scheduling holds.
            candidate = self._research_dispatch_scope(goal_id) or self._canonical_research_goal_key(goal_id)
        if candidate is None:
            yield ""
            return
        lock_ref = uuid.uuid4().hex
        path = self._research_planning_lock_path(lock_ref)
        path.parent.mkdir(parents=True, exist_ok=True)
        with _BrokerLock(path):
            yield lock_ref

    def _research_planning_lock_held(self, lock_ref: str) -> bool:
        from .remote_jobs import _BrokerLock

        if not isinstance(lock_ref, str) or re.fullmatch(r"[0-9a-f]{32}", lock_ref) is None:
            return True  # A legacy or invalid receipt gives no local cleanup proof.
        try:
            with _BrokerLock(self._research_planning_lock_path(lock_ref), create=False):
                return False
        except OSError:
            return True  # A busy, missing or inaccessible ownership record fails closed.

    def _research_planning_inflight(self, campaign_id: str, repository: str) -> bool:
        prefix = f"{campaign_id}-round-"
        rows = self._conn.execute(
            _RESEARCH_CAMPAIGN_GOALS + """
            SELECT p.dispatch_lock_ref FROM platform_goal_planning_usage p JOIN campaign_goals g ON g.id = p.goal_id
            WHERE p.status = 'RUNNING'
            """,
            dict(campaign_id=campaign_id, repository=repository, prefix=prefix, pattern=prefix + "*"),
        ).fetchall()
        return any(self._research_planning_lock_held(row["dispatch_lock_ref"]) for row in rows)

    def _require_research_worker_slot(self, task_id: str, repository: str) -> None:
        """Called inside the writer transaction that acquires the worker's claim."""
        if not self._conn.execute(
            "SELECT 1 FROM platform_research_goal_sources WHERE repository = ? "
            "UNION ALL SELECT 1 FROM platform_research_goal_dispatch_scopes WHERE repository = ? LIMIT 1",
            (repository, repository),
        ).fetchone():
            return
        goals = self._conn.execute(
            "SELECT goal_id FROM platform_goal_task_links WHERE task_id = ? "
            "UNION SELECT goal_id FROM platform_task_escalations WHERE from_task_id = ? "
            "AND NOT EXISTS (SELECT 1 FROM platform_goal_task_links WHERE task_id = ?)",
            (task_id, task_id, task_id),
        ).fetchall()
        for (goal_id,) in goals:
            scope = self._research_dispatch_scope(goal_id)
            if scope is None or scope[1] != repository:
                continue
            self._require_idle_research_campaign(scope)

    def _require_research_launch_slot(self, goal_id: str) -> None:
        scope = self._research_dispatch_scope(goal_id)
        if scope is not None:
            self._require_idle_research_campaign(scope)

    def _require_idle_research_campaign(self, scope: tuple[str, str, int]) -> None:
        campaign_id, repository, round_number = scope
        if self._research_planning_inflight(campaign_id, repository) or self._active_research_work(
            campaign_id=campaign_id, repository=repository, except_round=round_number,
        ):
            raise TaskStoreError("research_campaign_dispatch_busy")

    def require_github_goal(self, goal_id: str) -> None:
        if self.research_goal_source(goal_id) is not None:
            raise TaskStoreError("research_goal_local_only")

    def get_goal(self, goal_id: str) -> GoalRecord:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM platform_goals WHERE id = ?", (goal_id,)
            ).fetchone()
            if row is None:
                raise TaskStoreError(f"goal_not_found:{goal_id}")
            return self._row_to_goal(row)

    def list_goals(self, *, limit: int = 100) -> tuple[GoalRecord, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM platform_goals ORDER BY created_at DESC LIMIT ?", (max(1, min(limit, 500)),)
            ).fetchall()
            return tuple(self._row_to_goal(row) for row in rows)

    def list_goals_page(
        self, *, limit: int = 100, cursor: str | None = None,
    ) -> tuple[tuple[GoalRecord, ...], int, str | None]:
        bounded = page_limit(limit)
        after = decode_cursor(cursor, "goals")
        with self._lock:
            where = " WHERE (created_at, id) < (?, ?)" if after else ""
            params = (*after, bounded + 1) if after else (bounded + 1,)
            rows = self._conn.execute(
                "SELECT * FROM platform_goals" + where + " ORDER BY created_at DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
            visible = rows[:bounded]
            total = int(self._conn.execute("SELECT COUNT(*) FROM platform_goals").fetchone()[0])
            next_cursor = (
                encode_cursor("goals", visible[-1]["created_at"], visible[-1]["id"])
                if len(rows) > bounded else None
            )
            return tuple(self._row_to_goal(row) for row in visible), total, next_cursor

    def list_window_goals(self, window_id: str) -> tuple[GoalRecord, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM platform_goals WHERE window_id = ? ORDER BY created_at ASC",
                (window_id,),
            ).fetchall()
            return tuple(self._row_to_goal(row) for row in rows)

    def save_goal_plan(
        self,
        goal_id: str,
        *,
        expected_revision: int,
        spec_markdown: str,
        plan_markdown: str,
        tasks: Sequence[Mapping[str, Any]],
        acceptance_criteria: Sequence[str],
        expected_artifact_digest: str | None = None,
    ) -> GoalRecord:
        payload = {
            "goal_id": goal_id,
            "revision": expected_revision,
            "spec_markdown": spec_markdown,
            "plan_markdown": plan_markdown,
            "tasks": list(tasks),
            "acceptance_criteria": list(acceptance_criteria),
        }
        reject_sensitive_keys(payload)
        digest = sha256_json(payload)
        with self._lock:
            current = self.get_goal(goal_id)
            if current.revision != expected_revision or current.status not in {"DRAFT", "PLANNED"}:
                raise TaskStoreError("goal_revision_or_state_mismatch")
            if expected_artifact_digest is not None and current.artifact_digest != expected_artifact_digest:
                raise TaskStoreError("goal_changed_during_planning")
            if current.status == "PLANNED" and current.artifact_digest == digest:
                return current
            revision = expected_revision + 1 if current.status == "PLANNED" else expected_revision
            payload["revision"] = revision
            digest = sha256_json(payload)
            # Bind the write to the observed artifact even when initial planning
            # preserves the revision and another connection is writing this Goal.
            cur = self._conn.execute(
                "UPDATE platform_goals SET status = 'PLANNED', revision = ?, spec_markdown = ?, plan_markdown = ?, "
                "tasks_json = ?, acceptance_json = ?, artifact_digest = ?, updated_at = ? "
                "WHERE id = ? AND revision = ? AND status = ? AND artifact_digest = ?",
                (
                    revision,
                    spec_markdown,
                    plan_markdown,
                    canonical_json(list(tasks)),
                    canonical_json(list(acceptance_criteria)),
                    digest,
                    _utc_now(),
                    goal_id,
                    expected_revision,
                    current.status,
                    current.artifact_digest,
                ),
            )
            if cur.rowcount != 1:
                raise TaskStoreError("goal_revision_or_state_mismatch")
            return self.get_goal(goal_id)

    def approve_goal(self, goal_id: str, *, expected_revision: int, policy_ref: str = "") -> GoalRecord:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE platform_goals SET status = 'APPROVED', policy_ref = CASE WHEN ? = '' THEN policy_ref ELSE ? END, "
                "updated_at = ? WHERE id = ? AND revision = ? AND status = 'PLANNED' AND artifact_digest <> ''",
                (policy_ref, policy_ref, _utc_now(), goal_id, expected_revision),
            )
            if cur.rowcount != 1:
                raise TaskStoreError("goal_not_approvable")
            return self.get_goal(goal_id)

    def amend_goal(
        self, goal_id: str, *, expected_revision: int, objective: str,
        repository: str | None = None, executor_kind: str | None = None,
        orchestration_mode: str | None = None, binding_ref: str | None = None,
    ) -> GoalRecord:
        objective = objective.strip()
        if not objective:
            raise TaskStoreError("goal_objective_required")
        if any(value is not None and not isinstance(value, str) for value in (
            repository, executor_kind, orchestration_mode, binding_ref
        )):
            raise TaskStoreError("goal_configuration_invalid")
        with self._lock:
            current = self.get_goal(goal_id)
            if repository is not None and repository.strip() != current.repository:
                if self.research_goal_source(goal_id) is not None or self._legacy_dispatch_scope(goal_id) is not None:
                    raise TaskStoreError("research_goal_source_conflict")
            configuring = any(value is not None for value in (repository, executor_kind, orchestration_mode, binding_ref))
            if current.revision != expected_revision:
                raise TaskStoreError("goal_revision_mismatch")
            configuration = {
                "repository": current.repository if repository is None else repository.strip(),
                "executor_kind": current.executor_kind if executor_kind is None else executor_kind,
                "orchestration_mode": current.orchestration_mode if orchestration_mode is None else orchestration_mode,
                "binding_ref": current.binding_ref if binding_ref is None else binding_ref.strip(),
            }
            if configuring:
                if current.status not in {"DRAFT", "PLANNED", "APPROVED"} or self._conn.execute(
                    "SELECT 1 FROM platform_goal_task_links WHERE goal_id = ? LIMIT 1", (goal_id,)
                ).fetchone():
                    raise TaskStoreError("goal_configuration_not_editable")
                try:
                    raw_repository = configuration["repository"]
                    if len(raw_repository) > 500:
                        raise ValueError
                    configuration["repository"] = (
                        normalize_github_origin(raw_repository) if ":" in raw_repository
                        else normalize_repository_identity(raw_repository)
                    )
                except ValueError as exc:
                    raise TaskStoreError("invalid_goal_repository") from exc
                if configuration["executor_kind"] not in {"opencode", "deterministic_fixture", "codex", "claude_code"}:
                    raise TaskStoreError("unsupported_executor_kind")
                if configuration["orchestration_mode"] not in {"single", "sequential_team", "agent_team"}:
                    raise TaskStoreError("unsupported_orchestration_mode")
                agent_team = configuration["orchestration_mode"] == "agent_team"
                if (configuration["executor_kind"] in {"codex", "claude_code"}
                        and configuration["orchestration_mode"] not in {"single", "agent_team"}):
                    raise TaskStoreError(f"{configuration['executor_kind']}_single_mode_only")
                if configuration["executor_kind"] == "deterministic_fixture":
                    if configuration["orchestration_mode"] != "single" or configuration["binding_ref"]:
                        raise TaskStoreError("fixture_configuration_invalid")
                elif agent_team and not configuration["binding_ref"]:
                    pass  # every task routes through the agent roster by role
                elif not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,79}", configuration["binding_ref"]):
                    raise TaskStoreError("goal_binding_required")
                if objective == current.objective and all(
                    value == getattr(current, key) for key, value in configuration.items()
                ):
                    return current
            guard = (
                " AND status IN ('DRAFT', 'PLANNED', 'APPROVED') AND NOT EXISTS "
                "(SELECT 1 FROM platform_goal_task_links WHERE goal_id = platform_goals.id)"
                if configuring else ""
            )
            moving_repository = configuration["repository"] != current.repository
            if moving_repository:
                guard += (
                    " AND NOT EXISTS (SELECT 1 FROM platform_research_goal_sources WHERE goal_id = platform_goals.id)"
                    " AND NOT EXISTS (SELECT 1 FROM platform_research_goal_dispatch_scopes WHERE goal_id = platform_goals.id)"
                )
            cur = self._conn.execute(
                "UPDATE platform_goals SET objective = ?, status = 'DRAFT', revision = revision + 1, "
                "spec_markdown = '', plan_markdown = '', tasks_json = '[]', acceptance_json = '[]', "
                "artifact_digest = '', repository = ?, executor_kind = ?, orchestration_mode = ?, binding_ref = ?, "
                "policy_ref = ?, window_id = ?, updated_at = ? "
                "WHERE id = ? AND revision = ? AND status <> 'RUNNING'" + guard,
                (objective, configuration["repository"], configuration["executor_kind"],
                 configuration["orchestration_mode"], configuration["binding_ref"],
                 "" if configuring else current.policy_ref, "" if configuring else current.window_id,
                 _utc_now(), goal_id, expected_revision),
            )
            if cur.rowcount != 1:
                if moving_repository and (
                    self.research_goal_source(goal_id) is not None or self._legacy_dispatch_scope(goal_id) is not None
                ):
                    raise TaskStoreError("research_goal_source_conflict")
                raise TaskStoreError("goal_revision_mismatch")
            return self.get_goal(goal_id)

    def link_goal_task(
        self,
        goal_id: str,
        *,
        goal_revision: int,
        plan_task_id: str,
        task_id: str,
        dependencies: Sequence[str],
        seq: int,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO platform_goal_task_links "
                "(goal_id, goal_revision, plan_task_id, task_id, dependencies_json, seq) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (goal_id, goal_revision, plan_task_id, task_id, canonical_json(list(dependencies)), seq),
            )

    def mark_goal_running(self, goal_id: str, *, revision: int, window_id: str) -> GoalRecord:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE platform_goals SET status = 'RUNNING', window_id = ?, updated_at = ? "
                "WHERE id = ? AND revision = ? AND status = 'APPROVED'",
                (window_id, _utc_now(), goal_id, revision),
            )
            if cur.rowcount != 1:
                raise TaskStoreError("goal_not_launchable")
            return self.get_goal(goal_id)

    def escalate_goal_task(self, goal_id: str, *, goal_revision: int, plan_task_id: str, from_task_id: str,
                           to_task_id: str, from_role: str, to_role: str, reason: str) -> int:
        """Repoint one plan task's link to a stronger agent's task; returns the escalation step."""
        with self._lock:
            owns_transaction = not self._conn.in_transaction
            try:
                if owns_transaction:
                    self._conn.execute("BEGIN IMMEDIATE")
                if self.get_goal(goal_id).status == "SUPERSEDED":
                    raise TaskStoreError("goal_source_issue_closed")
                row = self._conn.execute(
                    "SELECT task_id FROM platform_goal_task_links WHERE goal_id = ? AND goal_revision = ? "
                    "AND plan_task_id = ?", (goal_id, goal_revision, plan_task_id)).fetchone()
                if row is None or row["task_id"] != from_task_id:
                    raise TaskStoreError("goal_task_escalation_conflict")
                step = int(self._conn.execute(
                    "SELECT COUNT(*) FROM platform_task_escalations WHERE goal_id = ? AND goal_revision = ? "
                    "AND plan_task_id = ?", (goal_id, goal_revision, plan_task_id)).fetchone()[0]) + 1
                self._conn.execute(
                    "UPDATE platform_goal_task_links SET task_id = ? WHERE goal_id = ? AND goal_revision = ? "
                    "AND plan_task_id = ? AND task_id = ?",
                    (to_task_id, goal_id, goal_revision, plan_task_id, from_task_id))
                self._conn.execute(
                    "INSERT INTO platform_task_escalations (goal_id, goal_revision, plan_task_id, step, from_task_id, "
                    "to_task_id, from_role, to_role, reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (goal_id, goal_revision, plan_task_id, step, from_task_id, to_task_id, from_role, to_role,
                     reason[:200], _utc_now()))
                if owns_transaction:
                    self._conn.execute("COMMIT")
            except BaseException:
                if owns_transaction:
                    self._conn.execute("ROLLBACK")
                raise
        return step

    def list_task_escalations(self, goal_id: str) -> tuple[Mapping[str, Any], ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT goal_revision, plan_task_id, step, from_task_id, to_task_id, from_role, to_role, reason, "
                "created_at FROM platform_task_escalations WHERE goal_id = ? ORDER BY plan_task_id, step",
                (goal_id,)).fetchall()
        return tuple(dict(row) for row in rows)

    def list_goal_tasks(self, goal_id: str) -> tuple[Mapping[str, Any], ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT l.goal_revision, l.plan_task_id, l.task_id, l.dependencies_json, l.seq, "
                "t.title, t.status, t.repository, t.orchestration_mode, t.failure_classification "
                "FROM platform_goal_task_links l JOIN tasks t ON t.id = l.task_id "
                "JOIN platform_goals g ON g.id = l.goal_id AND g.revision = l.goal_revision "
                "WHERE l.goal_id = ? AND l.plan_task_id NOT LIKE 'conflict-repair:%' ORDER BY l.seq ASC",
                (goal_id,),
            ).fetchall()
            return tuple(
                {
                    **dict(row),
                    "dependencies": tuple(json.loads(row["dependencies_json"] or "[]")),
                }
                for row in rows
            )

    def ready_window_tasks(self, window_id: str) -> tuple[str, ...]:
        """READY_FOR_REVIEW tasks of this window's goals, oldest goal and plan order first (#1462)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT l.task_id FROM platform_goals g "
                "JOIN platform_goal_task_links l ON l.goal_id = g.id AND l.goal_revision = g.revision "
                "JOIN tasks t ON t.id = l.task_id "
                "WHERE g.window_id = ? AND g.status <> 'SUPERSEDED' AND t.status = 'READY_FOR_REVIEW' "
                "AND NOT EXISTS (SELECT 1 FROM platform_research_goal_sources s WHERE s.goal_id = g.id) "
                "AND l.plan_task_id NOT LIKE 'conflict-repair:%' "
                "ORDER BY g.created_at ASC, l.seq ASC", (window_id,)).fetchall()
        return tuple(str(row["task_id"]) for row in rows)

    def goal_id_for_task(self, task_id: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT goal_id FROM platform_goal_task_links WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None:
                # A task replaced by a stronger agent keeps its Goal through the escalation record.
                row = self._conn.execute(
                    "SELECT goal_id FROM platform_task_escalations WHERE from_task_id = ?", (task_id,)
                ).fetchone()
            if row is None:
                raise TaskStoreError(f"goal_link_not_found:{task_id}")
            return str(row["goal_id"])

    @staticmethod
    def aggregate_concurrency(windows: Sequence[AutonomousWindowRecord]) -> int:
        """Tasks all these active windows may run at once; opening another run never adds up.

        One window keeps its own limit. Several share ``OWNER_RUNS_MAX_CONCURRENT``, or the
        largest limit the Owner confirmed for one of them.
        """
        limits = [window.max_concurrent_tasks for window in windows]
        return max(limits, default=0) if len(limits) < 2 else max(OWNER_RUNS_MAX_CONCURRENT, *limits)

    @staticmethod
    def is_strict_owner_window(window: AutonomousWindowRecord) -> bool:
        return (window.confirmation_mode != "DELEGATED_CONTROLLER"
                and window.max_tasks == 1 and window.max_concurrent_tasks == 1
                and window.max_retries == 0 and len(window.repositories) == 1
                and window.capabilities == ("execute_task",))

    @staticmethod
    def is_owner_window(window: AutonomousWindowRecord) -> bool:
        """A window the Owner confirmed with its exact Goals (owner_window.py)."""
        return window.confirmation_mode == OWNER_WINDOW_MODE

    def _owner_window_receipt_locked(self, window_id: str, goal_id: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM platform_operation_receipts WHERE window_id = ? AND subject_id = ? "
            "AND operation_type = ? AND decision = 'allowed' AND confirmation_mode = ? LIMIT 1",
            (window_id, goal_id, OWNER_WINDOW_RECEIPT, OWNER_WINDOW_MODE)).fetchone() is not None

    def check_owner_landing_scope(self, window: AutonomousWindowRecord, goal_id: str, *, identity: str = "") -> None:
        """Owner Window landing must match a confirmed Goal scope (or continuous landing window)."""
        self.require_github_goal(goal_id)
        if not self.is_owner_window(window):
            return  # Trusted internal landing policies retain their existing path.
        with self._lock:
            goal = self.get_goal(goal_id)
            recovery = window.capabilities == (OWNER_LANDING_CAPABILITY,)
            receipt = self._conn.execute(
                "SELECT evidence_json FROM platform_operation_receipts "
                "WHERE window_id=? AND subject_id=? AND operation_type=? AND decision='allowed' "
                "AND confirmation_mode=? ORDER BY seq LIMIT 1",
                (window.id, identity if recovery else goal_id,
                 OWNER_LANDING_RECOVERY_RECEIPT if recovery else OWNER_WINDOW_RECEIPT, OWNER_WINDOW_MODE),
            ).fetchone()
            evidence = json.loads(receipt["evidence_json"]) if receipt is not None else {}
            if window.continuous and not recovery:
                if (window.repositories != (goal.repository,)
                        or goal.window_id != window.id
                        or OWNER_LANDING_CAPABILITY not in window.capabilities
                        or receipt is None
                        or "goal_revision" not in evidence
                        or evidence.get("goal_revision") != goal.revision
                        or "artifact_digest" not in evidence
                        or evidence.get("artifact_digest") != goal.artifact_digest
                        or evidence.get("goal_id") != goal_id
                        or (evidence.get("reason") == "continuous_run_adoption"
                            and evidence.get("to_window_id") != window.id)
                        or (evidence.get("reason") != "continuous_run_adoption"
                            and OWNER_LANDING_CAPABILITY not in evidence.get("envelope", {}).get("capabilities", ()))):
                    raise TaskStoreError("landing_owner_scope_not_confirmed")
                return
            if (window.continuous or window.repositories != (goal.repository,)
                    or evidence.get("mechanism") != OWNER_TERMINAL_MECHANISM
                    or evidence.get("goals") != [goal_id]
                    or evidence.get("goal_revision") != goal.revision
                    or evidence.get("artifact_digest") != goal.artifact_digest):
                raise TaskStoreError("landing_owner_scope_not_confirmed")
            if recovery:
                if goal.status != "COMPLETED" or goal.window_id != evidence.get("source_window_id"):
                    raise TaskStoreError("landing_owner_scope_not_confirmed")
            elif (goal.window_id != window.id
                    or OWNER_LANDING_CAPABILITY not in evidence.get("envelope", {}).get("capabilities", ())):
                raise TaskStoreError("landing_owner_scope_not_confirmed")

    def check_owner_window_goal(self, window_id: str, goal_id: str) -> None:
        """Only Goals the Owner confirmed for this window may run in it."""
        window = self.get_window(window_id)
        if self.is_owner_window(window) and not self._owner_window_receipt_locked(window_id, goal_id):
            raise TaskStoreError("owner_window_goal_not_confirmed")

    def check_strict_task_admission(self, window_id: str, task_id: str) -> None:
        """Caller holds the store lock; claims call this inside BEGIN IMMEDIATE.

        This binds to the first launched Goal, not an Owner-selected Goal: legacy
        activation does not carry that identity or a selected executor. In an
        Owner window it also requires the Task's Goal to be one the Owner confirmed.
        """
        from .unknown_claim_isolation import refuse_held
        refuse_held(self.task_store, task_id)
        stale = self._conn.execute(
            "SELECT window_id FROM platform_coordinator_claims WHERE task_id = ? AND status = 'ACTIVE' "
            "AND window_id <> ?", (task_id, window_id)).fetchone()
        if (stale is not None and not self._window_current_locked(stale["window_id"])
                and self._stale_claim_unknown_locked(task_id, stale["window_id"], _utc_now_ms())):
            # A stopped window's leftover claim is as unknown as an expired one's (#1277).
            raise TaskStoreError("unknown_claim_task_held")
        window = self.get_window(window_id)
        if self.is_owner_window(window):
            row = self._conn.execute(
                "SELECT goal_id FROM platform_goal_task_links WHERE task_id = ?", (task_id,)).fetchone()
            if row is None or not self._owner_window_receipt_locked(window_id, row["goal_id"]):
                raise TaskStoreError("owner_window_goal_not_confirmed")
            return
        if not self.is_strict_owner_window(window):
            return
        goals = self.list_window_goals(window_id)
        if len(goals) != 1:
            raise TaskStoreError("strict_window_goal_binding_required")
        goal = goals[0]
        links = self.list_goal_tasks(goal.id)
        task = self.task_store.get_task(task_id)
        if (goal.status != "RUNNING"
                or goal.repository != window.repositories[0]
                or goal.orchestration_mode != "single" or len(goal.tasks) != 1
                or len(links) != 1 or links[0]["task_id"] != task_id
                or links[0]["goal_revision"] != goal.revision
                or task.repository != goal.repository
                or task.executor_kind != goal.executor_kind
                or task.binding_ref != goal.binding_ref
                or task.orchestration_mode != goal.orchestration_mode):
            raise TaskStoreError("strict_window_task_binding_mismatch")

    def active_reservation_task_ids(self, window_id: str) -> frozenset[str]:
        """Read the window's retained spend identities for candidate selection."""
        with self._lock:
            return frozenset(row["task_id"] for row in self._conn.execute(
                "SELECT task_id FROM platform_budget_reservations "
                "WHERE window_id = ? AND state = 'ACTIVE'", (window_id,),
            ))

    # Claim states that a host, not a failed resume, left behind: a dead owner's
    # claim (ACTIVE past expiry) or one a closed window retired.
    _HOST_LEFT_CLAIM_STATES = frozenset({"ACTIVE", "RETIRED"})

    def _free_host_resume_locked(self, *, continuous: bool, task_id: str, status: str,
                                 claim_status: str | None) -> bool:
        """A re-claim that neither spends nor is gated by the window's retries (#1538, decision B).

        Only in a continuous window, only for an INTERRUPTED task whose latest durable run
        the host reconciled after its lease expired (``orphan_stale_lease``), and only while
        no resume of it has failed since: the task's claim is absent or one the host left
        (see ``_HOST_LEFT_CLAIM_STATES``). A resume that fails abandons its claim as FAILED,
        so a persistent refusal spends retries as before instead of re-claiming every tick.
        """
        if not continuous or status != "INTERRUPTED":
            return False
        if claim_status is not None and claim_status not in self._HOST_LEFT_CLAIM_STATES:
            return False
        run = self._conn.execute(
            "SELECT recovery_classification FROM durable_runs WHERE task_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()
        return run is not None and run["recovery_classification"] == "orphan_stale_lease"

    def _zero_dispatch_resume_locked(
        self,
        *,
        task_id: str,
        status: str,
        execution_authority_sha: str | None = None,
        planning_sha: str | None = None,
    ) -> bool:
        """True when resuming an INTERRUPTED task cannot make any model/executor call.

        - ``POST_REVIEWER`` has already completed executor/reviewer work and only
          runs local deterministic validation.
        - A durable run recorded under a different host authority/planning SHA will
          be closed immediately as ``host_version_changed`` without dispatching.
        Gating either case on fresh provider quota strands finished or redeploy-
        obsolete work whenever a provider's quota probe is unavailable or full.
        """
        if status != "INTERRUPTED":
            return False
        run = self._conn.execute(
            "SELECT accepted_checkpoint, execution_authority_sha, planning_sha "
            "FROM durable_runs WHERE task_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if run is None:
            return False
        if run["accepted_checkpoint"] == "POST_REVIEWER":
            return True
        if (
            execution_authority_sha
            and run["execution_authority_sha"]
            and run["execution_authority_sha"] != execution_authority_sha
        ):
            return True
        if (
            planning_sha
            and run["planning_sha"]
            and run["planning_sha"] != planning_sha
        ):
            return True
        return False

    def is_zero_dispatch_resume(
        self,
        task_id: str,
        *,
        execution_authority_sha: str | None = None,
        planning_sha: str | None = None,
    ) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return False
            return self._zero_dispatch_resume_locked(
                task_id=task_id,
                status=str(row["status"] or ""),
                execution_authority_sha=execution_authority_sha,
                planning_sha=planning_sha,
            )

    def runnable_tasks(
        self, window_id: str, *, limit: int = 100, respect_attempt_limits: bool = False,
        respect_reservation_limits: bool = False,
    ) -> tuple[str, ...]:
        with self._lock:
            retained = None
            if respect_reservation_limits:
                window = self._conn.execute(
                    "SELECT * FROM platform_autonomous_windows WHERE id = ?", (window_id,),
                ).fetchone()
                if window is not None and self._new_reservation_denial(window):
                    retained = self.active_reservation_task_ids(window_id)
            # Limit ready tasks, not queue positions. The coordinator can also
            # exclude tasks past their own attempt limit before taking the slice.
            # The claim transaction rechecks both counters before spending.
            rows = self._conn.execute(
                "SELECT l.task_id, t.status, ((w.confirmation_mode='OWNER_WINDOW' AND w.expires_at='') OR w.tasks_started < w.max_tasks) AS fresh_budget, "
                "w.retries_used < w.max_retries AS retry_budget, "
                "(w.confirmation_mode='OWNER_WINDOW' AND w.expires_at='') AS continuous_window, "
                "(SELECT c.status FROM platform_coordinator_claims c WHERE c.task_id = t.id) AS claim_status "
                "FROM platform_goal_task_links l "
                "JOIN platform_goals g ON g.id = l.goal_id AND g.revision = l.goal_revision "
                "JOIN tasks t ON t.id = l.task_id "
                "LEFT JOIN platform_autonomous_windows w ON w.id = g.window_id "
                "WHERE g.window_id = ? AND g.status = 'RUNNING' AND t.status IN ('QUEUED', 'INTERRUPTED', 'QUOTA_WAIT') "
                "AND l.plan_task_id NOT LIKE 'conflict-repair:%' "
                "AND NOT EXISTS ("
                "SELECT 1 FROM json_each(l.dependencies_json) dependency "
                "WHERE NOT EXISTS ("
                "SELECT 1 FROM platform_goal_task_links predecessor "
                "JOIN tasks predecessor_task ON predecessor_task.id = predecessor.task_id "
                "WHERE predecessor.goal_id = l.goal_id "
                "AND predecessor.goal_revision = l.goal_revision "
                "AND predecessor.plan_task_id = dependency.value "
                "AND predecessor_task.status IN ('READY_FOR_REVIEW', 'READY_FOR_REVIEW_FIXTURE')"
                ")) "
                "ORDER BY g.created_at ASC, l.seq ASC",
                (window_id,),
            ).fetchall()
            ready = []
            for row in rows:
                if retained is not None and row["task_id"] not in retained:
                    continue
                try:
                    self.check_strict_task_admission(window_id, row["task_id"])
                except TaskStoreError:
                    continue
                status = row["status"]
                if respect_attempt_limits and (
                    (status == "QUEUED" and not row["fresh_budget"])
                    or (status == "QUOTA_WAIT" and not row["retry_budget"])
                ):
                    continue
                # A host-side interruption in a continuous run is not gated by retries at all.
                if (respect_attempt_limits and status == "INTERRUPTED" and not row["retry_budget"]
                        and not self._free_host_resume_locked(
                            continuous=bool(row["continuous_window"]), task_id=row["task_id"],
                            status=status, claim_status=row["claim_status"])):
                    continue
                ready.append(row["task_id"])
                if len(ready) >= max(1, min(limit, 500)):
                    break
            return tuple(ready)

    def supersede_closed_issue_goal(self, goal_id: str, *, revision: int) -> bool:
        """Stop a goal while preserving its existing attempts and receipts."""
        with self._lock:
            changed = self._conn.execute(
                "UPDATE platform_goals SET status = 'SUPERSEDED', updated_at = ? "
                "WHERE id = ? AND revision = ? AND status IN "
                "('DRAFT', 'PLANNED', 'APPROVED', 'RUNNING', 'BLOCKED', 'COMPLETED') "
                "AND NOT EXISTS (SELECT 1 FROM platform_landing_state "
                "WHERE goal_id = platform_goals.id AND phase = 'COMPLETE') "
                # Its own confirmed merge closes the issue. Anything short of confirmed still
                # yields to the Owner closing it; see restore_merged_goal for the race.
                "AND NOT EXISTS (SELECT 1 FROM platform_landing_state AS l JOIN platform_landing_operations AS o "
                "ON o.identity = l.identity WHERE l.goal_id = platform_goals.id AND o.operation = 'merge' "
                "AND o.status = 'SUCCEEDED')",
                (_utc_now(), goal_id, revision),
            )
            return (bool(changed.rowcount) or self.get_goal(goal_id).status == "SUPERSEDED"
                    or bool(self._conn.execute(
                        "SELECT 1 FROM platform_landing_state WHERE goal_id = ? AND phase = 'COMPLETE'",
                        (goal_id,),
                    ).fetchone()))

    def complete_merged_goal(self, goal_id: str) -> None:
        """A merged goal is COMPLETED: one still shown RUNNING because its review ran inside
        the landing loop, or one superseded by the issue its own merge closed.

        Only with a COMPLETE landing, a confirmed merge and every linked task finished, so
        nothing is ever dispatched again by this and no status is ever moved back.
        """
        with self._lock:
            self._conn.execute(
                "UPDATE platform_goals SET status = 'COMPLETED', updated_at = ? WHERE id = ? AND status IN ('RUNNING', 'SUPERSEDED') "
                "AND EXISTS (SELECT 1 FROM platform_landing_state AS l JOIN platform_landing_operations AS o "
                "ON o.identity = l.identity WHERE l.goal_id = platform_goals.id AND l.phase = 'COMPLETE' "
                "AND o.operation = 'merge' AND o.status = 'SUCCEEDED') "
                "AND EXISTS (SELECT 1 FROM platform_goal_task_links AS k WHERE k.goal_id = platform_goals.id "
                "AND k.goal_revision = platform_goals.revision) "
                "AND NOT EXISTS (SELECT 1 FROM platform_goal_task_links AS k JOIN tasks AS t ON t.id = k.task_id "
                "WHERE k.goal_id = platform_goals.id AND k.goal_revision = platform_goals.revision "
                "AND k.plan_task_id NOT LIKE 'conflict-repair:%' AND t.status <> 'READY_FOR_REVIEW')",
                (_utc_now(), goal_id))

    def refresh_goal_status(self, goal_id: str) -> GoalRecord:
        links = self.list_goal_tasks(goal_id)
        if not links:
            return self.get_goal(goal_id)
        # A rejected model review whose producer repair is still alive is not a
        # blocker: the repair must run and the review is then refreshed. Counting
        # it as BLOCKED stranded every repair, because only RUNNING goals have
        # their QUEUED tasks claimed (2026-11-15, #1530/#1521 goals).
        current = {str(link["task_id"]): link for link in links}
        revision = int(links[0]["goal_revision"])
        escalations = [row for row in self.list_task_escalations(goal_id)
                       if int(row["goal_revision"]) == revision]
        # The repair may itself be replaced later (an Owner retry, a quota or
        # routing retry): those steps continue the same producer chain, so the
        # review waits on whichever attempt now holds the producer's link.
        repair_holder = {}
        for row in escalations:
            if not str(row["reason"]).startswith("model_review_repair:"):
                continue
            plan_task_id, step = row["plan_task_id"], int(row["step"])
            chain = {str(row["to_task_id"])} | {
                str(later["to_task_id"]) for later in escalations
                if later["plan_task_id"] == plan_task_id and int(later["step"]) > step}
            holder = next((task_id for task_id, link in current.items()
                           if link["plan_task_id"] == plan_task_id and task_id in chain), None)
            if holder is not None:
                repair_holder[str(row["reason"]).split(":", 1)[1]] = holder
        awaiting_repair = {
            task_id for task_id, link in current.items()
            if ((link["status"], link["failure_classification"]) in {
                ("FAILED", "model_review_rejected"),
                # A rejection first parked for budget, repaired once the budget was free (#1551).
                ("BLOCKED", "routing_retry_budget_exhausted")})
            and task_id in repair_holder
            and current[repair_holder[task_id]]["status"] not in {"FAILED", "BLOCKED", "CANCELLED"}
        }
        statuses = {str(link["status"]) for task_id, link in current.items()
                    if task_id not in awaiting_repair}
        if awaiting_repair and statuses <= {"READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE"}:
            status = "RUNNING"  # the repaired artifact still needs its refreshed review
        elif statuses <= {"READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE"}:
            status = "COMPLETED"
        elif statuses & {"FAILED", "BLOCKED", "CANCELLED"}:
            status = "BLOCKED"
        else:
            status = "RUNNING"
        prior_goal = self.get_goal(goal_id)
        with self._lock:
            self._conn.execute(
                "UPDATE platform_goals SET status = ?, updated_at = ? "
                "WHERE id = ? AND status <> ? AND status <> 'SUPERSEDED'",
                (status, _utc_now(), goal_id, status),
            )
        if (
            status in {"COMPLETED", "BLOCKED"}
            and prior_goal.status not in {status, "SUPERSEDED"}
            and os.environ.get("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED") == "1"
        ):
            self._record_terminal_goal_outcome(
                prior_goal=prior_goal,
                revision=revision,
                status=status,
                links=links,
                escalations=escalations,
            )
        return self.get_goal(goal_id)

    def _record_terminal_goal_outcome(
        self,
        *,
        prior_goal: GoalRecord,
        revision: int,
        status: str,
        links: Sequence[Mapping[str, Any]],
        escalations: Sequence[Mapping[str, Any]],
    ) -> None:
        """Emit one best-effort goal outcome for break-even learning (#1267).

        The economic mode follows what actually executed, not the routing
        label: one implementing task plus its independent review is a single
        agent's work (the review is verification, not collaboration), however
        the Goal was routed. Cost spans every attempt of the revision,
        including failed and escalated ones, so retry waste stays in the price.
        One outcome per revision: a later BLOCKED or COMPLETED replaces an
        earlier failure, never an accepted result. A COMPLETED goal counts as
        accepted only when every executing task has verified functional evidence.
        """
        try:
            from .functional_validation import functional_evidence
            from .multi_account.dispatch import record_goal_outcome
            review_ids = {
                str(task.get("id")) for task in prior_goal.tasks
                if task.get("kind") == "review" or task.get("agent_role") == "reviewer"}
            executing = {str(row["plan_task_id"]) for row in links} - review_ids
            task_ids = [str(row["task_id"]) for row in links]
            for row in escalations:
                for key in ("from_task_id", "to_task_id"):
                    prior_id = row.get(key)
                    if prior_id and str(prior_id) not in task_ids:
                        task_ids.append(str(prior_id))
            total_cost: float | None = 0.0
            total_wall: float | None = 0.0
            for tid in task_ids:
                metrics = task_feedback_metrics(self.task_store, tid)
                cost, wall = metrics.get("cost_units"), metrics.get("wall_seconds")
                known_cost = isinstance(cost, (int, float)) and not isinstance(cost, bool)
                total_cost = total_cost + float(cost) if total_cost is not None and known_cost else None
                known_wall = isinstance(wall, (int, float)) and not isinstance(wall, bool) and wall > 0
                total_wall = total_wall + float(wall) if total_wall is not None and known_wall else None
            if not executing:
                return
            executing_task_ids = [
                str(row["task_id"]) for row in links
                if str(row["plan_task_id"]) in executing
            ]
            verified = status == "COMPLETED" and bool(executing_task_ids) and all(
                functional_evidence(self.task_store.get_task(tid)).get("verified") is True
                for tid in executing_task_ids
            )
            record_goal_outcome({
                "outcome_id": f"goal:{prior_goal.id}:r{revision}",
                "mode": "single" if len(executing) == 1 else "agent_team",
                "accepted": verified,
                "cost_units": None if total_cost is None else round(total_cost, 6),
                "task_count": len(executing),
                "wall_seconds": None if total_wall is None else round(total_wall, 3),
            })
        except Exception:  # noqa: BLE001 - learning must never block goal status transitions
            pass

    # Window rebind (#1277) -------------------------------------------

    _STALE_CLAIMS_SQL = (
        "SELECT claim.task_id, claim.window_id, claim.epoch, claim.owner, task.repository "
        "FROM platform_coordinator_claims AS claim "
        "JOIN platform_autonomous_windows AS w ON w.id = claim.window_id "
        "JOIN tasks AS task ON task.id = claim.task_id "
        "WHERE claim.status = 'ACTIVE' AND claim.expires_at_ms <= ? AND w.status <> 'ACTIVE' "
        "AND task.status IN ({}) ORDER BY claim.task_id").format(
            ",".join("'%s'" % state for state in sorted(REBINDABLE_TASK_STATES | TERMINAL_TASK_STATES)))

    def claim_holds(self, *, now_ms: int | None = None) -> dict[str, int]:
        """Active coordinator claims that may still be live, and stale ones a new window may retire.

        Stale: the lease has expired, its window is no longer ACTIVE (stopped, expired,
        blocked) and its task is not in flight. Nothing can resume such a claim: resume
        needs an active window, and rebind refuses Owner windows. Counting it as a hold
        made one stopped Owner window block every later one (2026-11-14).
        """
        now_ms = _utc_now_ms() if now_ms is None else now_ms
        with self._lock:
            active = self._conn.execute(
                "SELECT COUNT(*) FROM platform_coordinator_claims WHERE status = 'ACTIVE'").fetchone()[0]
            stale = len(self._conn.execute(self._STALE_CLAIMS_SQL, (now_ms,)).fetchall())
        return {"live": active - stale, "stale": stale}

    def retire_stale_claims(self, *, to_window_id: str, now_ms: int | None = None) -> tuple[str, ...]:
        """Retire stale claims (see ``claim_holds``) as rebind does; call inside the admitting transaction.

        Claims that hold an attempt with unknown outside effects stay ACTIVE (rebind keeps
        them too). Usage of a retired attempt is unknown: its reservation becomes UNKNOWN,
        never released or refunded; this includes claims of tasks that already finished,
        whose result is then not settled from this claim. Each retirement leaves a receipt.
        """
        now_ms = _utc_now_ms() if now_ms is None else now_ms
        retired = []
        from .unknown_claim_isolation import held_task
        with self._lock:
            for row in self._conn.execute(self._STALE_CLAIMS_SQL, (now_ms,)).fetchall():
                # An attempt with unknown outside effects (#1206/#1277) keeps its claim ACTIVE:
                # that row is the hold. It no longer blocks admission, but it is never retired here.
                if held_task(self._conn, row["task_id"]) or self._stale_claim_unknown_locked(
                        row["task_id"], row["window_id"], now_ms):
                    continue
                updated = self._conn.execute(
                    "UPDATE platform_coordinator_claims SET status = 'RETIRED', updated_at = ? "
                    "WHERE task_id = ? AND window_id = ? AND epoch = ? AND status = 'ACTIVE' AND expires_at_ms <= ?",
                    (_utc_now(), row["task_id"], row["window_id"], row["epoch"], now_ms))
                if updated.rowcount != 1:
                    raise TaskStoreError("coordinator_claim_fenced")
                self._conn.execute(
                    "UPDATE platform_budget_reservations SET state = 'UNKNOWN', updated_at = ?, reconciled_at = ? "
                    "WHERE task_id = ? AND claim_epoch = ? AND window_id = ? AND state = 'ACTIVE'",
                    (_utc_now(), _utc_now(), row["task_id"], row["epoch"], row["window_id"]))
                self.append_receipt(
                    window_id=row["window_id"], operation_type="claim_retirement", capability="not_applicable",
                    repository=row["repository"], subject_id=row["task_id"], decision="not_evaluated",
                    reason="window_closed_claim_expired",
                    input_payload={"task_id": row["task_id"], "claim_epoch": row["epoch"],
                                   "claim_owner": row["owner"], "to_window_id": to_window_id},
                    result=f"retired_for:{to_window_id}")
                retired.append(row["task_id"])
        return tuple(retired)

    def recover_orphaned_preparations(self, *, now_ms: int | None = None) -> tuple[str, ...]:
        """Close pre-dispatch interruptions the active windows hold, then settle dead claims (2026-11-17).

        A host restart during workspace preparation used to leave the task INTERRUPTED
        (``orphan_stale_lease``) with nothing to resume: durable resume has no
        reconstruction path before PRE_PLANNER, and only FAILED/BLOCKED tasks escalate.
        Each such task of an active window's goals is closed as FAILED
        ``orphaned_preparation`` (a host fault the goal retries without spending
        max_retries) in its own transaction, re-checked inside it: still INTERRUPTED,
        latest run still ``orphan_stale_lease``, not held, ``_stranded_source_refusal``
        empty and every pre-dispatch condition true. Afterwards the ACTIVE but expired
        claim a dead owner left on any ``orphaned_preparation`` task is settled FAILED
        under its own owner/epoch; an unexpired claim is never touched.
        """
        from .goal_service import _stranded_source_refusal
        from .run_store import ORPHANED_PREPARATION, pre_dispatch_interruption
        from .unknown_claim_isolation import held_task
        windows = self.active_windows()
        closed: list[str] = []
        with self._lock:
            now_ms = _utc_now_ms() if now_ms is None else now_ms
            candidates = [row["task_id"] for window in windows for row in self._conn.execute(
                "SELECT t.id AS task_id FROM platform_goals g "
                "JOIN platform_goal_task_links l ON l.goal_id = g.id AND l.goal_revision = g.revision "
                "JOIN tasks t ON t.id = l.task_id "
                "WHERE g.window_id = ? AND t.status = 'INTERRUPTED' ORDER BY g.id, l.seq",
                (window.id,)).fetchall()]
            for task_id in candidates:
                if self._conn.in_transaction:
                    break
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    run = self._conn.execute(
                        "SELECT run_id, recovery_classification FROM durable_runs WHERE task_id = ? "
                        "ORDER BY created_at DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()
                    task = self._conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
                    if (task is None or task["status"] != "INTERRUPTED" or run is None
                            or run["recovery_classification"] != "orphan_stale_lease"
                            or held_task(self._conn, task_id)
                            or _stranded_source_refusal(self._conn, task_id)
                            or not pre_dispatch_interruption(self._conn, self.task_store.get_task(task_id),
                                                             now_ms=now_ms)):
                        self._conn.execute("ROLLBACK")
                        continue
                    now = _utc_now()
                    changed = self._conn.execute(
                        "UPDATE tasks SET status = 'FAILED', failure_classification = ?, failure_detail = ?, "
                        "failure_at = ?, updated_at = ? WHERE id = ? AND status = 'INTERRUPTED'",
                        (ORPHANED_PREPARATION, "interrupted before anything was dispatched", now, now,
                         task_id)).rowcount
                    if changed != 1:
                        self._conn.execute("ROLLBACK")
                        continue
                    self.task_store._append_event(
                        task_id=task_id, event_type="EXECUTOR_FINISHED", title="Orphaned preparation failed",
                        description=f"failure_classification={ORPHANED_PREPARATION}",
                        metadata={"failure_classification": ORPHANED_PREPARATION, "run_id": run["run_id"],
                                  "previous_status": "INTERRUPTED"})
                    self._conn.execute("COMMIT")
                    closed.append(task_id)
                except BaseException:
                    self._conn.execute("ROLLBACK")
                    raise
            claims = self._conn.execute(
                "SELECT c.task_id, c.window_id, c.owner, c.epoch FROM platform_coordinator_claims c "
                "JOIN tasks t ON t.id = c.task_id WHERE c.status = 'ACTIVE' AND c.expires_at_ms <= ? "
                "AND t.status = 'FAILED' AND t.failure_classification = ? ORDER BY c.task_id",
                (now_ms, ORPHANED_PREPARATION)).fetchall()
        for claim in claims:
            try:
                self._finalize_task_claim(
                    window_id=claim["window_id"], task_id=claim["task_id"], owner=claim["owner"],
                    epoch=int(claim["epoch"]), claim_status="FAILED", count_completion=False,
                    receipt_reason="orphaned_preparation_claim_settled",
                    receipt_result=f"dead_owner_claim_expired:{claim['owner']}"[:220])
            except TaskStoreError:
                continue  # held, fenced or awaiting a quota pause: the claim stays as it is
        return tuple(closed)

    def rebind_goal_to_window(self, goal_id: str, *, window_id: str, reason: str = "owner_rebind") -> dict[str, Any]:
        """Move a stranded Goal's unfinished tasks under a new, explicitly activated window.

        Never extends the old window. Trusted host/Owner entry only: callers are the
        native-session HTTP route and explicit activation adoption, not the renderer.
        """
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                outcome = self._rebind_goal_locked(goal_id, window_id=window_id, reason=reason)
                cur.execute("COMMIT")
                return outcome
            except BaseException as exc:
                self._conn.rollback()
                if isinstance(exc, TaskStoreError) and str(exc) == "receipt_persistence_failed":
                    self._conn.execute("UPDATE platform_autonomous_windows SET status='BLOCKED', "
                                       "stop_reason='receipt_persistence_failed', updated_at=? WHERE id=?",
                                       (_utc_now(), window_id))
                if not isinstance(exc, Exception) or isinstance(exc, TaskStoreError):
                    raise
                raise TaskStoreError(f"goal_rebind_failed:{exc}") from exc

    def _window_current_locked(self, window_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM platform_autonomous_windows WHERE id = ? AND status = 'ACTIVE' "
            "AND julianday(starts_at) <= julianday(?) AND ((confirmation_mode='OWNER_WINDOW' AND expires_at='') OR julianday(expires_at)>julianday(?))",
            (window_id, _utc_now_precise(), _utc_now_precise())).fetchone()
        return row is not None

    def _rebind_goal_locked(self, goal_id: str, *, window_id: str, reason: str) -> dict[str, Any]:
        """Caller holds the store lock inside BEGIN IMMEDIATE; all checks precede any write."""
        from .unknown_claim_isolation import held_task
        goal = self.get_goal(goal_id)
        if goal.status == "RUNNING" and goal.window_id == window_id:
            # A concurrent or repeated rebind already won; nothing is charged twice.
            return {"goal_id": goal.id, "window_id": window_id, "status": "ALREADY_BOUND",
                    "from_window_id": "", "tasks": [], "held_tasks": [], "retired_claims": []}
        if goal.status != "RUNNING" or not goal.window_id:
            raise TaskStoreError("goal_not_rebindable")
        old = self.get_window(goal.window_id)
        if self._window_current_locked(old.id):
            raise TaskStoreError("goal_window_still_active")
        window = self.get_window(window_id)
        if not self._window_current_locked(window.id):
            raise TaskStoreError("rebind_window_not_active")
        if self.is_strict_owner_window(window):
            # Strict Owner windows bind exactly one natively admitted Goal.
            raise TaskStoreError("rebind_strict_window_unsupported")
        if self.is_owner_window(window) and not window.continuous:
            # Owner windows run exactly the Goals the Owner confirmed; nothing moves in.
            # Moving out after expiry stays possible, as for any other window.
            raise TaskStoreError("rebind_owner_window_unsupported")
        adoption_evidence = None
        if window.continuous:
            if (not self.is_owner_window(old) or old.stop_reason not in {
                    "window_expired", "window_task_budget_exhausted", "window_token_budget_exhausted"}):
                raise TaskStoreError("continuous_adoption_not_exhausted")
            source = self._conn.execute(
                "SELECT evidence_json FROM platform_operation_receipts WHERE window_id=? AND subject_id=? "
                "AND operation_type=? AND confirmation_mode=? AND decision='allowed'",
                (old.id, goal.id, OWNER_WINDOW_RECEIPT, OWNER_WINDOW_MODE)).fetchall()
            target = self._conn.execute(
                "SELECT evidence_json FROM platform_operation_receipts WHERE window_id=? "
                "AND operation_type=? AND confirmation_mode=? AND decision='allowed' ORDER BY created_at,id LIMIT 1",
                (window.id, OWNER_WINDOW_RECEIPT, OWNER_WINDOW_MODE)).fetchone()
            if len(source) != 1 or target is None:
                raise TaskStoreError("owner_window_receipt_missing")
            previous = json.loads(source[0]["evidence_json"])
            # A generic historical stop reason cannot extend a one-time consent.
            if previous.get("envelope", {}).get("once"):
                raise TaskStoreError("continuous_adoption_single_run")
            current = json.loads(target["evidence_json"])
            # The target runs until the Owner stops it, so it uses the live pool when the
            # host provides one (Owner decision 2026-11-17, #1667); else both receipts' overlap.
            from .window_pool import eligible_pool
            pool, pool_source = eligible_pool(
                self.task_store, [entry for entry in previous["approved_pool"] if entry in current["approved_pool"]],
                continuous=True)
            if any(self.task_store.get_task(link["task_id"]).binding_ref not in {
                    entry["binding_ref"] for entry in pool} for link in self.list_goal_tasks(goal.id)):
                raise TaskStoreError("continuous_adoption_binding_outside_pool")
            adoption_evidence = {**previous, "approved_pool": pool, "from_window_id": old.id,
                                 "to_window_id": window.id, "reason": "continuous_run_adoption",
                                 "pool_source": pool_source}
        if goal.repository not in window.repositories:
            raise TaskStoreError("rebind_window_repository_mismatch")
        links = self.list_goal_tasks(goal.id)
        unfinished = [link for link in links if link["status"] in REBINDABLE_TASK_STATES]
        if any(link["status"] not in REBINDABLE_TASK_STATES | TERMINAL_TASK_STATES for link in links):
            raise TaskStoreError("goal_task_in_flight")
        if not unfinished:
            raise TaskStoreError("goal_has_no_unfinished_tasks")
        now_ms = _utc_now_ms()
        planned: list[dict[str, Any]] = []
        held: list[str] = []
        for link in unfinished:
            task = self.task_store.get_task(link["task_id"])
            if task.status not in REBINDABLE_TASK_STATES:
                raise TaskStoreError("goal_task_in_flight")
            if task.repository not in window.repositories:
                raise TaskStoreError("rebind_window_repository_mismatch")
            if held_task(self._conn, task.id) or self._stale_claim_unknown_locked(task.id, old.id, now_ms):
                # Unknown external side effects stay on HOLD (#1206): the claim and its
                # reservation are retained and the scheduler keeps refusing the task.
                held.append(task.id)
                continue
            if self._conn.execute("SELECT 1 FROM durable_runs WHERE task_id = ? AND lease_expiry_ms > ?",
                                  (task.id, now_ms)).fetchone() is not None:
                raise TaskStoreError("goal_task_claim_live")
            operation = "resume_task" if task.status in {"INTERRUPTED", "QUOTA_WAIT"} else "execute_task"
            if operation not in window.capabilities:
                raise TaskStoreError(f"rebind_window_missing_{operation}_capability")
            claim = self._conn.execute(
                "SELECT * FROM platform_coordinator_claims WHERE task_id = ? AND status = 'ACTIVE'",
                (task.id,)).fetchone()
            if claim is not None and int(claim["expires_at_ms"]) > now_ms:
                raise TaskStoreError("goal_task_claim_live")
            if claim is not None and claim["window_id"] != old.id:
                raise TaskStoreError("goal_task_claim_window_mismatch")
            planned.append({"task_id": task.id, "status": task.status, "operation": operation, "claim": claim})
        if not planned:
            raise TaskStoreError("goal_unfinished_tasks_held")
        queued = sum(1 for item in planned if item["status"] == "QUEUED")
        interrupted = len(planned) - queued
        tasks_remaining = window.max_tasks - window.tasks_started
        if not window.continuous and (queued > tasks_remaining or (interrupted and tasks_remaining < 1)):
            raise TaskStoreError("rebind_window_task_budget_insufficient")
        if interrupted > window.max_retries - window.retries_used:
            raise TaskStoreError("rebind_window_retry_budget_insufficient")
        retired = []
        for item in planned:
            claim = item.pop("claim")
            if claim is None:
                continue
            epoch = int(claim["epoch"])
            updated = self._conn.execute(
                "UPDATE platform_coordinator_claims SET status = 'RETIRED', updated_at = ? "
                "WHERE task_id = ? AND window_id = ? AND epoch = ? AND status = 'ACTIVE' AND expires_at_ms <= ?",
                (_utc_now(), item["task_id"], old.id, epoch, now_ms))
            if updated.rowcount != 1:
                raise TaskStoreError("coordinator_claim_fenced")
            # Usage of the abandoned attempt is unknown: no release, refund or zero-cost inference.
            self._conn.execute(
                "UPDATE platform_budget_reservations SET state = 'UNKNOWN', updated_at = ?, reconciled_at = ? "
                "WHERE task_id = ? AND claim_epoch = ? AND window_id = ? AND state = 'ACTIVE'",
                (_utc_now(), _utc_now(), item["task_id"], epoch, old.id))
            self.append_receipt(
                window_id=old.id, operation_type="claim_retirement", capability="not_applicable",
                repository=goal.repository, subject_id=item["task_id"], decision="not_evaluated",
                reason="goal_rebound_to_window",
                input_payload={"task_id": item["task_id"], "claim_epoch": epoch,
                               "claim_owner": claim["owner"], "to_window_id": window.id},
                result=f"retired:{window.id}")
            retired.append({"task_id": item["task_id"], "window_id": old.id, "epoch": epoch})
        moved = self._conn.execute(
            "UPDATE platform_goals SET window_id = ?, updated_at = ? "
            "WHERE id = ? AND window_id = ? AND status = 'RUNNING'",
            (window.id, _utc_now(), goal.id, old.id))
        if moved.rowcount != 1:
            raise TaskStoreError("goal_not_rebindable")
        if adoption_evidence is not None:
            receipt = self.append_receipt(
                window_id=window.id, operation_type=OWNER_WINDOW_RECEIPT, capability="execute_task",
                repository=goal.repository, subject_id=goal.id, decision="allowed",
                reason="continuous_run_adoption", input_payload={"from_window_id": old.id, "goal_id": goal.id},
                result=sha256_json(adoption_evidence))
            self._conn.execute("UPDATE platform_operation_receipts SET evidence_json=?, confirmation_mode=? WHERE id=?",
                               (canonical_json(adoption_evidence), OWNER_WINDOW_MODE, receipt.id))
        self.append_receipt(
            window_id=window.id, operation_type="goal_window_rebind", capability="not_applicable",
            repository=goal.repository, subject_id=goal.id, decision="allowed", reason=reason,
            input_payload={"goal_id": goal.id, "from_window_id": old.id, "to_window_id": window.id,
                           "tasks": [item["task_id"] for item in planned], "held_tasks": held,
                           "retired_claims": [item["task_id"] for item in retired]},
            result=f"rebound:{len(planned)}:held:{len(held)}")
        return {"goal_id": goal.id, "window_id": window.id, "status": "REBOUND",
                "from_window_id": old.id, "tasks": planned, "held_tasks": held, "retired_claims": retired}

    def window_adopted_goals(self, window_id: str) -> tuple[str, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT subject_id FROM platform_operation_receipts WHERE window_id = ? "
                "AND operation_type = 'goal_window_rebind' AND reason = 'adopted_on_activation' "
                "ORDER BY created_at, id", (window_id,)).fetchall()
        return tuple(str(row["subject_id"]) for row in rows)

    def _stale_claim_unknown_locked(self, task_id: str, window_id: str, now_ms: int) -> bool:
        """held_task's evidence test for any non-current window, not only a time-expired one.

        A STOPPED or BLOCKED window can end before its expires_at; its leftover claim
        is just as unknown and must not be retired into a fresh run.
        """
        return self._conn.execute(
            "SELECT 1 FROM platform_coordinator_claims c JOIN tasks t ON t.id = c.task_id "
            "WHERE c.task_id = ? AND c.window_id = ? AND c.status = 'ACTIVE' AND c.expires_at_ms <= ? "
            "AND t.status IN ('FAILED', 'INTERRUPTED') AND NOT EXISTS (SELECT 1 FROM durable_runs r "
            "JOIN durable_external_operations o ON o.run_id = r.run_id WHERE r.task_id = c.task_id)",
            (task_id, window_id, now_ms)).fetchone() is not None

    def stranded_goals(self, *, limit: int = 100) -> tuple[dict[str, Any], ...]:
        """RUNNING Goals whose unfinished tasks are bound to a window that can no longer dispatch."""
        now = _utc_now_precise()
        with self._lock:
            rows = self._conn.execute(
                "SELECT g.id AS goal_id, g.title, g.window_id, COALESCE(w.status, 'MISSING') AS window_status, "
                "SUM(t.status = 'QUEUED') AS queued, SUM(t.status = 'INTERRUPTED') AS interrupted, "
                "SUM(t.status = 'QUOTA_WAIT') AS quota_wait "
                "FROM platform_goals g "
                "JOIN platform_goal_task_links l ON l.goal_id = g.id AND l.goal_revision = g.revision "
                "JOIN tasks t ON t.id = l.task_id "
                "LEFT JOIN platform_autonomous_windows w ON w.id = g.window_id "
                "WHERE g.status = 'RUNNING' AND t.status IN ('QUEUED', 'INTERRUPTED', 'QUOTA_WAIT') "
                "AND (w.id IS NULL OR w.status <> 'ACTIVE' OR julianday(w.expires_at) <= julianday(?)) "
                "GROUP BY g.id ORDER BY g.created_at ASC LIMIT ?",
                (now, max(1, min(limit, 500)))).fetchall()
        return tuple({**dict(row), "window_status": ("EXPIRED" if row["window_status"] == "ACTIVE"
                                                     else row["window_status"])} for row in rows)

    # Autonomous windows and receipts ---------------------------------

    def window_policy_binding(self, window_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM platform_autonomous_windows WHERE id = ?", (window_id,)).fetchone()
            if row is None:
                raise TaskStoreError("window_not_found")
            return {"canonical_policy": json.loads(row["canonical_policy_json"]),
                    "policy_digest_sha256": row["canonical_policy_digest"],
                    "confirmation_mode": row["confirmation_mode"],
                    "confirmation_provenance": json.loads(row["confirmation_provenance_json"]),
                    "delegation_slot_id": row["delegation_slot_id"],
                    "authority": json.loads(row["policy_authority_json"])}

    def _run_host_sql_admission(self, callback: Callable[[str], None], window_id: str) -> None:
        """Keep a trusted SQL callback inside its caller's transaction."""
        def deny_callback_tx(action, operation, _name, _database, _source):
            if action == sqlite3.SQLITE_TRANSACTION and operation in {"COMMIT", "ROLLBACK"}:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        self._conn.set_authorizer(deny_callback_tx)
        # An implicit rollback must not let subsequent statements autocommit.
        self._conn.set_progress_handler(lambda: 0 if self._conn.in_transaction else 1, 1)
        try:
            callback(window_id)
        finally:
            self._conn.set_progress_handler(None, 0)
            self._conn.set_authorizer(None)
        if not self._conn.in_transaction:
            raise TaskStoreError("host_atomic_admission_committed_early")

    def append_owner_window_goals(self, window_id: str, goal_ids: tuple[str, ...],
                                  callback: Callable[[str], None]) -> AutonomousWindowRecord:
        """Append only the confirmed Goals, retaining the run and its existing work."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                window = self.get_window(window_id)
                if not window.continuous or not self._window_current_locked(window_id):
                    raise TaskStoreError("window_not_active")
                before = {goal.id: goal for goal in self.list_window_goals(window_id)}
                self._run_host_sql_admission(callback, window_id)
                after = {goal.id: goal for goal in self.list_window_goals(window_id)}
                if (self.get_window(window_id) != window or set(after) != set(before) | set(goal_ids)
                        or any(after.get(key) != value for key, value in before.items())
                        or not self._window_current_locked(window_id)):
                    raise TaskStoreError("owner_window_scope_changed")
                for goal_id in goal_ids:
                    if after[goal_id].status != "RUNNING" or not self.list_goal_tasks(goal_id):
                        raise TaskStoreError("owner_window_goal_binding_missing")
                    if not self._owner_window_receipt_locked(window_id, goal_id):
                        raise TaskStoreError("owner_window_receipt_missing")
                self._conn.commit()
            except BaseException as exc:
                self._conn.rollback()
                if isinstance(exc, TaskStoreError) or not isinstance(exc, Exception):
                    raise
                raise TaskStoreError("continuous_admission_failed") from exc
        return self.get_window(window_id)

    def activate_window(self, payload: Mapping[str, Any], *, confirmation: str,
                        _host_sql_admit: Callable[[str], None] | None = None,
                        _host_preserve_claim_windows: bool = False,
                        _host_expected_goal_id: str | None = None,
                        _host_expected_goal_ids: tuple[str, ...] | None = None,
                        _host_recovery_identity: str = "",
                        _standing_renewal: bool = False) -> AutonomousWindowRecord:
        """Create the window and optional trusted-host SQL admission in one commit.

        `_host_sql_admit` is INTERNAL and never accepted from HTTP. The callback
        may update SQLite state on this connection and perform bounded read-only
        local scope validation; no commits, external effects, Task execution or
        nondurable side effects are permitted. This
        hook itself is NOT an Owner consent or production authorization issuer.
        """
        reject_sensitive_keys(payload)
        if _host_preserve_claim_windows and _host_sql_admit is None:
            raise TaskStoreError("host_atomic_admission_required")
        owner_window = _host_expected_goal_ids is not None
        if _host_recovery_identity and not owner_window:
            raise TaskStoreError("host_atomic_admission_invalid")
        continuous = payload.get("continuous", False)
        if type(continuous) is not bool or (continuous and not owner_window):
            raise TaskStoreError("continuous_run_requires_owner_admission")
        # Only an explicit choice opens a run beside other continuous runs (#1552).
        separate_run = payload.get("separate_run", False)
        if type(separate_run) is not bool or (separate_run and not continuous):
            raise TaskStoreError("separate_run_requires_continuous_admission")
        if owner_window:
            # Owner-confirmed multi-Goal window (owner_window.OwnerWindowAdmission).
            # Same transaction discipline as the single-Task path; wider, still
            # hard-bounded envelope. The single-Task path below is unchanged.
            if (_host_sql_admit is None or _host_expected_goal_id is not None
                    or _host_preserve_claim_windows or not callable(_host_sql_admit)
                    or not isinstance(_host_expected_goal_ids, tuple)
                    or not 1 <= len(_host_expected_goal_ids) <= OWNER_WINDOW_MAX_GOALS
                    or len(set(_host_expected_goal_ids)) != len(_host_expected_goal_ids)
                    or any(type(g) is not str or not g.strip() for g in _host_expected_goal_ids)):
                raise TaskStoreError("host_atomic_admission_invalid")
            capabilities_requested = payload.get("capabilities", ())
            allowed_capabilities = OWNER_WINDOW_CAPABILITIES | {OWNER_LANDING_CAPABILITY}
            if (type(payload.get("max_tasks")) is not int
                    or not (payload["max_tasks"] == 0 if continuous else 1 <= payload["max_tasks"] <= 100)
                    or (continuous and payload.get("max_token_units", 0) != 0)
                    or type(payload.get("max_concurrent_tasks")) is not int
                    or not 1 <= payload["max_concurrent_tasks"] <= 8
                    or type(payload.get("max_retries")) is not int or not 0 <= payload["max_retries"] <= 5
                    or not isinstance(capabilities_requested, (list, tuple))
                    or not set(capabilities_requested) <= allowed_capabilities
                    or len(set(capabilities_requested)) != len(capabilities_requested)
                    or len(payload.get("repositories", ())) != 1
                    or payload.get("standing_renewal") is not None
                    or payload.get("adopt_unfinished_goals")):
                raise TaskStoreError("host_atomic_window_scope_invalid")
            requested = set(capabilities_requested)
            if _host_recovery_identity:
                if (requested != {OWNER_LANDING_CAPABILITY} or continuous or len(_host_expected_goal_ids) != 1
                        or payload["max_tasks"] != 1 or payload["max_concurrent_tasks"] != 1
                        or payload["max_retries"] != 0):
                    raise TaskStoreError("host_atomic_window_scope_invalid")
            elif ("execute_task" not in requested or (OWNER_LANDING_CAPABILITY in requested
                    and ((not continuous and len(_host_expected_goal_ids) != 1)
                         or not {"open_draft_pr", "validate_task"} <= requested))):
                raise TaskStoreError("host_atomic_window_scope_invalid")
        if _host_sql_admit is not None:
            if not owner_window and (
                    not callable(_host_sql_admit)
                    or type(_host_expected_goal_id) is not str or not _host_expected_goal_id.strip()):
                raise TaskStoreError("host_atomic_admission_invalid")
            if not owner_window and (
                    type(payload.get("max_tasks")) is not int or payload["max_tasks"] != 1
                    or type(payload.get("max_concurrent_tasks")) is not int or payload["max_concurrent_tasks"] != 1
                    or type(payload.get("max_retries")) is not int or payload["max_retries"] != 0
                    or list(payload.get("capabilities", ())) != ["execute_task"]
                    or len(payload.get("repositories", ())) != 1):
                raise TaskStoreError("host_atomic_window_scope_invalid")
            longest = timedelta(minutes=OWNER_WINDOW_MAX_MINUTES if owner_window else 30)
            try:
                # SQLite julianday must parse the exact same RFC3339 values;
                # Python also accepts week dates that SQLite treats as NULL.
                canonical_time = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)"
                if not (re.fullmatch(canonical_time, str(payload["starts_at"]))
                        and (payload["expires_at"] == "" if continuous
                             else re.fullmatch(canonical_time, str(payload["expires_at"])))):
                    raise ValueError
                starts = datetime.fromisoformat(str(payload["starts_at"]).replace("Z", "+00:00"))
                expires = (datetime.max.replace(tzinfo=timezone.utc) if continuous else
                           datetime.fromisoformat(str(payload["expires_at"]).replace("Z", "+00:00")))
                clock = datetime.now(timezone.utc)
                if (starts.tzinfo is None or expires.tzinfo is None
                        or not starts <= clock + timedelta(seconds=5)
                        or (not continuous and not clock < expires <= clock + longest)
                        or not starts < expires):
                    raise ValueError
            except (KeyError, ValueError, TypeError) as exc:
                raise TaskStoreError("host_atomic_window_time_invalid") from exc
        elif _host_expected_goal_id is not None:
            raise TaskStoreError("host_atomic_admission_invalid")
        standing = payload.get("standing_renewal")
        if standing is not None and _host_sql_admit is not None:
            raise TaskStoreError("standing_window_requires_owner_activation")
        if _standing_renewal and (standing is None or _host_sql_admit is not None):
            raise TaskStoreError("standing_renewal_invalid")
        expected = "STANDING_RENEWAL" if _standing_renewal else "ACTIVATE"
        if confirmation.strip() != expected:
            raise TaskStoreError("owner_activation_confirmation_required")
        digest = sha256_json(payload)
        window_id = str(payload.get("window_id") or _id("window"))
        now = _utc_now()
        repositories = tuple(str(v) for v in payload.get("repositories", ()))
        capabilities = tuple(str(v) for v in payload.get("capabilities", ()))
        adopted = payload.get("adopt_unfinished_goals") or ()
        if adopted:
            # Explicit Owner listing only; host-native windows never adopt.
            if (_host_sql_admit is not None
                    or not isinstance(adopted, (list, tuple)) or len(adopted) > 100
                    or any(type(goal_id) is not str or not goal_id.strip() for goal_id in adopted)
                    or len(set(adopted)) != len(adopted)):
                raise TaskStoreError("window_adoption_invalid")
        with self._lock:
            cur = self._conn.cursor()
            try:
                # The service's earlier observation is not an activation lock.
                # BEGIN IMMEDIATE also serializes independent TaskStore hosts.
                cur.execute("BEGIN IMMEDIATE")
                if _host_sql_admit is not None:
                    # Preflight before acquiring the DB lock is not authority.
                    if not starts <= datetime.now(timezone.utc) < expires:
                        raise TaskStoreError("host_atomic_window_expired")
                    sql_dates = cur.execute("SELECT julianday(?), julianday(?)",
                                            (str(payload["starts_at"]), str(payload["expires_at"]))).fetchone()
                    if sql_dates is None or sql_dates[0] is None or (not continuous and sql_dates[1] is None):
                        raise TaskStoreError("host_atomic_window_time_invalid")
                self._expire_windows(_utc_now_precise(), preserve_claims=_host_preserve_claim_windows)
                existing = cur.execute(
                    "SELECT * FROM platform_autonomous_windows WHERE policy_id = ? AND policy_revision = ?",
                    (str(payload["policy_id"]), int(payload["policy_revision"])),
                ).fetchone()
                if existing is not None:
                    if existing["policy_digest"] != digest:
                        raise TaskStoreError("policy_revision_conflict")
                    # A host admission must never silently re-use a previous
                    # window without executing its Goal transaction.
                    if _host_sql_admit is not None:
                        raise TaskStoreError("host_atomic_admission_replay")
                    # Replaying a terminal revision returns history, never a
                    # fresh ACTIVE window or a fresh set of budget counters.
                    record = self._row_to_window(existing)
                    self._conn.commit()
                    return record
                active = cur.execute(
                    "SELECT id FROM platform_autonomous_windows WHERE status = 'ACTIVE' "
                    "AND (? = 0 OR ((confirmation_mode='OWNER_WINDOW' AND expires_at='') OR julianday(expires_at)>julianday('now'))) "
                    "AND NOT (? = 1 AND confirmation_mode='OWNER_WINDOW' AND expires_at='') LIMIT 1",
                    (int(_host_preserve_claim_windows), int(separate_run))
                ).fetchone()
                if active is not None:
                    # A scheduled window also reserves activation, although
                    # active_window() cannot dispatch it before starts_at.
                    raise TaskStoreError(f"active_window_already_exists:{active['id']}")
                if separate_run and cur.execute(
                        "SELECT 1 FROM platform_autonomous_windows WHERE status = 'ACTIVE' "
                        "AND max_cost_micro_units <> ? LIMIT 1",
                        (int(payload.get("max_cost_micro_units", 0)),)).fetchone() is not None:
                    # Concurrent runs spend against one cost cap; a run with another cap would widen it.
                    raise TaskStoreError("separate_run_cost_cap_mismatch")
                cohort_id = ""
                if continuous:
                    existing_cohort = cur.execute(
                        "SELECT COALESCE(NULLIF(cost_cohort_id, ''), id) AS cohort_id "
                        "FROM platform_autonomous_windows WHERE status = 'ACTIVE' "
                        "AND confirmation_mode = ? AND expires_at = '' "
                        "ORDER BY created_at ASC LIMIT 1",
                        (OWNER_WINDOW_MODE,),
                    ).fetchone()
                    cohort_id = str(existing_cohort["cohort_id"]) if (separate_run and existing_cohort is not None) else window_id
                cur.execute(
                    "INSERT INTO platform_autonomous_windows "
                    "(id, policy_id, policy_revision, policy_digest, owner_identity, confirmation, "
                    "starts_at, expires_at, status, repositories_json, capabilities_json, "
                    "max_concurrent_tasks, max_tasks, max_retries, tasks_started, tasks_completed, "
                    "retries_used, max_token_units, max_cost_micro_units, "
                    "per_task_token_reservation, per_task_cost_reservation, provider_quota_state, "
                    "enforcement_class, observed_token_units, observed_cost_micro_units, "
                    "unknown_observation_count, stop_reason, cost_cohort_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, 0, 0, 0, ?, ?, ?, ?, ?, ?, 0, 0, 0, '', ?, ?, ?)",
                    (
                        window_id,
                        str(payload["policy_id"]),
                        int(payload["policy_revision"]),
                        digest,
                        str(payload["owner_identity"]),
                        confirmation.strip(),
                        str(payload["starts_at"]),
                        str(payload["expires_at"]),
                        canonical_json(list(repositories)),
                        canonical_json(list(capabilities)),
                        int(payload["max_concurrent_tasks"]),
                        int(payload["max_tasks"]),
                        int(payload.get("max_retries", 0)),
                        int(payload.get("max_token_units", 0)),
                        int(payload.get("max_cost_micro_units", 0)),
                        int(payload.get("per_task_token_reservation", 0)),
                        int(payload.get("per_task_cost_reservation", 0)),
                        str(payload.get("provider_quota_state", "NOT_CONFIGURED")),
                        str(payload.get("enforcement_class", "POST_RUN_OBSERVED")),
                        cohort_id,
                        now,
                        now,
                    ),
                )
                if standing is not None and not _standing_renewal:
                    # The Owner's activation approves the standing policy once.
                    cur.execute(
                        "INSERT INTO platform_standing_windows (policy_id, window_hours, renew_until, status, created_at, updated_at) "
                        "VALUES (?, ?, ?, 'ACTIVE', ?, ?) ON CONFLICT(policy_id) DO UPDATE SET window_hours=excluded.window_hours, "
                        "renew_until=excluded.renew_until, status='ACTIVE', stop_reason='', updated_at=excluded.updated_at",
                        (str(payload["policy_id"]), int(standing["window_hours"]), str(standing["renew_until"]), now, now))
                for goal_id in adopted:
                    self._rebind_goal_locked(goal_id, window_id=window_id, reason="adopted_on_activation")
                if _host_sql_admit is not None:
                    # A trusted callback still must not COMMIT, ROLLBACK or run
                    # executescript (which implicitly COMMITs). Enforce this
                    # at SQLite's transaction authorizer, not after-the-fact.
                    self._run_host_sql_admission(_host_sql_admit, window_id)
                    if not starts <= datetime.now(timezone.utc) < expires:
                        raise TaskStoreError("host_atomic_window_expired")
                    if _host_recovery_identity:
                        window = self.get_window(window_id)
                        state = self.get_landing(_host_recovery_identity)
                        if (state["goal_id"] not in _host_expected_goal_ids or state["phase"] != "WAITING"
                                or self.list_window_goals(window_id)
                                or self.landing_recovery_identity(window) != state["identity"]):
                            raise TaskStoreError("landing_recovery_scope_changed")
                        self.check_owner_landing_scope(window, state["goal_id"], identity=state["identity"])
                    elif owner_window:
                        # Exactly the confirmed Goals, all launched here, each
                        # with its receipt; nothing else may be bound.
                        bound = self.list_window_goals(window_id)
                        window = self.get_window(window_id)
                        if (sorted(goal.id for goal in bound) != sorted(_host_expected_goal_ids)
                                or any(goal.status != "RUNNING" for goal in bound)
                                or window.confirmation_mode != OWNER_WINDOW_MODE
                                or self.is_strict_owner_window(window)):
                            raise TaskStoreError("owner_window_goal_binding_missing")
                        for goal in bound:
                            if not self.list_goal_tasks(goal.id):
                                raise TaskStoreError("owner_window_task_binding_missing")
                            if not self._owner_window_receipt_locked(window_id, goal.id):
                                raise TaskStoreError("owner_window_receipt_missing")
                            if OWNER_LANDING_CAPABILITY in window.capabilities:
                                self.check_owner_landing_scope(window, goal.id)
                    else:
                        # The trusted callback must leave exactly one approved
                        # Goal and one queued task, not a window with no work.
                        bound = self.list_window_goals(window_id)
                        if (len(bound) != 1 or bound[0].id != _host_expected_goal_id
                                or bound[0].status != "RUNNING" or bound[0].executor_kind != "codex"):
                            raise TaskStoreError("host_atomic_goal_binding_missing")
                        window = self.get_window(window_id)
                        if not self.is_strict_owner_window(window):
                            raise TaskStoreError("host_atomic_window_scope_invalid")
                        links = self.list_goal_tasks(bound[0].id)
                        if len(links) != 1 or links[0]["status"] != "QUEUED":
                            raise TaskStoreError("host_atomic_task_binding_missing")
                        self.check_strict_task_admission(window_id, links[0]["task_id"])
                    # A slow final binding check cannot extend the Owner window.
                    if not starts <= datetime.now(timezone.utc) < expires:
                        raise TaskStoreError("host_atomic_window_expired")
                    # This is the final authoritative PRE-COMMIT admission point:
                    # SQLite tests its current clock on the same write connection,
                    # immediately before COMMIT. Wall-clock expiry during a delayed
                    # COMMIT cannot grant later dispatch: claim_task() independently
                    # rechecks expiry inside its own BEGIN IMMEDIATE transaction.
                    updated = cur.execute(
                        "UPDATE platform_autonomous_windows SET updated_at = updated_at "
                        "WHERE id = ? AND status = 'ACTIVE' "
                        "AND julianday(starts_at) <= julianday('now') "
                        "AND ((confirmation_mode='OWNER_WINDOW' AND expires_at='') OR julianday(expires_at)>julianday('now'))",
                        (window_id,),
                    )
                    if updated.rowcount != 1:
                        raise TaskStoreError("host_atomic_window_expired")
                self._conn.commit()
            except BaseException as exc:
                # Even KeyboardInterrupt/SystemExit from a host callback must
                # release the write transaction before the host can recover.
                self._conn.rollback()
                if not isinstance(exc, Exception) or isinstance(exc, TaskStoreError):
                    raise
                raise TaskStoreError(f"window_activation_failed:{exc}") from exc
        return self.get_window(window_id)

    def get_window(self, window_id: str) -> AutonomousWindowRecord:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM platform_autonomous_windows WHERE id = ?", (window_id,)
            ).fetchone()
            if row is None:
                raise TaskStoreError(f"window_not_found:{window_id}")
            return self._row_to_window(row)

    def list_windows(self, *, limit: int = 100) -> tuple[AutonomousWindowRecord, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM platform_autonomous_windows ORDER BY created_at DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
            return tuple(self._row_to_window(row) for row in rows)

    def window_last_progress_at(self, window_id: str) -> str | None:
        """Read the newest task event in this window without loading task records.

        A claim rebound from an earlier window keeps its original created_at, so
        the window's own budget reservation for the task marks when it entered
        this window; events before that belong to the earlier window.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT e.timestamp FROM platform_coordinator_claims c "
                "JOIN task_events e ON e.task_id = c.task_id "
                "WHERE c.window_id = ? AND julianday(e.timestamp) >= julianday(COALESCE(("
                "SELECT MIN(r.created_at) FROM platform_budget_reservations r "
                "WHERE r.task_id = c.task_id AND r.window_id = c.window_id), c.created_at)) "
                "ORDER BY julianday(e.timestamp) DESC LIMIT 1", (window_id,),
            ).fetchone()
            return row["timestamp"] if row else None

    def window_unfinished_task_count(self, window_id: str) -> int:
        """Non-terminal tasks of this window's RUNNING goals; one aggregate query."""
        terminal = sorted(TERMINAL_STATUSES)
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM platform_goals g "
                "JOIN platform_goal_task_links l ON l.goal_id = g.id AND l.goal_revision = g.revision "
                "JOIN tasks t ON t.id = l.task_id "
                "WHERE g.window_id = ? AND g.status = 'RUNNING' "
                f"AND t.status NOT IN ({', '.join('?' for _ in terminal)})", (window_id, *terminal),
            ).fetchone()
            return int(row["n"]) if row else 0

    def active_window(self, *, now: str | None = None) -> AutonomousWindowRecord | None:
        """The newest active window. It is never authorization for another window's task."""
        return next(iter(reversed(self.active_windows(now=now))), None)

    def block_unstarted_single_run(self, task, reason: str) -> bool:
        """Finish an unusable desktop selection only while it is still safe to cancel."""
        with self._lock:
            if self._conn.in_transaction or not self.single_run_for_task(task.id):
                return False
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                current = self.task_store.get_task(task.id)
                if (current.binding_ref != task.binding_ref or not self.single_run_for_task(task.id)
                        or self.task_store._queue_cancel_reason_locked(task.id, current.status) != "QUEUED_UNCLAIMED"):
                    return False
                self.task_store.block_model_selection(task.id, decision={"reason": reason})
                self._close_single_runs(_utc_now())
                self._conn.execute("COMMIT")
                return True
            finally:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")

    def single_run_for_task(self, task_id: str, *, settled: bool = False) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM platform_goal_task_links l JOIN platform_goals g "
                "ON g.id=l.goal_id AND g.revision=l.goal_revision "
                "JOIN platform_operation_receipts r ON r.window_id=g.window_id AND r.subject_id=g.id "
                "WHERE l.task_id=? AND (g.status='RUNNING' OR (? AND g.status='BLOCKED')) "
                "AND r.operation_type=? AND r.confirmation_mode=? "
                "AND r.decision='allowed' AND json_extract(r.evidence_json,'$.envelope.once')=1 LIMIT 1",
                (task_id, int(settled), OWNER_WINDOW_RECEIPT, OWNER_WINDOW_MODE)).fetchone() is not None

    def _expire_windows(self, current: str, *, preserve_claims: bool = False, check_budget: bool = False) -> None:
        # Both activation and the regular coordinator poll may run first after sleep.
        # Use one clock reading for both updates, inside the caller's lock/transaction.
        self._close_single_runs(current, preserve_claims=preserve_claims)
        if check_budget:
            # Old bounded Owner runs must state why they cannot admit the next task.
            # Keep an in-flight or uncertain claim on its window until reconciled.
            self._conn.execute(
                "UPDATE platform_autonomous_windows SET status='BLOCKED', "
                "stop_reason=CASE WHEN max_tasks>0 AND tasks_started>=max_tasks "
                "THEN 'window_task_budget_exhausted' ELSE 'window_token_budget_exhausted' END, updated_at=? "
                "WHERE status='ACTIVE' AND confirmation_mode=? AND expires_at<>'' "
                "AND ((max_tasks>0 AND tasks_started>=max_tasks) OR "
                "(max_token_units>0 AND observed_token_units>=max_token_units)) AND NOT EXISTS "
                "(SELECT 1 FROM platform_coordinator_claims c WHERE c.window_id=platform_autonomous_windows.id "
                "AND c.status='ACTIVE')", (_utc_now(), OWNER_WINDOW_MODE))
        self._conn.execute(
            "UPDATE platform_autonomous_windows SET status='EXPIRED', stop_reason='window_expired', updated_at=? "
            "WHERE status='ACTIVE' AND julianday(expires_at)<=julianday(?) "
            "AND (? = 0 OR id NOT IN (SELECT window_id FROM platform_coordinator_claims WHERE status='ACTIVE')) "
            "AND id NOT IN (SELECT json_extract(item.value, '$.claim.window_id') "
            "FROM platform_operation_receipts r, "
            "json_each(r.evidence_json, '$.unknown_claim_isolation.snapshot.claims') item "
            "WHERE r.operation_type='native_goal_admission' AND r.confirmation_mode='NATIVE_OWNER')",
            (_utc_now(), current, int(preserve_claims)),
        )

    def _close_single_runs(self, current: str, *, preserve_claims: bool = False) -> None:
        # The signed-off admission receipt, not a guessed task limit, distinguishes
        # the desktop shortcut. Never adopt these goals into a later continuous run.
        self._conn.execute(
            "UPDATE platform_autonomous_windows AS w SET status='STOPPED', updated_at=?, "
            "stop_reason=CASE WHEN julianday(w.expires_at)<=julianday(?) THEN 'once_expired' ELSE 'once_ended' END "
            "WHERE w.status='ACTIVE' AND w.confirmation_mode=? AND w.max_tasks=1 AND w.expires_at<>'' "
            "AND (? = 0 OR w.id NOT IN (SELECT window_id FROM platform_coordinator_claims WHERE status='ACTIVE')) "
            "AND (julianday(w.expires_at)<=julianday(?) OR ("
            "NOT EXISTS (SELECT 1 FROM platform_coordinator_claims c WHERE c.window_id=w.id AND c.status='ACTIVE') "
            "AND (w.tasks_started>=1 OR EXISTS (SELECT 1 FROM platform_goals g "
            "JOIN platform_goal_task_links l ON l.goal_id=g.id AND l.goal_revision=g.revision "
            "JOIN tasks t ON t.id=l.task_id WHERE g.window_id=w.id AND t.status IN ('CANCELLED','BLOCKED','FAILED'))))) "
            "AND EXISTS (SELECT 1 FROM platform_operation_receipts r WHERE r.window_id=w.id "
            "AND r.operation_type=? AND r.confirmation_mode=? AND r.decision='allowed' "
            "AND json_extract(r.evidence_json,'$.envelope.once')=1)",
            (_utc_now(), current, OWNER_WINDOW_MODE, int(preserve_claims), current, OWNER_WINDOW_RECEIPT, OWNER_WINDOW_MODE),
        )

    def active_windows(self, *, now: str | None = None) -> tuple[AutonomousWindowRecord, ...]:
        """Every window that may dispatch now, oldest first (#1552)."""
        current = now or _utc_now_precise()
        with self._lock:
            self._expire_windows(current, check_budget=True)
            rows = self._conn.execute(
                "SELECT * FROM platform_autonomous_windows WHERE status = 'ACTIVE' "
                "AND julianday(starts_at) <= julianday(?) AND ((confirmation_mode='OWNER_WINDOW' AND expires_at='') OR julianday(expires_at)>julianday(?)) ORDER BY created_at, rowid",
                (current, current),
            ).fetchall()
            active = []
            for row in rows:
                if (row["confirmation_mode"] == OWNER_WINDOW_MODE and row["expires_at"]
                        and self._new_reservation_denial(row) == "window_token_budget_exhausted"
                        and self._conn.execute("SELECT 1 FROM platform_coordinator_claims WHERE window_id=? "
                            "AND status='ACTIVE' LIMIT 1", (row["id"],)).fetchone() is None):
                    self._conn.execute("UPDATE platform_autonomous_windows SET status='BLOCKED', "
                        "stop_reason='window_token_budget_exhausted', updated_at=? WHERE id=? AND status='ACTIVE'",
                        (_utc_now(), row["id"]))
                    continue
                active.append(self._row_to_window(row))
            return tuple(active)

    def stop_window(self, window_id: str, *, reason: str = "owner_stopped") -> AutonomousWindowRecord:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE platform_autonomous_windows SET status = 'STOPPED', stop_reason = ?, updated_at = ? "
                "WHERE id = ? AND status = 'ACTIVE'",
                (reason[:200], _utc_now(), window_id),
            )
            if cur.rowcount != 1:
                raise TaskStoreError("window_not_active")
            # Stopping a window always revokes its standing renewal immediately.
            self._conn.execute(
                "UPDATE platform_standing_windows SET status='REVOKED', stop_reason=?, updated_at=? "
                "WHERE policy_id=(SELECT policy_id FROM platform_autonomous_windows WHERE id=?) AND status='ACTIVE'",
                (reason[:200], _utc_now(), window_id))
            self._conn.commit()
        return self.get_window(window_id)

    def revoke_standing_window(self, policy_id: str, *, reason: str = "owner_revoked") -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE platform_standing_windows SET status='REVOKED', stop_reason=?, updated_at=? "
                "WHERE policy_id=? AND status='ACTIVE'", (reason[:200], _utc_now(), policy_id))
            self._conn.commit()
            return cur.rowcount == 1

    def standing_window(self, policy_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM platform_standing_windows WHERE policy_id=?", (policy_id,)).fetchone()
            return dict(row) if row is not None else None

    def renew_standing_window(self, *, now: datetime | None = None) -> AutonomousWindowRecord | None:
        """Activate the successor of a time-expired standing window (Governance v2.1 D).

        Only a window that expired by time renews; a STOPPED/BLOCKED window or a
        revoked policy never does. The successor copies the Owner-approved bounds
        exactly; only revision and times change, capped by ``renew_until``.
        """
        clock = now or datetime.now(timezone.utc)
        if self.active_window() is not None:
            return None
        with self._lock:
            policies = self._conn.execute("SELECT * FROM platform_standing_windows WHERE status='ACTIVE'").fetchall()
        for policy in policies:
            until = datetime.fromisoformat(policy["renew_until"].replace("Z", "+00:00"))
            if clock >= until - timedelta(minutes=1):
                with self._lock:
                    self._conn.execute("UPDATE platform_standing_windows SET status='EXPIRED', stop_reason='renew_until_reached', "
                                       "updated_at=? WHERE policy_id=? AND status='ACTIVE'", (_utc_now(), policy["policy_id"]))
                    self._conn.commit()
                continue
            with self._lock:
                latest = self._conn.execute(
                    "SELECT * FROM platform_autonomous_windows WHERE policy_id=? ORDER BY policy_revision DESC LIMIT 1",
                    (policy["policy_id"],)).fetchone()
            if latest is None or latest["status"] != "EXPIRED" or latest["stop_reason"] != "window_expired":
                continue
            if latest["confirmation"] not in {"ACTIVATE", "STANDING_RENEWAL"}:
                continue
            expires = min(clock + timedelta(hours=int(policy["window_hours"])), until)
            payload = {
                "policy_id": latest["policy_id"], "policy_revision": int(latest["policy_revision"]) + 1,
                "owner_identity": latest["owner_identity"],
                "starts_at": clock.isoformat().replace("+00:00", "Z"),
                "expires_at": expires.isoformat().replace("+00:00", "Z"),
                "repositories": json.loads(latest["repositories_json"]),
                "capabilities": json.loads(latest["capabilities_json"]),
                "max_concurrent_tasks": int(latest["max_concurrent_tasks"]), "max_tasks": int(latest["max_tasks"]),
                "max_retries": int(latest["max_retries"]), "max_token_units": int(latest["max_token_units"]),
                "max_cost_micro_units": int(latest["max_cost_micro_units"]),
                "per_task_token_reservation": int(latest["per_task_token_reservation"]),
                "per_task_cost_reservation": int(latest["per_task_cost_reservation"]),
                "provider_quota_state": latest["provider_quota_state"],
                "enforcement_class": latest["enforcement_class"],
                "standing_renewal": {"window_hours": int(policy["window_hours"]), "renew_until": policy["renew_until"]},
            }
            window = self.activate_window(payload, confirmation="STANDING_RENEWAL", _standing_renewal=True)
            self.append_receipt(
                window_id=window.id, operation_type="standing_window_renewal", capability="not_applicable",
                repository=",".join(window.repositories), subject_id=window.policy_id, decision="allowed",
                reason="owner_standing_policy",
                input_payload={"from_window_id": latest["id"], "to_window_id": window.id,
                               "policy_revision": window.policy_revision, "renew_until": policy["renew_until"]},
                result=f"renewed:{window.id}")
            return window
        return None

    def adopt_standing_goals(self, window_id: str) -> tuple[dict[str, Any], ...]:
        """Move RUNNING goals stranded on earlier windows of the same standing policy."""
        window = self.get_window(window_id)
        policy = self.standing_window(window.policy_id)
        if not window.continuous and (policy is None or policy["status"] != "ACTIVE"):
            return ()
        with self._lock:
            if window.continuous:
                rows = self._conn.execute(
                    "SELECT g.id FROM platform_goals g JOIN platform_autonomous_windows w ON w.id=g.window_id "
                    "WHERE g.status='RUNNING' AND w.id<>? AND w.confirmation_mode=? "
                    "AND w.status IN ('EXPIRED','BLOCKED','STOPPED') "
                    "AND w.stop_reason IN ('window_expired','window_task_budget_exhausted','window_token_budget_exhausted') "
                    "ORDER BY g.created_at", (window.id, OWNER_WINDOW_MODE)).fetchall()
            else:
                rows = self._conn.execute(
                "SELECT g.id FROM platform_goals g JOIN platform_autonomous_windows w ON w.id = g.window_id "
                "WHERE g.status='RUNNING' AND w.policy_id=? AND w.id<>? AND w.status='EXPIRED' "
                "AND w.stop_reason='window_expired' ORDER BY g.created_at", (window.policy_id, window.id)).fetchall()
        outcomes = []
        for row in rows:
            try:
                outcomes.append(self.rebind_goal_to_window(row["id"], window_id=window.id,
                                                           reason="continuous_run_adoption" if window.continuous else "standing_window_adoption"))
            except TaskStoreError as exc:
                # In-flight or held work is retried on a later tick, never forced.
                outcomes.append({"goal_id": row["id"], "status": "DEFERRED", "reason": str(exc)})
        return tuple(outcomes)

    def denied_step_binding(self, task_id: str, binding_ref: str) -> bool:
        """An automatic replacement must not reuse a denial since the last explicit retry."""
        from .goal_service import OWNER_RETRY_REASON
        from .model_availability import assistant_access_issue

        with self._lock:
            history = self._conn.execute(
                "SELECT e.reason, t.failure_classification, t.failure_detail FROM platform_goal_task_links l "
                "JOIN platform_task_escalations e ON e.goal_id=l.goal_id AND e.goal_revision=l.goal_revision "
                "AND e.plan_task_id=l.plan_task_id JOIN tasks t ON t.id=e.from_task_id "
                "WHERE l.task_id=? AND (e.reason=? OR t.binding_ref=?) ORDER BY e.step DESC",
                (task_id, OWNER_RETRY_REASON, binding_ref))
            for row in history:
                if row["reason"] == OWNER_RETRY_REASON:
                    break
                if assistant_access_issue(row["failure_classification"], row["failure_detail"]):
                    return True
        return False

    def reroute_held_task(self, task_id: str, *, expected_binding: str, binding_ref: str,
                          executor_kind: str, branch: str, selection: Mapping[str, Any],
                          require_hold: bool = True) -> bool:
        """Move a never-started QUEUED task to another binding (#1313 D).

        By default only a quota-held task moves. ``require_hold=False`` is for a
        review whose selected model has since become one of its authors.
        Compare-and-set on status and binding; the stale admission input is dropped so
        the next claim prepares quota evidence for the new binding.
        """
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            started = self._conn.execute(
                "SELECT 1 FROM platform_coordinator_claims WHERE task_id=? UNION ALL "
                "SELECT 1 FROM durable_runs WHERE task_id=? LIMIT 1", (task_id, task_id)).fetchone()
            if (started is not None or (require_hold and self.quota_hold(task_id) is None)
                    or self.denied_step_binding(task_id, binding_ref)):
                return False
            moved = self._conn.execute(
                "UPDATE tasks SET binding_ref=?, executor_kind=?, branch=?, updated_at=? "
                "WHERE id=? AND status='QUEUED' AND binding_ref=?",
                (binding_ref, executor_kind, branch, _utc_now(), task_id, expected_binding))
            if moved.rowcount != 1:
                return False
            self._conn.execute("DELETE FROM platform_quota_admissions WHERE task_id=?", (task_id,))
            self.__dict__.get("_dispatch_holds", {}).pop(task_id, None)
            self.task_store._append_event(task_id=task_id, event_type="MODEL_SELECTED", title="Model selected",
                description=f"{binding_ref}: {selection.get('reroute_reason') or 'quota_hold'}_reroute from {expected_binding}",
                metadata=selection)
            return True

    @property
    def quota_resets(self) -> Any:
        """Resets seen in account readings; evidence only, never capacity."""
        from .quota_resets import QuotaResets
        return QuotaResets(self._conn, self._lock)

    def quota_hold(self, task_id: str) -> dict[str, Any] | None:
        """A hold is dispatch state, not observed usage or an executor failure."""
        with self._lock:
            row = self._conn.execute(
                "SELECT binding_ref, account_ref, verdict_json FROM platform_quota_admissions WHERE task_id=?",
                (task_id,),
            ).fetchone()
            verdict = json.loads(row["verdict_json"]) if row else {}
            scoped = verdict.pop("_catalog_scoped", False)
            if (verdict.get("decision") == "quota_wait"
                    and self._quota_hold_authority(row["binding_ref"], row["account_ref"], scoped)):
                return verdict
            return self._dispatch_hold_locked(task_id)

    def _quota_hold_authority(self, binding_ref: str, account_ref: str, scoped: bool) -> bool:
        validate = self._catalog_hold_current
        return (not scoped if validate is None else validate(binding_ref, account_ref, scoped))

    def note_dispatch_hold(self, task_id: str, *, binding_ref: str, verdict: Mapping[str, Any],
                           now: float | None = None, catalog_account: str | None = None) -> None:
        """Remember a shared-pool refusal made before any claim or admission row (#1533).

        It lives in this process only: the pool refuses again on the next tick, so a
        restart loses nothing. A rate hold keeps the time it was first seen while the
        same binding keeps hitting it.
        """
        at = time.monotonic() if now is None else float(now)
        holds = self.__dict__.setdefault("_dispatch_holds", {})
        with self._lock:
            prior = holds.get(task_id)
            first = (prior["first_seen"] if prior and prior["binding_ref"] == binding_ref
                     and prior["verdict"].get("reason") == verdict.get("reason") else at)
            holds[task_id] = {"binding_ref": binding_ref, "verdict": dict(verdict), "first_seen": first, "seen": at,
                              "catalog_account": catalog_account}
            if len(holds) > DISPATCH_HOLD_LIMIT:
                del holds[next(iter(holds))]

    def _dispatch_hold_locked(self, task_id: str, now: float | None = None) -> dict[str, Any] | None:
        hold = self.__dict__.get("_dispatch_holds", {}).get(task_id)
        if hold is None:
            return None
        at = time.monotonic() if now is None else float(now)
        row = self._conn.execute("SELECT binding_ref FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None or row["binding_ref"] != hold["binding_ref"] or at - hold["seen"] > DISPATCH_HOLD_TTL_SECONDS:
            return None  # moved, or the pool stopped refusing it
        if (hold["catalog_account"] is not None
                and not self._quota_hold_authority(hold["binding_ref"], hold["catalog_account"], True)):
            return None
        held_for = at - hold["first_seen"]
        if hold["verdict"].get("reason") in {"pool_rpm_limit", "pool_tpm_limit"} and held_for < POOL_RATE_WINDOW_SECONDS:
            return None  # a rate hold shorter than its own window says nothing about the pool's capacity
        return dict(hold["verdict"], held_seconds=round(held_for, 1))

    def quota_reservations(self, account_ref: str = "", *, exclude_active_for: str = "") -> list[dict[str, Any]]:
        """Account reservations used by both quota placement and the claim transaction."""
        with self._lock:
            rows = [dict(row) for row in self._conn.execute(
                "SELECT * FROM platform_budget_reservations WHERE "
                + ("account_ref=?" if account_ref else "account_ref<>?")
                + " AND NOT (task_id=? AND state='ACTIVE')", (account_ref, exclude_active_for))]
        for row in rows:
            row["quota_windows"] = json.loads(row["quota_windows_json"])
            fact = json.loads(row["settlement_json"])
            row["actual_windows"] = fact.get("actual_windows", {})
            row["actual_observations"] = fact.get("actual_observations", [])
        return rows

    def prepare_quota_admission(self, *, task_id: str, binding_ref: str,
                                account_ref: str, evidence: Mapping[str, Any],
                                need: Mapping[str, Any], small_task: bool = False,
                                safety_buffer: float = 10, refresh=None, resume_route=None) -> None:
        """Refresh outside SQL locks, then persist an account-bound admission input.

        The transaction rechecks freshness; this preparation grants no claim.
        """
        selected, need = self._normalize_quota_admission(
            account_ref, evidence, need, small_task, safety_buffer, refresh)
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._write_quota_admission(task_id=task_id, binding_ref=binding_ref, account_ref=account_ref,
                                        selected=selected, need=need, small_task=small_task,
                                        safety_buffer=safety_buffer, resume_route=resume_route)

    @staticmethod
    def _normalize_quota_admission(account_ref, evidence, need, small_task, safety_buffer, refresh=None):
        from . import quota_reservation
        if not small_task:
            # Small-task eligibility is judged on the real estimate, never a capped one.
            need = quota_reservation.cap_need_to_window(need, safety_buffer)
        selected = quota_reservation.observation(account_ref, [evidence], refresh=refresh,
                                                 small_task=small_task)
        quota_reservation.admission(selected, need, buffer=safety_buffer, small_task=small_task)
        return selected, need

    def _write_quota_admission(self, *, task_id, binding_ref, account_ref, selected, need,
                               small_task=False, safety_buffer=10, resume_route=None):
        """Stage a prepared observation in the caller's SQL transaction."""
        from . import quota_reservation

        current = self.task_store.get_task(task_id, event_limit=0)
        expected_binding = resume_route["source_binding"] if resume_route else binding_ref
        if current.binding_ref != expected_binding:
            raise TaskStoreError("quota_reservation_identity_changed")
        active = self._conn.execute("SELECT account_ref, binding_ref FROM platform_budget_reservations WHERE task_id=? AND state='ACTIVE'", (task_id,)).fetchone()
        if active and (active["account_ref"] != account_ref or active["binding_ref"] != binding_ref):
            raise TaskStoreError("quota_reservation_identity_changed")
        resume_checkpoint = None
        if current.status == "QUOTA_WAIT":
            payload = self.task_store._verify_quota_resume(task_id)
            prior = self._conn.execute("SELECT evidence_json FROM platform_quota_admissions WHERE task_id=?", (task_id,)).fetchone()
            from ..model_access.quota_forecast import parse_time
            def observed_at(value):
                return float(value) if quota_reservation._number(value) else parse_time(value)
            old_at = observed_at(json.loads(prior[0]).get("observed_at")) if prior else None
            new_at = observed_at(selected.get("observed_at"))
            if old_at is None or new_at is None or new_at <= old_at:
                raise TaskStoreError("QUOTA_WAIT:fresh_evidence_unavailable")
            resume_checkpoint = payload["resume_state"]["checkpoint_id"]
        previous = self._conn.execute("SELECT evidence_json FROM platform_quota_observations WHERE account_ref=?", (account_ref,)).fetchone()
        if previous:
            rows = [dict(r) for r in self._conn.execute("SELECT * FROM platform_budget_reservations WHERE account_ref=?", (account_ref,))]
            for row in rows:
                row["settlement"] = json.loads(row["settlement_json"])
            rates = quota_reservation.attributable_calibration(json.loads(previous[0]), selected, rows)
            if rates:
                existing = self.quota_calibration(account_ref)
                existing.update(rates)
                self._conn.execute("INSERT OR REPLACE INTO platform_quota_calibrations VALUES (?,?,?)",
                    (account_ref, json.dumps(existing), json.dumps({"before": json.loads(previous[0]), "after": selected, "claims": rows})))
            else:
                self._delta_calibrate_locked(account_ref, selected, rows)
        self._conn.execute("INSERT INTO platform_quota_observations VALUES (?,?,?) ON CONFLICT(account_ref) DO UPDATE SET observed_at=excluded.observed_at, evidence_json=excluded.evidence_json WHERE excluded.observed_at > platform_quota_observations.observed_at OR (excluded.observed_at = platform_quota_observations.observed_at AND ?)",
                           # The same reading, now aged and padded, replaces its fresh copy for the claim check.
                           (account_ref, selected.get("observed_at") or "", json.dumps(selected),
                            selected.get("aged_admission") is True))
        self._conn.execute("INSERT OR REPLACE INTO platform_quota_admissions (task_id,binding_ref,account_ref,evidence_json,need_json,small_task,safety_buffer) VALUES (?,?,?,?,?,?,?)",
                           (task_id, binding_ref, account_ref, json.dumps(selected), json.dumps(need), int(small_task), safety_buffer))
        if resume_checkpoint:
            self._conn.execute("UPDATE platform_quota_admissions SET verdict_json=? WHERE task_id=?",
                               (json.dumps({"resume_checkpoint": resume_checkpoint, "resume_route": resume_route}), task_id))

    def _new_reservation_denial(self, window: sqlite3.Row) -> str | None:
        """Check new spend using the caller's read or claim transaction."""
        max_tokens = int(window["max_token_units"])
        max_cost = int(window["max_cost_micro_units"])
        if not (max_tokens or max_cost):
            return None
        reserved = self._conn.execute(
            "SELECT COALESCE(SUM(reserved_token_units), 0) AS token_units, "
            "COALESCE(SUM(reserved_cost_micro_units), 0) AS cost_units "
            "FROM platform_budget_reservations WHERE window_id = ? AND state = 'ACTIVE'",
            (window["id"],),
        ).fetchone()
        if max_tokens > 0 and (
            int(window["observed_token_units"]) + int(reserved["token_units"])
            + int(window["per_task_token_reservation"]) > max_tokens
        ):
            return "window_token_budget_exhausted"
        if max_cost > 0:
            observed_cost, reserved_cost = int(window["observed_cost_micro_units"]), int(reserved["cost_units"])
            if self._row_to_window(window).continuous:
                cohort_id = str(window["cost_cohort_id"] or window["id"]) if "cost_cohort_id" in window.keys() else str(window["id"])
                # Concurrent continuous runs share one cost cap across lifecycle transitions (#1552).
                observed_cost += int(self._conn.execute(
                    "SELECT COALESCE(SUM(observed_cost_micro_units), 0) FROM platform_autonomous_windows "
                    "WHERE id <> ? AND COALESCE(NULLIF(cost_cohort_id, ''), id) = ? "
                    "AND confirmation_mode = ? AND expires_at = ''",
                    (window["id"], cohort_id, OWNER_WINDOW_MODE)).fetchone()[0])
                reserved_cost += int(self._conn.execute(
                    "SELECT COALESCE(SUM(r.reserved_cost_micro_units), 0) FROM platform_budget_reservations r "
                    "JOIN platform_autonomous_windows w ON w.id = r.window_id "
                    "WHERE r.state = 'ACTIVE' AND w.id <> ? "
                    "AND COALESCE(NULLIF(w.cost_cohort_id, ''), w.id) = ? "
                    "AND w.confirmation_mode = ? AND w.expires_at = ''",
                    (window["id"], cohort_id, OWNER_WINDOW_MODE)).fetchone()[0])
            if (observed_cost + reserved_cost >= max_cost
                    or observed_cost + reserved_cost + int(window["per_task_cost_reservation"]) > max_cost):
                return "window_cost_budget_exhausted"
        return None

    def claim_task(
        self,
        *,
        window_id: str,
        task_id: str,
        owner: str,
        lease_ms: int,
        feedback_identity: Mapping[str, str] | None = None,
        expected_binding: str | None = None,
        skip_quota_admission: bool = False,
        dispatch_permit: Callable[[], bool] | None = None,
        catalog_quota: CatalogQuotaAdmission | None = None,
    ) -> tuple[int, AutonomousWindowRecord]:
        """Admit work; an optional fresh-task permit must be local and non-blocking."""
        staged_quota = None
        if catalog_quota is not None:
            if catalog_quota.task_id != task_id:
                raise TaskStoreError("quota_reservation_identity_changed")
            staged_quota = self._normalize_quota_admission(
                catalog_quota.account_ref, catalog_quota.evidence, catalog_quota.need, False, 10)
        with self._lock:
            return self._claim_task_locked(
                window_id=window_id,
                task_id=task_id,
                owner=owner,
                lease_ms=lease_ms,
                feedback_identity=feedback_identity,
                expected_binding=expected_binding,
                skip_quota_admission=skip_quota_admission,
                dispatch_permit=dispatch_permit,
                catalog_quota=catalog_quota,
                staged_quota=staged_quota,
            )

    @staticmethod
    def _commit_quota_claim(cur, catalog_quota: CatalogQuotaAdmission | None) -> None:
        if catalog_quota is None:
            cur.execute("COMMIT")
            return
        # SQLite -> profile is the standing lock order. Keep the profile
        # authority through COMMIT; no permit, probe or user callback runs here.
        from ..model_access.contracts import NATIVE_CODEX_CATALOG_BLOCKED
        with catalog_quota.authority() as current:
            if not current:
                raise TaskStoreError(NATIVE_CODEX_CATALOG_BLOCKED)
            cur.execute("COMMIT")

    @staticmethod
    def _unstarted_permit_marker(owner: str, epoch: int) -> str:
        return canonical_json({"fresh_permit_claim": {"owner": owner, "epoch": epoch}})

    @staticmethod
    def _has_prior_dispatch(cur: sqlite3.Cursor, task_id: str) -> bool:
        return cur.execute(
            "SELECT 1 FROM durable_runs WHERE task_id = ? "
            "UNION ALL SELECT 1 FROM task_usage_observations WHERE task_id = ? "
            "UNION ALL SELECT 1 FROM task_events WHERE task_id = ? "
            "AND type IN ('EXECUTOR_RUNNING', 'EXECUTOR_PROGRESS', 'EXECUTOR_COMPLETED', 'EXECUTOR_FINISHED') "
            "LIMIT 1",
            (task_id, task_id, task_id),
        ).fetchone() is not None

    def _claim_task_locked(
        self,
        *,
        window_id: str,
        task_id: str,
        owner: str,
        lease_ms: int,
        feedback_identity: Mapping[str, str] | None = None,
        expected_binding: str | None = None,
        skip_quota_admission: bool = False,
        dispatch_permit: Callable[[], bool] | None = None,
        catalog_quota: CatalogQuotaAdmission | None = None,
        staged_quota: tuple[Mapping[str, Any], Mapping[str, Any]] | None = None,
    ) -> tuple[int, AutonomousWindowRecord]:
        now_ms = _utc_now_ms()
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            if dispatch_permit is not None and dispatch_permit() is not True:
                raise TaskStoreError("dispatch_permit_denied")
            window = cur.execute(
                "SELECT * FROM platform_autonomous_windows WHERE id = ?", (window_id,)
            ).fetchone()
            if window is None or window["status"] != "ACTIVE":
                raise TaskStoreError("window_not_active")
            if cur.execute(
                "SELECT 1 FROM platform_goal_task_links l JOIN platform_goals g "
                "ON g.id = l.goal_id AND g.revision = l.goal_revision "
                "WHERE l.task_id = ? AND g.status = 'SUPERSEDED'", (task_id,),
            ).fetchone():
                raise TaskStoreError("goal_source_issue_closed")
            self.check_strict_task_admission(window_id, task_id)
            continuous = self._row_to_window(window).continuous
            if not continuous and datetime.fromisoformat(str(window["expires_at"]).replace("Z", "+00:00")) <= datetime.now(timezone.utc):
                # A rejected claim rolls back. Persist expiry in _expire_windows instead.
                raise TaskStoreError("window_expired")
            active_count = cur.execute(
                "SELECT COUNT(*) AS c FROM platform_coordinator_claims WHERE window_id = ? AND status = 'ACTIVE' AND expires_at_ms > ?",
                (window_id, now_ms),
            ).fetchone()["c"]
            if int(active_count) >= int(window["max_concurrent_tasks"]):
                raise TaskStoreError("window_wip_limit_reached")
            if continuous:
                live_runs = [self._row_to_window(row) for row in cur.execute(
                    "SELECT * FROM platform_autonomous_windows w WHERE w.confirmation_mode = ? "
                    "AND w.expires_at = '' AND (w.status = 'ACTIVE' OR EXISTS ("
                    "SELECT 1 FROM platform_coordinator_claims c WHERE c.window_id = w.id "
                    "AND c.status = 'ACTIVE' AND c.expires_at_ms > ?))",
                    (OWNER_WINDOW_MODE, now_ms)).fetchall()]
                if len(live_runs) > 1:
                    # A stopped run's live attempts still hold their slots.
                    running = cur.execute(
                        "SELECT COUNT(*) AS c FROM platform_coordinator_claims WHERE status = 'ACTIVE' "
                        "AND expires_at_ms > ?", (now_ms,)).fetchone()["c"]
                    if int(running) >= self.aggregate_concurrency(live_runs):
                        raise TaskStoreError("aggregate_wip_limit_reached")
            task = cur.execute("SELECT status, binding_ref, repository FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if task is None:
                raise TaskStoreError("task_not_claimable")
            if expected_binding is not None and task["binding_ref"] != expected_binding:
                # A quota reroute may have replaced this binding and cleared its
                # prepared input while this coordinator was about to claim it.
                raise TaskStoreError("quota_reservation_identity_changed")
            if feedback_identity is not None:
                from ..model_access.contracts import _account_ref
                try:
                    if (not isinstance(feedback_identity, Mapping)
                            or set(feedback_identity) != {"binding_ref", "account_ref"}
                            or feedback_identity["binding_ref"] != task["binding_ref"]
                            or _account_ref(feedback_identity["account_ref"]) is None):
                        raise ValueError
                except (ValueError, TypeError):
                    raise TaskStoreError("invalid_feedback_identity") from None
            if task["status"] not in {"QUEUED", "INTERRUPTED", "QUOTA_WAIT"}:
                raise TaskStoreError("task_not_claimable")
            self._require_research_worker_slot(task_id, task["repository"])
            existing = cur.execute(
                "SELECT * FROM platform_coordinator_claims WHERE task_id = ?", (task_id,)
            ).fetchone()
            free_resume = self._free_host_resume_locked(
                continuous=continuous, task_id=task_id, status=task["status"],
                claim_status=None if existing is None else existing["status"])
            if task["status"] in {"INTERRUPTED", "QUOTA_WAIT"} and not free_resume:
                if int(window["retries_used"]) >= int(window["max_retries"]):
                    raise TaskStoreError("window_retry_budget_exhausted")
            elif not continuous and task["status"] != "INTERRUPTED" and int(window["tasks_started"]) >= int(window["max_tasks"]):
                raise TaskStoreError("window_task_budget_exhausted")
            if existing is not None and existing["status"] == "ACTIVE" and int(existing["expires_at_ms"]) > now_ms:
                raise TaskStoreError("task_already_claimed")
            epoch = int(existing["epoch"]) + 1 if existing is not None else 1
            active_reservation = cur.execute(
                "SELECT * FROM platform_budget_reservations "
                "WHERE task_id = ? AND window_id = ? AND state = 'ACTIVE' "
                "ORDER BY claim_epoch DESC LIMIT 1",
                (task_id, window_id),
            ).fetchone()
            if dispatch_permit is not None and (
                task["status"] != "QUEUED" or self._has_prior_dispatch(cur, task_id)
                or cur.execute("SELECT 1 FROM platform_budget_reservations "
                               "WHERE task_id = ? AND state = 'ACTIVE'", (task_id,)).fetchone()
            ):
                raise TaskStoreError("dispatch_permit_requires_fresh_task")
            zero_dispatch_resume = (
                self._zero_dispatch_resume_locked(task_id=task_id, status=task["status"])
                or (skip_quota_admission and task["status"] == "INTERRUPTED")
            )
            if zero_dispatch_resume:
                catalog_quota = None  # proven zero dispatch needs no catalog admission
            if catalog_quota is not None:
                selected, need = staged_quota
                self._write_quota_admission(
                    task_id=task_id, binding_ref=catalog_quota.binding_ref, account_ref=catalog_quota.account_ref,
                    selected=selected, need=need, resume_route=catalog_quota.resume_route)
            quota_input = cur.execute("SELECT * FROM platform_quota_admissions WHERE task_id=?", (task_id,)).fetchone()
            quota_verdict = None
            if quota_input is not None:
                identity = cur.execute("SELECT binding_ref FROM tasks WHERE id=?", (task_id,)).fetchone()
                route = json.loads(quota_input["verdict_json"]).get("resume_route")
                if route:
                    link = cur.execute("SELECT goal_id,goal_revision FROM platform_goal_task_links WHERE task_id=?", (task_id,)).fetchone()
                    goal = self.get_goal(link["goal_id"]) if link else None
                    current = self.task_store.get_task(task_id)
                    if (task["status"] != "QUOTA_WAIT" or goal is None or goal.revision != link["goal_revision"]
                            or goal.revision != route["goal_revision"] or goal.id != route["goal_id"]
                            or goal.status != "RUNNING" or goal.window_id != window_id
                            or goal.orchestration_mode != "agent_team" or goal.binding_ref
                            or route["source_binding"] != current.binding_ref
                            or route["binding_ref"] != quota_input["binding_ref"]
                            or self.denied_step_binding(task_id, route["binding_ref"])
                            or route["executor_kind"] not in {"codex", "claude_code"}
                            or self.is_strict_owner_window(self.get_window(window_id))):
                        raise TaskStoreError("quota_resume_substitution_unauthorized")
                if not route and identity["binding_ref"] != quota_input["binding_ref"]:
                    raise TaskStoreError("quota_reservation_identity_changed")
                if active_reservation is not None and (active_reservation["account_ref"] != quota_input["account_ref"] or active_reservation["binding_ref"] != quota_input["binding_ref"]):
                    raise TaskStoreError("quota_reservation_identity_changed")
            if quota_input is not None and not zero_dispatch_resume:
                from . import quota_reservation
                outstanding = self.quota_reservations(quota_input["account_ref"], exclude_active_for=task_id)
                latest = cur.execute("SELECT evidence_json FROM platform_quota_observations WHERE account_ref=?", (quota_input["account_ref"],)).fetchone()
                quota_need = json.loads(quota_input["need_json"])
                if active_reservation is not None:
                    previous_need = json.loads(active_reservation["quota_windows_json"])
                    for name, amount in previous_need.items():
                        proposed = quota_need["windows"].get(name, {}).get("p80")
                        if quota_reservation._number(amount) and quota_reservation._number(proposed):
                            quota_need["windows"][name]["p80"] = max(amount, proposed)
                latest_evidence = json.loads(latest["evidence_json"])
                if latest_evidence.get("aged_admission"):
                    # An aged row serves only the task prepared from that same reading: a later
                    # preparation that found no usable reading must not inherit it.
                    own = json.loads(quota_input["evidence_json"])
                    if not own.get("aged_admission") or own.get("observed_at") != latest_evidence.get("observed_at"):
                        latest_evidence["aged_admission"] = False
                quota_verdict = quota_reservation.admission(latest_evidence, quota_need, outstanding,
                    small_task=bool(quota_input["small_task"]), buffer=quota_input["safety_buffer"])
                persisted_verdict = dict(quota_verdict, _catalog_scoped=True) if catalog_quota else quota_verdict
                cur.execute("UPDATE platform_quota_admissions SET verdict_json=? WHERE task_id=?",
                            (json.dumps(persisted_verdict), task_id))
                if quota_verdict["decision"] == "quota_wait":
                    # Persist the hold without acquiring a claim or spending budgets.
                    self._commit_quota_claim(cur, catalog_quota)
                    raise TaskStoreError("QUOTA_WAIT:" + (quota_verdict["until"] or "unknown_reset"))
            if task["status"] == "QUOTA_WAIT":
                if quota_input is None or active_reservation is not None:
                    raise TaskStoreError("quota_resume_requires_fresh_reservation")
                payload = self.task_store._verify_quota_resume(task_id)
                if json.loads(quota_input["verdict_json"]).get("resume_checkpoint") != payload["resume_state"]["checkpoint_id"]:
                    raise TaskStoreError("quota_resume_requires_fresh_evidence")
                previous = cur.execute("SELECT evidence_json FROM platform_quota_admissions WHERE task_id=?", (task_id,)).fetchone()
                evidence = json.loads(previous[0])
                # Freeze the same account observation that preparation selected.
                old = cur.execute("SELECT evidence_json FROM platform_quota_observations WHERE account_ref=?", (quota_input["account_ref"],)).fetchone()
                if not old or json.loads(old[0]) != evidence:
                    raise TaskStoreError("quota_resume_evidence_changed")
                if "resume_task" not in json.loads(window["capabilities_json"]):
                    raise TaskStoreError("window_missing_resume_task_capability")
            token_reservation = int(window["per_task_token_reservation"])
            cost_reservation = int(window["per_task_cost_reservation"])
            if active_reservation is None:
                denial = self._new_reservation_denial(window)
                if denial:
                    raise TaskStoreError(denial)
            if existing is None:
                cur.execute(
                    "INSERT INTO platform_coordinator_claims VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?)",
                    (task_id, window_id, owner, epoch, now_ms + lease_ms, _utc_now(), _utc_now()),
                )
            else:
                cur.execute(
                    "UPDATE platform_coordinator_claims SET window_id = ?, owner = ?, epoch = ?, expires_at_ms = ?, status = 'ACTIVE', updated_at = ? WHERE task_id = ?",
                    (window_id, owner, epoch, now_ms + lease_ms, _utc_now(), task_id),
                )
            if active_reservation is None:
                cur.execute(
                    "INSERT INTO platform_budget_reservations "
                    "(task_id, claim_epoch, window_id, reserved_token_units, "
                    "reserved_cost_micro_units, state, observed_token_units, "
                    "observed_cost_micro_units, created_at, updated_at, reconciled_at) "
                    "VALUES (?, ?, ?, ?, ?, 'ACTIVE', NULL, NULL, ?, ?, '')",
                    (
                        task_id, epoch, window_id, token_reservation,
                        cost_reservation, _utc_now(), _utc_now(),
                    ),
                )
            elif int(active_reservation["claim_epoch"]) != epoch:
                cur.execute(
                    "UPDATE platform_budget_reservations SET claim_epoch = ?, updated_at = ? "
                    "WHERE task_id = ? AND claim_epoch = ? AND state = 'ACTIVE'",
                    (
                        epoch, _utc_now(), task_id,
                        int(active_reservation["claim_epoch"]),
                    ),
                )
            if quota_input is not None and not zero_dispatch_resume:
                cur.execute("UPDATE platform_budget_reservations SET account_ref=?, binding_ref=?, quota_windows_json=?, quota_state=?, estimate_json=? WHERE task_id=? AND claim_epoch=?",
                    (quota_input["account_ref"], quota_input["binding_ref"], json.dumps({name: value["p80"] for name, value in quota_need["windows"].items()}), quota_verdict["state"], json.dumps(quota_need), task_id, epoch))
            elif feedback_identity is not None and active_reservation is None:
                # Non-native routes have no subscription quota input. Freeze
                # only feedback metadata; do not invent quota or change its gate.
                cur.execute("UPDATE platform_budget_reservations SET estimate_json=? "
                            "WHERE task_id=? AND window_id=? AND claim_epoch=?",
                            (json.dumps({"feedback_identity": dict(feedback_identity)}),
                             task_id, window_id, epoch))
            if task["status"] == "QUOTA_WAIT":
                if route:
                    cur.execute("UPDATE tasks SET executor_kind=?,binding_ref=? WHERE id=?", (route["executor_kind"], route["binding_ref"], task_id))
                cur.execute("UPDATE tasks SET status='INTERRUPTED' WHERE id=?", (task_id,))
                cur.execute("UPDATE durable_runs SET recovery_classification='interrupted' WHERE task_id=? AND recovery_classification='quota_wait'", (task_id,))
            if free_resume:
                pass  # A host-side interruption in a continuous run spends no retry (#1538, decision B).
            elif task["status"] in {"INTERRUPTED", "QUOTA_WAIT"}:
                cur.execute(
                    "UPDATE platform_autonomous_windows SET retries_used = retries_used + 1, "
                    "updated_at = ? WHERE id = ?",
                    (_utc_now(), window_id),
                )
            else:
                cur.execute(
                    "UPDATE platform_autonomous_windows SET tasks_started = tasks_started + 1, updated_at = ? WHERE id = ?",
                    (_utc_now(), window_id),
                )
            if dispatch_permit is not None:
                cur.execute(
                    "UPDATE platform_budget_reservations SET settlement_json = ? "
                    "WHERE task_id = ? AND claim_epoch = ? AND window_id = ?",
                    (self._unstarted_permit_marker(owner, epoch), task_id, epoch, window_id),
                )
                if dispatch_permit() is not True:
                    raise TaskStoreError("dispatch_permit_denied")
            self._commit_quota_claim(cur, catalog_quota)
            return epoch, self.get_window(window_id)
        except TaskStoreError:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise TaskStoreError(f"coordinator_claim_failed:{exc}") from exc

    def renew_claim(
        self,
        *,
        window_id: str,
        task_id: str,
        owner: str,
        epoch: int,
        lease_ms: int,
    ) -> bool:
        """Extend only the caller's still-live admission claim, fenced by epoch."""
        if lease_ms <= 0:
            raise TaskStoreError("claim_lease_invalid")
        with self._lock:
            now_ms = _utc_now_ms()
            cur = self._conn.execute(
                "UPDATE platform_coordinator_claims "
                "SET expires_at_ms = MAX(expires_at_ms, ?), updated_at = ? "
                "WHERE window_id = ? AND task_id = ? AND owner = ? AND epoch = ? "
                "AND status = 'ACTIVE' AND expires_at_ms > ?",
                (now_ms + lease_ms, _utc_now(), window_id, task_id, owner, epoch, now_ms),
            )
            return cur.rowcount == 1

    def abandon_task_claim(
        self,
        *,
        window_id: str,
        task_id: str,
        owner: str,
        epoch: int,
        reason: str,
    ) -> None:
        self._finalize_task_claim(
            window_id=window_id,
            task_id=task_id,
            owner=owner,
            epoch=epoch,
            claim_status="FAILED",
            count_completion=False,
            receipt_reason="coordinator_execution_failed",
            receipt_result=reason[:220],
        )

    def begin_permitted_task_dispatch(
        self, *, window_id: str, task_id: str, owner: str, epoch: int,
        dispatch_permit: Callable[[], bool],
    ) -> None:
        """Consume the exact claim's right to release before handing it to the executor."""
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                if not self._window_current_locked(window_id):
                    raise TaskStoreError("dispatch_permit_denied")
                if self._has_prior_dispatch(cur, task_id) or cur.execute(
                    "SELECT 1 FROM tasks WHERE id = ? AND status = 'QUEUED'", (task_id,),
                ).fetchone() is None:
                    raise TaskStoreError("coordinator_claim_dispatch_unconfirmed")
                consumed = cur.execute(
                    "UPDATE platform_budget_reservations SET settlement_json = '{}' "
                    "WHERE task_id = ? AND claim_epoch = ? AND window_id = ? AND state = 'ACTIVE' "
                    "AND settlement_json = ? AND EXISTS ("
                    "SELECT 1 FROM platform_coordinator_claims c WHERE c.task_id = ? "
                    "AND c.window_id = ? AND c.owner = ? AND c.epoch = ? AND c.status = 'ACTIVE' "
                    "AND c.expires_at_ms > ?)",
                    (task_id, epoch, window_id, self._unstarted_permit_marker(owner, epoch),
                     task_id, window_id, owner, epoch, _utc_now_ms()),
                )
                if consumed.rowcount != 1:
                    raise TaskStoreError("coordinator_claim_fenced")
                if dispatch_permit() is not True:
                    raise TaskStoreError("dispatch_permit_denied")
                cur.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    cur.execute("ROLLBACK")
                raise

    def release_unstarted_task_claim(
        self, *, window_id: str, task_id: str, owner: str, epoch: int,
        reason: str = "dispatch_not_started",
    ) -> None:
        """Release a fresh claim the owning coordinator never passed to an executor."""
        self._finalize_task_claim(
            window_id=window_id, task_id=task_id, owner=owner, epoch=epoch,
            claim_status="RETIRED", count_completion=False, unstarted=True,
            receipt_reason="coordinator_claim_released", receipt_result=reason[:220],
        )

    def complete_task_claim(
        self,
        *,
        window_id: str,
        task_id: str,
        owner: str,
        epoch: int,
        result: str,
        attempt_elapsed_seconds: float | None = None,
    ) -> None:
        with self._lock:
            if self.task_store.get_task(task_id).status == "QUOTA_WAIT":
                claim = self._conn.execute("SELECT * FROM platform_coordinator_claims WHERE task_id=?",
                                           (task_id,)).fetchone()
                if (claim is not None and claim["window_id"] == window_id and claim["owner"] == owner
                        and claim["epoch"] == epoch and claim["status"] == "FAILED"):
                    return
                raise TaskStoreError("coordinator_claim_fenced")
        self._finalize_task_claim(
            window_id=window_id,
            task_id=task_id,
            owner=owner,
            epoch=epoch,
            claim_status="COMPLETE",
            count_completion=True,
            receipt_reason="coordinator_claim_completed",
            receipt_result=result[:220],
            attempt_elapsed_seconds=attempt_elapsed_seconds,
        )

    @staticmethod
    def _task_route_is_free(cur: Any, task_id: str) -> bool:
        """True only when the routing record says this task's current binding is free.

        Reads the task's latest MODEL_SELECTED decision for its current binding. No
        record, a pinned binding without one, or any other cost class counts as not
        free, so the cap is charged.
        """
        task = cur.execute("SELECT binding_ref FROM tasks WHERE id = ?", (task_id,)).fetchone()
        binding = str(task["binding_ref"] or "") if task else ""
        if not binding:
            return False
        for row in cur.execute("SELECT metadata FROM task_events WHERE task_id = ? AND type = 'MODEL_SELECTED' "
                               "ORDER BY seq DESC", (task_id,)).fetchall():
            try:
                decision = json.loads(row["metadata"] or "{}")
            except ValueError:
                return False
            if not isinstance(decision, dict) or decision.get("binding_ref") != binding:
                continue
            for candidate in decision.get("candidates") or ():
                if isinstance(candidate, dict) and candidate.get("binding_id") == binding:
                    return candidate.get("cost_class") == "free"
            return False
        return False

    def _finalize_task_claim(
        self,
        *,
        window_id: str,
        task_id: str,
        owner: str,
        epoch: int,
        claim_status: str,
        count_completion: bool,
        receipt_reason: str,
        receipt_result: str,
        in_transaction: bool = False,
        quota_usage_before: Sequence[str] | None = None,
        attempt_elapsed_seconds: float | None = None,
        unstarted: bool = False,
    ) -> str:
        """Fence a claim and reconcile its reservation exactly once.

        Optional numeric attempt timing commits with this same settlement and
        receipt. It cannot create usage, change a budget or bypass the fence.
        """

        if claim_status not in ({"RETIRED"} if unstarted else {"COMPLETE", "FAILED"}):
            raise TaskStoreError("invalid_coordinator_claim_terminal")
        with self._lock:
            cur = self._conn.cursor()
            try:
                if in_transaction:
                    if not self._conn.in_transaction:
                        raise TaskStoreError("quota_settlement_transaction_missing")
                else:
                    cur.execute("BEGIN IMMEDIATE")
                    if cur.execute(
                            "SELECT 1 FROM quota_partial_checkpoints cp JOIN durable_runs dr ON dr.run_id=cp.run_id "
                            "WHERE dr.task_id=? AND cp.request_epoch=dr.lease_epoch AND cp.state='PAUSED'",
                            (task_id,)).fetchone():
                        raise TaskStoreError("quota_pause_pending_recovery")
                from .unknown_claim_isolation import refuse_held
                refuse_held(self.task_store, task_id)
                claim = cur.execute(
                    "SELECT * FROM platform_coordinator_claims WHERE task_id = ? "
                    "AND window_id = ? AND owner = ? AND epoch = ? AND status = 'ACTIVE'",
                    (task_id, window_id, owner, epoch),
                ).fetchone()
                if claim is None:
                    raise TaskStoreError("coordinator_claim_fenced")
                reservation = cur.execute(
                    "SELECT * FROM platform_budget_reservations WHERE task_id = ? "
                    "AND claim_epoch = ? AND window_id = ? AND state = 'ACTIVE'",
                    (task_id, epoch, window_id),
                ).fetchone()
                if reservation is None:
                    raise TaskStoreError("budget_reservation_fenced")
                window = cur.execute(
                    "SELECT * FROM platform_autonomous_windows WHERE id = ?",
                    (window_id,),
                ).fetchone()
                task = cur.execute(
                    "SELECT status, executor_kind, execution_id, failure_classification, failure_detail "
                    "FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                if window is None or task is None:
                    raise TaskStoreError("budget_reconciliation_subject_missing")
                if unstarted:
                    if (task["status"] != "QUEUED" or int(window["tasks_started"]) < 1
                            or reservation["settlement_json"] != self._unstarted_permit_marker(owner, epoch)
                            or self._has_prior_dispatch(cur, task_id)):
                        raise TaskStoreError("coordinator_claim_dispatch_unconfirmed")
                all_observations = cur.execute(
                    "SELECT observation.* FROM task_usage_observations AS observation "
                    "LEFT JOIN platform_usage_charges AS charge "
                    "ON charge.observation_id = observation.id "
                    "WHERE observation.task_id = ? AND observation.window_id = ? "
                    "AND charge.observation_id IS NULL ORDER BY observation.created_at, observation.id",
                    (task_id, window_id),
                ).fetchall()
                # Positive-identity Magpie reconciliation supersedes local UNKNOWN/PARTIAL
                # rows of the same execution without double-counting (#1531).
                magpie_execs = {
                    o["execution_id"]
                    for o in all_observations
                    if o["source_kind"] == "magpie_measured" and o["status"] in {"OBSERVED", "PARTIAL"}
                }
                observations = [
                    o
                    for o in all_observations
                    if o["execution_id"] not in magpie_execs
                    or o["source_kind"] == "magpie_measured"
                ]
                owner_window = window["confirmation_mode"] == OWNER_WINDOW_MODE
                free_route = owner_window and self._task_route_is_free(cur, task_id)
                token_enforced = int(window["max_token_units"]) > 0
                cost_enforced = int(window["max_cost_micro_units"]) > 0

                def _has_known_tokens(obs: Any) -> bool:
                    return obs["status"] == "OBSERVED" and all(
                        obs[k] is not None
                        for k in ("input_units", "output_units", "reasoning_units", "cache_read_units", "cache_write_units")
                    )

                def _has_known_cost(obs: Any) -> bool:
                    return obs["status"] == "OBSERVED" and obs["cost_micro_units"] is not None

                tokens_unknown_count = sum(1 for o in observations if not _has_known_tokens(o))
                cost_unknown_count = sum(1 for o in observations if not _has_known_cost(o))
                unknown_count = tokens_unknown_count
                if cost_enforced and not free_route:
                    unknown_count = max(unknown_count, cost_unknown_count)
                missing_current_attempt_obs = quota_usage_before is not None and not any(
                        o["id"] not in quota_usage_before and o["claim_epoch"] == epoch
                        and o["execution_id"] == task["execution_id"] for o in observations)
                if missing_current_attempt_obs:
                    # A crash after saving but before usage persistence cannot attribute
                    # an earlier role's observations to the paused attempt.
                    unknown_count = max(1, unknown_count)
                usage_unknown = bool(unknown_count)
                partial_count = sum(1 for o in observations if o["status"] == "PARTIAL")
                has_partial = partial_count > 0
                from .real_settlement import is_confirmed_pre_dispatch_zero
                pre_dispatch_zero = not observations and (unstarted or is_confirmed_pre_dispatch_zero(cur, task_id, task))
                if not observations and task["executor_kind"] != "deterministic_fixture" and not pre_dispatch_zero:
                    usage_unknown = True
                    unknown_count = 1
                token_units = 0
                cost_micro_units = 0
                all_costs_known = bool(observations) and cost_unknown_count == 0
                if not observations and (pre_dispatch_zero or task["executor_kind"] == "deterministic_fixture"):
                    all_costs_known = True
                if not usage_unknown:
                    for observation in observations:
                        # #1504: the window is charged in cost-equivalent units
                        # (cache reads at 0.1, cache writes at 1.25), so a cached
                        # route no longer burns the budget like fresh input. The
                        # raw counters stay untouched in the observations.
                        units = cost_equivalent_units(observation)
                        if units is None:
                            usage_unknown = True
                            unknown_count = max(1, unknown_count)
                            token_units = 0
                            break
                        token_units += units
                        if _has_known_cost(observation):
                            cost_micro_units += int(observation["cost_micro_units"] or 0)
                for observation in all_observations:
                    cur.execute(
                        "INSERT INTO platform_usage_charges "
                        "(observation_id, window_id, task_id, claim_epoch, charged_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (observation["id"], window_id, task_id, epoch, _utc_now()),
                    )
                overrun = not usage_unknown and (
                    (
                        token_enforced
                        and token_units > int(reservation["reserved_token_units"])
                    )
                    or (
                        cost_enforced
                        and all_costs_known
                        and cost_micro_units > int(reservation["reserved_cost_micro_units"])
                    )
                )
                reservation_state = (
                    "UNKNOWN" if usage_unknown else "OVERRUN" if overrun else "RECONCILED"
                )
                recorded_cost = None if (usage_unknown or not all_costs_known) else cost_micro_units
                cur.execute(
                    "UPDATE platform_budget_reservations SET state = ?, "
                    "observed_token_units = ?, observed_cost_micro_units = ?, "
                    "updated_at = ?, reconciled_at = ? WHERE task_id = ? "
                    "AND claim_epoch = ? AND state = 'ACTIVE'",
                    (
                        reservation_state,
                        None if usage_unknown else token_units,
                        recorded_cost,
                        _utc_now(), _utc_now(), task_id, epoch,
                    ),
                )
                from . import quota_reservation
                settlement = quota_reservation.settlement(
                    [dict(o) for o in observations], json.loads(reservation["estimate_json"]),
                    usage_unknown=usage_unknown,
                    confirmed_zero=bool(not observations and pre_dispatch_zero))
                settlement["limit_cutoff"] = any(word in (task["failure_classification"] + ":" + receipt_result)
                    for word in ("usage_limit", "rate_limit", "budget_exhausted", "usage_budget", "provider_exhaustion"))
                if attempt_elapsed_seconds is not None:
                    import math
                    try:
                        valid = type(attempt_elapsed_seconds) in (int, float) and math.isfinite(attempt_elapsed_seconds) and attempt_elapsed_seconds >= 0
                    except OverflowError:
                        valid = False
                    # Numeric host telemetry belongs to this fenced settlement,
                    # not a new usage observation or a separate event/state writer.
                    settlement["attempt_metrics"] = ({"schema_version": 1, "state": "OBSERVED",
                        "wall_seconds": float(attempt_elapsed_seconds), "basis": "executor_attempt_elapsed"}
                        if valid else {"schema_version": 1, "state": "UNKNOWN", "reason": "invalid_host_timing"})
                cur.execute("UPDATE platform_budget_reservations SET settlement_json=?, quota_state=? "
                            "WHERE task_id=? AND claim_epoch=?",
                            (json.dumps(settlement), settlement["state"], task_id, epoch))
                cur.execute(
                    "UPDATE platform_coordinator_claims SET status = ?, updated_at = ? "
                    "WHERE task_id = ? AND window_id = ? AND owner = ? "
                    "AND epoch = ? AND status = 'ACTIVE'",
                    (claim_status, _utc_now(), task_id, window_id, owner, epoch),
                )
                assignments = [
                    "observed_token_units = observed_token_units + ?",
                    "observed_cost_micro_units = observed_cost_micro_units + ?",
                    "unknown_observation_count = unknown_observation_count + ?",
                    "updated_at = ?",
                ]
                values: list[Any] = [
                    0 if usage_unknown else token_units,
                    0 if usage_unknown else cost_micro_units,
                    unknown_count,
                    _utc_now(),
                ]
                if count_completion:
                    assignments.append("tasks_completed = tasks_completed + 1")
                if unstarted:
                    assignments.append("tasks_started = tasks_started - 1")
                # Owner decision 2026-11-09: in an Owner window a free model's usage does not
                # count toward the Owner's token or cost cap (only Claude and Codex are paid).
                # The observation and the reservation state stay as recorded; only the window
                # charge is zero, so neither an overrun nor unknown usage stops the window.
                # Owner decision 2026-11-08: in an Owner window an attempt with unknown usage
                # (a timeout, a lost usage report) is charged its whole reservation, or its
                # partial readings when they say more, and the window goes on. Usage stays
                # UNKNOWN and the reservation is not released; only a charge that reaches the
                # Owner's cap stops the window.
                owner_charge = usage_unknown and owner_window
                # #1531: PARTIAL observations carry usable token evidence even outside
                # Owner windows — settle the window at measured partial tokens instead of
                # blocking immediately on first PARTIAL attempt, while keeping reservations
                # conservative (UNKNOWN) and cash caps fail-closed when cost is missing.
                partial_charge = (
                    has_partial
                    and usage_unknown
                    and not owner_window
                    and (not cost_enforced or cost_unknown_count == 0)
                )
                if free_route:
                    values[0] = values[1] = 0
                elif owner_charge or partial_charge:
                    # The same weighted unit as the charge above, so a partial
                    # reading and the reservation compare like with like.
                    partial_tokens = sum(
                        cost_equivalent_units(observation, unknown_as_zero=True) or 0
                        for observation in observations
                    )
                    partial_cost = sum(int(observation["cost_micro_units"] or 0) for observation in observations)
                    if owner_charge:
                        values[0] = max(int(reservation["reserved_token_units"]), partial_tokens)
                        values[1] = max(int(reservation["reserved_cost_micro_units"]), partial_cost)
                    elif unknown_count > partial_count or missing_current_attempt_obs:
                        # Mixed PARTIAL + unmeasured UNKNOWN (or missing current attempt obs):
                        # keep reservation floor conservative so UNKNOWN is never masked.
                        values[0] = max(int(reservation["reserved_token_units"]), partial_tokens)
                        values[1] = max(int(reservation["reserved_cost_micro_units"]), partial_cost)
                    else:
                        values[0] = partial_tokens
                        values[1] = partial_cost
                    token_reached = token_enforced and int(window["observed_token_units"]) + values[0] >= int(window["max_token_units"])
                    cost_reached = cost_enforced and int(window["observed_cost_micro_units"]) + values[1] >= int(window["max_cost_micro_units"])
                    if token_reached or cost_reached:
                        if owner_charge:
                            assignments.extend(["status = 'BLOCKED'", "stop_reason = 'usage_unknown_budget_reached'"])
                        else:
                            stop = "window_cost_budget_exhausted" if cost_reached and not token_reached else "window_token_budget_exhausted"
                            assignments.extend(["status = 'BLOCKED'", f"stop_reason = '{stop}'", "enforcement_class = 'USAGE_UNKNOWN'"])
                elif usage_unknown and (token_enforced or cost_enforced
                                        or window["enforcement_class"] != "POST_RUN_OBSERVED"):
                    # Unknown usage cannot be checked against a budget, and a hard-admission window
                    # (including zero-budget delegated windows) admits no unexpected model work, so
                    # either stops. Only a POST_RUN_OBSERVED window (no budget; account CLIs never
                    # report cost) counts the unknown observation and stays bounded by its task limits.
                    assignments.extend(
                        ["status = 'BLOCKED'", "stop_reason = 'usage_unknown'", "enforcement_class = 'USAGE_UNKNOWN'"]
                    )
                elif overrun and owner_window:
                    # Owner decision 2026-11-09: an Owner window charges what the attempt
                    # actually used and goes on; it stops only when the total reaches a cap.
                    if ((token_enforced and int(window["observed_token_units"]) + values[0]
                         >= int(window["max_token_units"]))
                            or (cost_enforced and int(window["observed_cost_micro_units"]) + values[1]
                                >= int(window["max_cost_micro_units"]))):
                        assignments.extend(["status = 'BLOCKED'", "stop_reason = 'usage_budget_reached'"])
                elif overrun:
                    assignments.extend(
                        ["status = 'BLOCKED'", "stop_reason = 'usage_reservation_overrun'"]
                    )
                values.append(window_id)
                cur.execute(
                    f"UPDATE platform_autonomous_windows SET {', '.join(assignments)} WHERE id = ?",
                    values,
                )
                self.append_receipt(
                    window_id=window_id,
                    operation_type="task_execution",
                    capability="execute_task",
                    repository=self.task_store.get_task(task_id).repository,
                    subject_id=task_id,
                    decision="denied" if unstarted else "allowed",
                    reason=receipt_reason,
                    input_payload={"task_id": task_id, "claim_epoch": epoch},
                    result=f"{receipt_result}:{reservation_state}",
                )
                if owner_window and window["max_tasks"] == 1 and not unstarted:
                    self._close_single_runs(_utc_now_precise())
                if not in_transaction:
                    cur.execute("COMMIT")
                return reservation_state
            except TaskStoreError as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                if str(exc) == "receipt_persistence_failed":
                    self._conn.execute("UPDATE platform_autonomous_windows SET status='BLOCKED', "
                                       "stop_reason='receipt_persistence_failed', updated_at=? WHERE id=?",
                                       (_utc_now(), window_id))
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise TaskStoreError(f"budget_reconciliation_failed:{exc}") from exc

    def reconcile_expired_budget_reservations(self) -> tuple[str, ...]:
        """Retain expired active reservations for crash-safe claim reuse.

        A restart never silently releases budget. The next fenced claim moves
        the same reservation to its new epoch and can replay the executor
        observation idempotently before exact-once completion.
        """

        now_ms = _utc_now_ms()
        with self._lock:
            rows = self._conn.execute(
                "SELECT reservation.task_id FROM platform_budget_reservations AS reservation "
                "JOIN platform_coordinator_claims AS claim ON claim.task_id = reservation.task_id "
                "AND claim.epoch = reservation.claim_epoch "
                "WHERE reservation.state = 'ACTIVE' AND claim.status = 'ACTIVE' "
                "AND claim.expires_at_ms <= ? ORDER BY reservation.task_id",
                (now_ms,),
            ).fetchall()
        return tuple(f"budget_reservation_retained:{row['task_id']}" for row in rows)

    def window_budget_summary(self, window_id: str) -> dict[str, Any]:
        window = self.get_window(window_id)
        with self._lock:
            active = self._conn.execute(
                "SELECT COALESCE(SUM(reserved_token_units), 0) AS token_units, "
                "COALESCE(SUM(reserved_cost_micro_units), 0) AS cost_units, "
                "SUM(CASE WHEN state='ACTIVE' THEN 1 ELSE 0 END) AS reservation_count FROM platform_budget_reservations "
                "WHERE window_id = ? AND (state = 'ACTIVE' OR (state = 'UNKNOWN' AND ?))",
                # An Owner window has already charged its UNKNOWN reservations as usage.
                (window_id, window.confirmation_mode != OWNER_WINDOW_MODE),
            ).fetchone()
        reserved_tokens = int(active["token_units"])
        reserved_cost = int(active["cost_units"])
        return {
            "enforcement_class": window.enforcement_class,
            "provider_quota_state": window.provider_quota_state,
            "max_token_units": window.max_token_units or None,
            "max_cost_micro_units": window.max_cost_micro_units or None,
            "per_task_token_reservation": window.per_task_token_reservation or None,
            "per_task_cost_reservation": window.per_task_cost_reservation or None,
            "reserved_token_units": reserved_tokens,
            "reserved_cost_micro_units": reserved_cost,
            "observed_token_units": window.observed_token_units,
            "observed_cost_micro_units": window.observed_cost_micro_units,
            "remaining_token_units": (
                max(0, window.max_token_units - window.observed_token_units - reserved_tokens)
                if window.max_token_units else None
            ),
            "remaining_cost_micro_units": (
                max(0, window.max_cost_micro_units - window.observed_cost_micro_units - reserved_cost)
                if window.max_cost_micro_units else None
            ),
            "unknown_observation_count": window.unknown_observation_count,
            "active_reservation_count": int(active["reservation_count"] or 0),
            "stop_reason": window.stop_reason,
            "accounts": self.account_budget_summary(window_id),
        }

    def _delta_calibrate_locked(self, account_ref: str, after: Mapping[str, Any], rows: list[dict[str, Any]]) -> None:
        """Learn from each settled, isolated task once, against its own admission evidence (#1313 B)."""
        from statistics import median
        from . import quota_reservation
        current = self._conn.execute("SELECT rates_json, evidence_json FROM platform_quota_calibrations WHERE account_ref=?",
                                     (account_ref,)).fetchone()
        rates = json.loads(current["rates_json"]) if current else {}
        evidence = json.loads(current["evidence_json"]) if current else {}
        samples = evidence.get("delta_samples", {}) if isinstance(evidence.get("delta_samples"), dict) else {}
        learned_order = [t for t in evidence.get("delta_tasks", []) if isinstance(t, str)]
        used = set(learned_order)
        changed = False
        for row in rows:
            if row["task_id"] in used or row.get("state") == "ACTIVE" or not row.get("reconciled_at"):
                continue
            admitted = self._conn.execute("SELECT evidence_json FROM platform_quota_admissions WHERE task_id=? AND account_ref=?",
                                          (row["task_id"], account_ref)).fetchone()
            if admitted is None:
                continue
            learned = quota_reservation.delta_calibration(row["task_id"], json.loads(admitted[0]), after, rows)
            if not learned:
                continue
            used.add(row["task_id"])
            learned_order.append(row["task_id"])
            for name, rate in learned.items():
                samples.setdefault(name, []).append(rate)
                samples[name] = samples[name][-quota_reservation.DELTA_SAMPLES:]
                rates[name] = median(samples[name])
            changed = True
        if changed:
            evidence = {**evidence, "delta_samples": samples, "delta_tasks": learned_order[-200:],
                        "delta_after": after, "basis": "provider_delta_lower_bound"}
            self._conn.execute("INSERT OR REPLACE INTO platform_quota_calibrations VALUES (?,?,?)",
                               (account_ref, json.dumps(rates), json.dumps(evidence)))

    def quota_calibration(self, account_ref: str) -> dict[str, float]:
        with self._lock:
            row = self._conn.execute("SELECT rates_json FROM platform_quota_calibrations WHERE account_ref=?", (account_ref,)).fetchone()
            return json.loads(row[0]) if row else {}

    def quota_calibration_record(self, account_ref: str) -> tuple[dict[str, float], dict[str, Any]]:
        """Return both persisted calibration rates and evidence metadata."""
        with self._lock:
            row = self._conn.execute(
                "SELECT rates_json, evidence_json FROM platform_quota_calibrations WHERE account_ref=?",
                (account_ref,),
            ).fetchone()
            if not row:
                return {}, {}
            return json.loads(row["rates_json"] or "{}"), json.loads(row["evidence_json"] or "{}")

    def account_budget_summary(self, window_id: str) -> dict[str, Any]:
        """Account totals retain NULL actual/error whenever any usage is unresolved."""
        result = {}
        with self._lock:
            rows = self._conn.execute("SELECT * FROM platform_budget_reservations WHERE window_id=? AND account_ref<>''", (window_id,)).fetchall()
            for row in rows:
                entry = result.setdefault(row["account_ref"], {"reserved": {}, "actual": {}, "estimate_error": {},
                    "unknown_count": 0, "quota_held_tasks": 0, "limit_cutoff_count": 0,
                    "actual_token_units": 0, "actual_cost_micro_units": 0, "actual_basis": "measured_cost_with_frozen_calibration"})
                fact = json.loads(row["settlement_json"])
                actual = fact.get("actual_windows", {})
                for name, reserved in json.loads(row["quota_windows_json"]).items():
                    entry["reserved"][name] = entry["reserved"].get(name, 0) + reserved
                    value = actual.get(name)
                    previous = entry["actual"].get(name, 0)
                    entry["actual"][name] = previous + value if previous is not None and value is not None else None
                    entry["estimate_error"][name] = (entry["actual"][name] - entry["reserved"][name]
                        if entry["actual"][name] is not None else None)
                entry["unknown_count"] += int(row["state"] == "UNKNOWN" or row["quota_state"] == "UNKNOWN")
                entry["limit_cutoff_count"] += int(fact.get("limit_cutoff", False))
                for name, column in (("actual_token_units", "observed_token_units"), ("actual_cost_micro_units", "observed_cost_micro_units")):
                    entry[name] = entry[name] + row[column] if entry[name] is not None and row[column] is not None else None
            for row in self._conn.execute("SELECT account_ref, verdict_json FROM platform_quota_admissions"):
                if json.loads(row["verdict_json"]).get("decision") == "quota_wait":
                    entry = result.setdefault(row["account_ref"], {"reserved": {}, "actual": {}, "estimate_error": {},
                        "unknown_count": 0, "quota_held_tasks": 0, "limit_cutoff_count": 0,
                        "actual_token_units": None, "actual_cost_micro_units": None})
                    entry["quota_held_tasks"] += 1
        return result

    def append_receipt(
        self,
        *,
        window_id: str,
        operation_type: str,
        capability: str,
        repository: str,
        subject_id: str,
        decision: str,
        reason: str,
        input_payload: Mapping[str, Any],
        external_id: str = "",
        result: str = "",
    ) -> OperationReceipt:
        reject_sensitive_keys(input_payload)
        receipt_id = _id("receipt")
        with self._lock:
            window = self.get_window(window_id)
            binding = self.window_policy_binding(window_id)
            authority = binding["authority"]
            budget = {"tasks_remaining": max(0, window.max_tasks - window.tasks_started),
                      "retries_remaining": max(0, window.max_retries - window.retries_used),
                      "max_concurrent_tasks": window.max_concurrent_tasks,
                      "observed_token_units": window.observed_token_units,
                      "observed_cost_micro_units": window.observed_cost_micro_units,
                      "unknown_observation_count": window.unknown_observation_count}
            evidence = {"external_id": external_id, "result_digest": sha256_json(result),
                        "decision_content_sha256": authority.get("decision_content_sha256", ""),
                        "command_plan_sha256": authority.get("command_plan_sha256", ""),
                        "host_instance_id": authority.get("host_instance_id", ""),
                        "delegation_slot_id": binding["delegation_slot_id"]}
            preconditions = {"status": window.status, "starts_at": window.starts_at,
                             "expires_at": window.expires_at, "policy_digest": window.policy_digest,
                             "capabilities": window.capabilities, "repositories": window.repositories,
                             "authority_digest": sha256_json(authority)}
            try:
                self._conn.execute(
                "INSERT INTO platform_operation_receipts "
                "(id, window_id, operation_type, capability, repository, subject_id, decision, reason, "
                "input_digest, external_id, result, remaining_tasks, created_at, policy_revision, policy_digest, actor, "
                "confirmation_mode, preconditions_digest, budget_json, evidence_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    receipt_id,
                    window_id,
                    operation_type,
                    capability,
                    repository,
                    subject_id,
                    decision,
                    reason[:300],
                    sha256_json(input_payload),
                    external_id,
                    result[:300],
                    max(0, window.max_tasks - window.tasks_started),
                    _utc_now(),
                    window.policy_revision, window.policy_digest, window.owner_identity,
                    binding["confirmation_mode"], sha256_json(preconditions),
                    canonical_json(budget), canonical_json(evidence),
                ),
                )
            except Exception as exc:
                # A partial effect with missing receipt remains visibly blocked;
                # never reset a spent claim or silently continue publication.
                self._conn.execute("UPDATE platform_autonomous_windows SET status = 'BLOCKED', "
                                   "stop_reason = 'receipt_persistence_failed', updated_at = ? WHERE id = ?",
                                   (_utc_now(), window_id))
                raise TaskStoreError("receipt_persistence_failed") from exc
            row = self._conn.execute("SELECT * FROM platform_operation_receipts WHERE id = ?", (receipt_id,)).fetchone()
            return self._row_to_receipt(row)

    def receipt_totals(self, *, window_id: str) -> dict[str, int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS total, COALESCE(SUM(decision = 'allowed'), 0) AS allowed, "
                "COALESCE(SUM(decision = 'denied'), 0) AS denied FROM platform_operation_receipts WHERE window_id = ?",
                (window_id,),
            ).fetchone()
            return {key: int(row[key]) for key in ("allowed", "denied", "total")}

    def list_receipts_page(self, *, window_id: str, limit: int = 100, cursor: str | None = None) -> dict[str, Any]:
        bounded = page_limit(limit)
        with self._lock:
            latest = int(self._conn.execute("SELECT COALESCE(MAX(seq), 0) FROM platform_operation_receipts WHERE window_id = ?",
                                            (window_id,)).fetchone()[0])
            snapshot, before = latest, latest + 1
            if cursor is not None:
                try:
                    if not isinstance(cursor, str) or not 1 <= len(cursor) <= 1024:
                        raise ValueError
                    payload = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
                    if (not isinstance(payload, list) or len(payload) != 4 or payload[0] != window_id
                            or type(payload[1]) is not int or payload[1] != 1
                            or type(payload[2]) is not int or type(payload[3]) is not int
                            or not 0 <= payload[2] <= latest or not 1 <= payload[3] <= payload[2] + 1):
                        raise ValueError
                    snapshot, before = payload[2:]
                except (ValueError, TypeError, UnicodeError) as exc:
                    raise TaskStoreError("invalid_receipt_cursor") from exc
            rows = self._conn.execute("SELECT * FROM platform_operation_receipts WHERE window_id = ? "
                                      "AND seq <= ? AND seq < ? ORDER BY seq DESC LIMIT ?",
                                      (window_id, snapshot, before, bounded + 1)).fetchall()
            items = rows[:bounded]
            next_cursor = None
            if len(rows) > bounded:
                payload = canonical_json([window_id, 1, snapshot, int(items[-1]["seq"])])
                next_cursor = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
            return {"items": [self._row_to_receipt(row) for row in items], "next_cursor": next_cursor,
                    "snapshot_seq": snapshot}

    def list_receipts(self, *, window_id: str, limit: int = 200) -> tuple[OperationReceipt, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM platform_operation_receipts WHERE window_id = ? ORDER BY seq DESC LIMIT ?",
                (window_id, max(1, min(limit, 1000))),
            ).fetchall()
            return tuple(self._row_to_receipt(row) for row in rows)

    # Publication state ------------------------------------------------

    def get_publication(self, task_id: str) -> PublicationRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM platform_publications WHERE task_id = ?", (task_id,)
            ).fetchone()
            return self._row_to_publication(row) if row is not None else None

    def upsert_publication(
        self,
        *,
        task_id: str,
        repository: str,
        base_branch: str,
        branch: str,
        status: str,
        request_digest: str,
        commit_sha: str = "",
        pr_number: int = 0,
        pr_url: str = "",
        failure_classification: str = "",
    ) -> PublicationRecord:
        if status not in PUBLICATION_STATES:
            raise TaskStoreError(f"invalid_publication_status:{status}")
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM platform_publications WHERE task_id = ?", (task_id,)
            ).fetchone()
            now = _utc_now()
            if existing is None:
                self._conn.execute(
                    "INSERT INTO platform_publications VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        _id("publication"), task_id, repository, base_branch, branch,
                        status, commit_sha, pr_number, pr_url, request_digest,
                        failure_classification, now, now,
                    ),
                )
            else:
                if existing["request_digest"] != request_digest:
                    raise TaskStoreError("publication_request_digest_mismatch")
                self._conn.execute(
                    "UPDATE platform_publications SET status = ?, commit_sha = ?, pr_number = ?, pr_url = ?, "
                    "failure_classification = ?, updated_at = ? WHERE task_id = ?",
                    (status, commit_sha, pr_number, pr_url, failure_classification, now, task_id),
                )
        result = self.get_publication(task_id)
        assert result is not None
        return result

    def compare_and_set_publication(
        self,
        *,
        task_id: str,
        goal_id: str,
        expected_goal_revision: int,
        window_id: str,
        expected_status: str,
        expected_commit_sha: str,
        expected_request_digest: str,
        status: str,
    ) -> bool:
        """Move one publication receipt only while it still holds the expected state.

        A reader that observed a receipt a moment ago must never overwrite a
        publication that really happened in the meantime: the row moves only
        while it still carries the status, commit and request digest the caller
        read. The window and archived Goal are checked under the same writer
        transaction so a concurrent stop or replan wins if it committed first.
        """
        if status not in PUBLICATION_STATES:
            raise TaskStoreError(f"invalid_publication_status:{status}")
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                if not self._window_current_locked(window_id):
                    raise TaskStoreError("publication_reconcile_no_active_window")
                goal = self.get_goal(goal_id)
                if goal.status not in ARCHIVED_PUBLICATION_GOAL_STATES:
                    raise TaskStoreError("publication_reconcile_goal_not_archived")
                if goal.revision != expected_goal_revision:
                    raise TaskStoreError("publication_reconcile_goal_changed")
                if self.get_window(window_id).continuous:
                    if goal.window_id != window_id:
                        raise TaskStoreError("publication_reconcile_denied_by_window")
                    self.check_owner_window_goal(window_id, goal_id)
                cursor = self._conn.execute(
                    "UPDATE platform_publications SET status = ?, updated_at = ? "
                    "WHERE task_id = ? AND status = ? AND commit_sha = ? AND request_digest = ?",
                    (status, _utc_now(), task_id, expected_status, expected_commit_sha,
                     expected_request_digest),
                )
                self._conn.commit()
                return cursor.rowcount == 1
            except BaseException:
                self._conn.rollback()
                raise

    def durable_workspace(self, task_id: str) -> Mapping[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT run_id, repository_base_sha, worktree_path, worktree_head_sha, accepted_checkpoint "
                "FROM durable_runs WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if row is None:
                raise TaskStoreError("publication_requires_durable_run")
            return dict(row)

    # Inbox display state ----------------------------------------------

    def capture_inbox_item(
        self,
        *,
        title: str,
        objective: str,
        repository: str = "dddd2024/reverse-agent",
    ) -> InboxItemRecord:
        title = title.strip()
        objective = objective.strip()
        repository = repository.strip() or "dddd2024/reverse-agent"
        if not title or not objective:
            raise TaskStoreError("inbox_item_title_and_objective_required")
        reject_sensitive_keys({"title": title, "objective": objective})
        now = _utc_now()
        item_id = _id("inbox")
        with self._lock:
            self._conn.execute(
                "INSERT INTO platform_inbox_items "
                "(id, title, objective, repository, status, promoted_goal_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'CAPTURED', '', ?, ?)",
                (item_id, title, objective, repository, now, now),
            )
        return self.get_inbox_item(item_id)

    def get_inbox_item(self, item_id: str) -> InboxItemRecord:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM platform_inbox_items WHERE id = ?", (item_id,)
            ).fetchone()
            if row is None:
                raise TaskStoreError(f"inbox_item_not_found:{item_id}")
            return self._row_to_inbox_item(row)

    def list_inbox_items(
        self, *, status: str | None = None, limit: int = 200
    ) -> tuple[InboxItemRecord, ...]:
        with self._lock:
            if status is not None:
                if status not in INBOX_STATES:
                    raise TaskStoreError(f"invalid_inbox_status:{status}")
                rows = self._conn.execute(
                    "SELECT * FROM platform_inbox_items WHERE status = ? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (status, max(1, min(limit, 500))),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM platform_inbox_items ORDER BY created_at DESC LIMIT ?",
                    (max(1, min(limit, 500)),),
                ).fetchall()
            return tuple(self._row_to_inbox_item(row) for row in rows)

    def mark_inbox_item_promoted(self, item_id: str, *, goal_id: str) -> InboxItemRecord:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE platform_inbox_items SET status = 'PROMOTED', promoted_goal_id = ?, "
                "updated_at = ? WHERE id = ? AND status = 'CAPTURED'",
                (goal_id, _utc_now(), item_id),
            )
            if cur.rowcount != 1:
                existing = self.get_inbox_item(item_id)
                if existing.status == "PROMOTED" and existing.promoted_goal_id == goal_id:
                    return existing
                raise TaskStoreError(f"inbox_item_not_promotable:{item_id}:{existing.status}")
        return self.get_inbox_item(item_id)

    def dismiss_inbox_item(self, item_id: str) -> InboxItemRecord:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE platform_inbox_items SET status = 'DISMISSED', updated_at = ? "
                "WHERE id = ? AND status = 'CAPTURED'",
                (_utc_now(), item_id),
            )
            if cur.rowcount != 1:
                existing = self.get_inbox_item(item_id)
                if existing.status == "DISMISSED":
                    return existing
                raise TaskStoreError(f"inbox_item_not_dismissable:{item_id}:{existing.status}")
        return self.get_inbox_item(item_id)

    # Roadmap display metadata -----------------------------------------

    def create_roadmap_phase(
        self,
        *,
        title: str,
        position: int,
        description: str = "",
    ) -> RoadmapPhaseRecord:
        title = title.strip()
        description = description.strip()
        if not title:
            raise TaskStoreError("roadmap_phase_title_required")
        reject_sensitive_keys({"title": title, "description": description})
        now = _utc_now()
        phase_id = _id("phase")
        with self._lock:
            self._conn.execute(
                "INSERT INTO platform_roadmap_phases "
                "(id, title, position, description, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (phase_id, title, int(position), description, now, now),
            )
        return self.get_roadmap_phase(phase_id)

    def get_roadmap_phase(self, phase_id: str) -> RoadmapPhaseRecord:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM platform_roadmap_phases WHERE id = ?", (phase_id,)
            ).fetchone()
            if row is None:
                raise TaskStoreError(f"roadmap_phase_not_found:{phase_id}")
            return self._row_to_roadmap_phase(row)

    def list_roadmap_phases(self, *, limit: int = 100) -> tuple[RoadmapPhaseRecord, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM platform_roadmap_phases ORDER BY position ASC, created_at ASC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
            return tuple(self._row_to_roadmap_phase(row) for row in rows)

    def attach_goal_to_phase(self, phase_id: str, goal_id: str) -> None:
        self.get_roadmap_phase(phase_id)
        self.get_goal(goal_id)
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO platform_roadmap_phase_goals (phase_id, goal_id, attached_at) "
                "VALUES (?, ?, ?)",
                (phase_id, goal_id, _utc_now()),
            )

    def detach_goal_from_phase(self, phase_id: str, goal_id: str) -> None:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM platform_roadmap_phase_goals WHERE phase_id = ? AND goal_id = ?",
                (phase_id, goal_id),
            )
            if cur.rowcount != 1:
                raise TaskStoreError("roadmap_phase_goal_not_attached")

    def list_phase_goal_ids(self, phase_id: str) -> tuple[str, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT goal_id FROM platform_roadmap_phase_goals WHERE phase_id = ? "
                "ORDER BY attached_at ASC",
                (phase_id,),
            ).fetchall()
            return tuple(str(row["goal_id"]) for row in rows)

    # Serialization ----------------------------------------------------

    @staticmethod
    def _row_to_goal(row: Any) -> GoalRecord:
        return GoalRecord(
            id=row["id"], title=row["title"], objective=row["objective"], repository=row["repository"],
            status=row["status"], revision=int(row["revision"]), spec_markdown=row["spec_markdown"],
            plan_markdown=row["plan_markdown"], tasks=tuple(json.loads(row["tasks_json"] or "[]")),
            acceptance_criteria=tuple(json.loads(row["acceptance_json"] or "[]")),
            artifact_digest=row["artifact_digest"], executor_kind=row["executor_kind"],
            orchestration_mode=row["orchestration_mode"], binding_ref=row["binding_ref"],
            policy_ref=row["policy_ref"], window_id=row["window_id"], idempotency_key=row["idempotency_key"],
            created_at=row["created_at"], updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_window(row: Any) -> AutonomousWindowRecord:
        return AutonomousWindowRecord(
            id=row["id"], policy_id=row["policy_id"], policy_revision=int(row["policy_revision"]),
            policy_digest=row["policy_digest"], owner_identity=row["owner_identity"],
            confirmation=row["confirmation"], starts_at=row["starts_at"], expires_at=row["expires_at"],
            status=row["status"], repositories=tuple(json.loads(row["repositories_json"] or "[]")),
            capabilities=tuple(json.loads(row["capabilities_json"] or "[]")),
            max_concurrent_tasks=int(row["max_concurrent_tasks"]), max_tasks=int(row["max_tasks"]),
            max_retries=int(row["max_retries"]), tasks_started=int(row["tasks_started"]),
            tasks_completed=int(row["tasks_completed"]), retries_used=int(row["retries_used"]),
            max_token_units=int(row["max_token_units"]),
            max_cost_micro_units=int(row["max_cost_micro_units"]),
            per_task_token_reservation=int(row["per_task_token_reservation"]),
            per_task_cost_reservation=int(row["per_task_cost_reservation"]),
            provider_quota_state=row["provider_quota_state"],
            enforcement_class=row["enforcement_class"],
            observed_token_units=int(row["observed_token_units"]),
            observed_cost_micro_units=int(row["observed_cost_micro_units"]),
            unknown_observation_count=int(row["unknown_observation_count"]),
            stop_reason=row["stop_reason"], created_at=row["created_at"], updated_at=row["updated_at"],
            canonical_policy_digest=row["canonical_policy_digest"], confirmation_mode=row["confirmation_mode"],
            instance_id=json.loads(row["policy_authority_json"]).get("host_instance_id", ""),
        )

    @staticmethod
    def _row_to_receipt(row: Any) -> OperationReceipt:
        return OperationReceipt(
            id=row["id"], window_id=row["window_id"], operation_type=row["operation_type"],
            capability=row["capability"], repository=row["repository"], subject_id=row["subject_id"],
            decision=row["decision"], reason=row["reason"], input_digest=row["input_digest"],
            external_id=row["external_id"], result=row["result"], remaining_tasks=int(row["remaining_tasks"]),
            created_at=row["created_at"],
            policy_revision=int(row["policy_revision"]), policy_digest=row["policy_digest"], actor=row["actor"],
            confirmation_mode=row["confirmation_mode"], preconditions_digest=row["preconditions_digest"],
            budget=json.loads(row["budget_json"]), evidence=json.loads(row["evidence_json"]),
        )

    @staticmethod
    def _row_to_publication(row: Any) -> PublicationRecord:
        return PublicationRecord(
            id=row["id"], task_id=row["task_id"], repository=row["repository"], base_branch=row["base_branch"],
            branch=row["branch"], status=row["status"], commit_sha=row["commit_sha"],
            pr_number=int(row["pr_number"]), pr_url=row["pr_url"], request_digest=row["request_digest"],
            failure_classification=row["failure_classification"], created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_inbox_item(row: Any) -> InboxItemRecord:
        return InboxItemRecord(
            id=row["id"], title=row["title"], objective=row["objective"], repository=row["repository"],
            status=row["status"], promoted_goal_id=row["promoted_goal_id"],
            created_at=row["created_at"], updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_roadmap_phase(row: Any) -> RoadmapPhaseRecord:
        return RoadmapPhaseRecord(
            id=row["id"], title=row["title"], position=int(row["position"]),
            description=row["description"], created_at=row["created_at"], updated_at=row["updated_at"],
        )

    def record_planning_usage(
        self,
        goal_id: str,
        *,
        goal_revision: int,
        executor_kind: str,
        binding_ref: str,
        status: str,
        usage_status: str,
        usage: Mapping[str, Any] | None = None,
        error: str = "",
        wall_seconds: float | None = None,
        dispatch_lock_ref: str = "",
    ) -> int:
        """Persist one Goal planning attempt and its observed or unknown usage (#1533/#1507)."""
        in_u, cr_u, cw_u, out_u, reas_u, cost_u, usage_json = _normalize_planning_usage(
            executor_kind, usage_status, usage
        )
        wall = float(wall_seconds) if isinstance(wall_seconds, (int, float)) and wall_seconds >= 0 else None
        safe_error = _sanitize_planning_error(error)
        now = _utc_now()
        with self._lock:
            owns_transaction = not self._conn.in_transaction
            if status == "RUNNING" and owns_transaction:
                self._conn.execute("BEGIN IMMEDIATE")
            try:
                scope = self._research_dispatch_scope(goal_id) if status == "RUNNING" else None
                if dispatch_lock_ref and (
                    status != "RUNNING" or (scope is None and self._canonical_research_goal_key(goal_id) is None)
                    or re.fullmatch(r"[0-9a-f]{32}", dispatch_lock_ref) is None
                    or not self._research_planning_lock_path(dispatch_lock_ref).is_file()
                    or not self._research_planning_lock_held(dispatch_lock_ref)
                ):
                    raise TaskStoreError("research_planning_lock_unverified")
                if scope is not None:
                    self._require_idle_research_campaign(scope)
                    if self._conn.execute(
                        "SELECT 1 FROM platform_goal_planning_usage WHERE goal_id = ? "
                        "AND goal_revision = ? AND status = 'RUNNING' LIMIT 1",
                        (goal_id, goal_revision),
                    ).fetchone():
                        raise TaskStoreError("research_planning_outcome_unconfirmed")
                    if not dispatch_lock_ref:
                        # A legacy goal may become associated with a trusted
                        # campaign after preparing the call but before this write.
                        raise TaskStoreError("research_dispatch_scope_changed")
                cur = self._conn.execute(
                    "INSERT INTO platform_goal_planning_usage ("
                    "goal_id, goal_revision, executor_kind, binding_ref, status, usage_status, "
                    "input_units, cache_read_units, cache_write_units, output_units, reasoning_units, "
                    "cost_micro_units, usage_json, error, wall_seconds, created_at, settled_at, dispatch_lock_ref"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        goal_id,
                        int(goal_revision),
                        executor_kind,
                        binding_ref,
                        status,
                        usage_status,
                        in_u,
                        cr_u,
                        cw_u,
                        out_u,
                        reas_u,
                        cost_u,
                        usage_json,
                        safe_error,
                        wall,
                        now,
                        "" if status == "RUNNING" else _utc_now_precise(),
                        dispatch_lock_ref,
                    ),
                )
                if owns_transaction:
                    self._conn.commit()
                return int(cur.lastrowid)
            except BaseException:
                if owns_transaction:
                    self._conn.rollback()
                raise

    def settle_planning_usage(
        self,
        attempt_id: int,
        *,
        executor_kind: str,
        status: str,
        usage_status: str,
        usage: Mapping[str, Any] | None = None,
        error: str = "",
        wall_seconds: float | None = None,
    ) -> None:
        """Update an already-persisted planning attempt row after execution completes or fails."""
        in_u, cr_u, cw_u, out_u, reas_u, cost_u, usage_json = _normalize_planning_usage(
            executor_kind, usage_status, usage
        )
        wall = float(wall_seconds) if isinstance(wall_seconds, (int, float)) and wall_seconds >= 0 else None
        safe_error = _sanitize_planning_error(error)
        with self._lock:
            self._conn.execute(
                "UPDATE platform_goal_planning_usage SET "
                "status = ?, usage_status = ?, input_units = ?, cache_read_units = ?, "
                "cache_write_units = ?, output_units = ?, reasoning_units = ?, "
                "cost_micro_units = ?, usage_json = ?, error = ?, wall_seconds = ?, settled_at = ? "
                "WHERE id = ?",
                (
                    status,
                    usage_status,
                    in_u,
                    cr_u,
                    cw_u,
                    out_u,
                    reas_u,
                    cost_u,
                    usage_json,
                    safe_error,
                    wall,
                    _utc_now_precise(),
                    int(attempt_id),
                ),
            )
            self._conn.commit()

    def list_goal_planning_usage(self, goal_id: str) -> tuple[dict[str, Any], ...]:
        """Return persisted planning attempt rows for one Goal ordered chronologically."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, goal_id, goal_revision, executor_kind, binding_ref, status, usage_status, "
                "input_units, cache_read_units, cache_write_units, output_units, reasoning_units, "
                "cost_micro_units, usage_json, error, wall_seconds, created_at "
                "FROM platform_goal_planning_usage WHERE goal_id = ? ORDER BY id ASC",
                (goal_id,),
            ).fetchall()
            return tuple(dict(row) for row in rows)
