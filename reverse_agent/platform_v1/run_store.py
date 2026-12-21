"""Server-owned SQLite task and event store for Platform V1.

Task/run truth lives in the trusted loopback Task API, not in the React Query
cache. Every task carries a server-generated id, and every lifecycle change
is recorded as an append-only event so the task can be re-read after a
crash or server restart and still reconstruct its full history.

Idempotency keys are enforced at the store layer: creating a task with an
idempotency key that already exists returns the existing task instead of
creating a duplicate.

Durable-path mutations MUST be fenced: owner+epoch validation and the
actual mutation occur under the SAME TaskStore lock boundary. Public
non-durable APIs (transition_to, set_changed_files, add_event, etc.)
remain backward-compatible for single/normal execution paths.
"""

from __future__ import annotations

import sqlite3
import json
import re
import time
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from threading import Event, RLock
from typing import Any, Callable, Mapping, Sequence

from .history_pagination import decode_cursor, encode_cursor, page_limit
from .usage_ledger import cost_equivalent_units


def server_tool_phase(metadata: Mapping[str, Any]) -> str:
    phase = metadata.get("tool_phase")
    tool_id = metadata.get("tool_observation_id")
    if (metadata.get("executor_kind") == "opencode"
            and metadata.get("transport_kind") == "server"
            and metadata.get("progress_kind") == "stream"
            and metadata.get("stream_event") == "message.part.updated"
            and isinstance(phase, str) and phase in ("REQUESTED", "START_REPORTED", "TERMINAL_REPORTED")
            and isinstance(tool_id, str) and re.fullmatch(r"tool-[0-9a-f]{64}", tool_id)):
        return phase
    return ""


TASK_STATUS_ORDER = (
    "QUEUED",
    "PREPARING_WORKSPACE",
    "RUNNING",
    "RUNNING_FIXTURE",
    "VALIDATING",
    "READY_FOR_REVIEW",
    "READY_FOR_REVIEW_FIXTURE",
    "INTERRUPTED",
    "QUOTA_WAIT",
    "BLOCKED",
    "FAILED",
    "CANCELLED",
)
TERMINAL_STATUSES = frozenset({
    "READY_FOR_REVIEW",
    "READY_FOR_REVIEW_FIXTURE",
    "BLOCKED",
    "FAILED",
    "CANCELLED",
})

VALID_EVENT_TYPES = frozenset({
    "MODEL_SELECTED",
    "MODEL_REFUSED",
    "MODEL_SELECTION_FAILED",
    "DISCOVERED",
    "VALIDATED",
    "WORKSPACE_READY",
    "EXECUTOR_RUNNING",
    "EXECUTOR_FINISHED",
    "EXECUTOR_PROGRESS",
    "EXECUTOR_COMPLETED",
    "LOCAL_VALIDATED",
    "LINE_ENDINGS_NORMALIZED",
    "QUEUE_CANCELLED",
    "DESKTOP_STOP_REQUESTED",
})

TRANSITION_RULES: dict[str, tuple[str, ...]] = {
    "QUEUED": (
        "PREPARING_WORKSPACE",
        "BLOCKED",
        "FAILED",
        "CANCELLED",
    ),
    "PREPARING_WORKSPACE": (
        "RUNNING",
        "RUNNING_FIXTURE",
        "BLOCKED",
        "FAILED",
        "CANCELLED",
        "INTERRUPTED",
    ),
    "RUNNING": (
        "VALIDATING",
        "BLOCKED",
        "FAILED",
        "CANCELLED",
        "INTERRUPTED",
    ),
    "RUNNING_FIXTURE": (
        "VALIDATING",
        "BLOCKED",
        "FAILED",
        "CANCELLED",
        "INTERRUPTED",
    ),
    "VALIDATING": (
        "READY_FOR_REVIEW",
        "READY_FOR_REVIEW_FIXTURE",
        "BLOCKED",
        "FAILED",
        "CANCELLED",
        "INTERRUPTED",
    ),
    "QUOTA_WAIT": ("CANCELLED",),
    "INTERRUPTED": (
        "RUNNING",
        "RUNNING_FIXTURE",
        "BLOCKED",
        "FAILED",
        "CANCELLED",
    ),
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def _utc_now_ms() -> int:
    return int(time.time() * 1000)


def _short_uuid() -> str:
    return uuid.uuid4().hex[:12]


# A host restart that stopped workspace preparation before anything ran (2026-11-17).
ORPHANED_PREPARATION = "orphaned_preparation"


def _single_dispatch_idempotency_key(task_id: str, execution_id: str) -> str:
    return f"single-exec-{task_id}-{execution_id}"


def pre_dispatch_interruption(conn: sqlite3.Connection, task: Any, *, now_ms: int | None = None,
                              own_claim: bool = False) -> bool:
    """True when nothing of the task's latest attempt was dispatched and nothing can still be live.

    All must hold: the task is not a model review (a review calls its model without a
    PRE_PLANNER checkpoint and resumes from an empty one); its latest durable run (if any)
    has neither a prepared worktree nor an accepted checkpoint (the model only runs after
    PRE_PLANNER is accepted); the task has no external-operation row at all; no durable lease
    is live; and no ACTIVE coordinator claim is unexpired (``own_claim``: the caller's own
    current claim is the only live one, checked by the caller's fence). Such an attempt can
    be closed and replaced without risk of a second executor or a duplicated outside call.
    """
    from .artifact_handoff import model_review_input
    try:
        if model_review_input(task):
            return False
    except Exception:  # noqa: BLE001 - an unreadable contract is never treated as pre-dispatch
        return False
    task_id = task.id
    now_ms = _utc_now_ms() if now_ms is None else now_ms
    run = conn.execute(
        "SELECT worktree_prepared_at, accepted_checkpoint FROM durable_runs WHERE task_id = ? "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()
    if run is not None and (run["worktree_prepared_at"] or run["accepted_checkpoint"]):
        return False
    if conn.execute("SELECT 1 FROM durable_external_operations WHERE task_id = ? LIMIT 1",
                    (task_id,)).fetchone() is not None:
        return False
    if conn.execute("SELECT 1 FROM durable_runs WHERE task_id = ? AND lease_owner != '' "
                    "AND lease_expiry_ms > ? LIMIT 1", (task_id, now_ms)).fetchone() is not None:
        return False
    if own_claim or conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                                 "AND name = 'platform_coordinator_claims'").fetchone() is None:
        return True
    return conn.execute("SELECT 1 FROM platform_coordinator_claims WHERE task_id = ? AND status = 'ACTIVE' "
                        "AND expires_at_ms > ? LIMIT 1", (task_id, now_ms)).fetchone() is None


def _is_truthy_id(value: str | None) -> bool:
    return value is not None and value.strip() != ""


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Task:
    id: str
    title: str
    repository: str
    status: str
    executor_kind: str
    execution_id: str
    model_profile_ref: str
    binding_ref: str
    permission_profile: str
    policy_ref: str
    workspace: str
    branch: str
    created_at: str
    updated_at: str
    orchestration_mode: str = "single"
    failure_classification: str = ""
    failure_detail: str = ""
    failure_reset_at: str = ""
    failure_at: str = ""
    validation_command_id: str = ""
    validation_exit_code: int | None = None
    validation_output_digest: str = ""
    idempotency_key: str = ""
    changed_files: tuple[Mapping[str, Any], ...] = ()
    evidence_refs: tuple[Mapping[str, Any], ...] = ()
    events: tuple[Mapping[str, Any], ...] = ()
    event_count: int = 0


@dataclass(frozen=True)
class TaskEvent:
    id: str
    task_id: str
    type: str
    timestamp: str
    title: str
    description: str
    raw_log: str
    metadata: Mapping[str, Any]


@dataclass(frozen=True)
class QueueCancelOutcome:
    """Bounded result of the queue-only owner cancellation operation."""

    status: str
    reason_code: str
    task: Task


@dataclass(frozen=True)
class UsageObservation:
    """Sanitized numeric model-usage fact; never contains a raw executor event."""

    id: str
    task_id: str
    window_id: str
    claim_epoch: int
    execution_id: str
    role: str
    model_id: str
    provider_id: str
    source_kind: str
    source_id: str
    status: str
    input_units: int | None
    output_units: int | None
    reasoning_units: int | None
    cache_read_units: int | None
    cache_write_units: int | None
    cost_micro_units: int | None
    payload_digest: str
    created_at: str

    def verify_payload(self) -> None:
        """Check a retained row under the same label, counter and digest rules as a write."""
        got = _usage_payload_digest(
            observation_id=self.id, execution_id=self.execution_id, role=self.role, model_id=self.model_id,
            provider_id=self.provider_id, source_kind=self.source_kind, source_id=self.source_id, status=self.status,
            input_units=self.input_units, output_units=self.output_units, reasoning_units=self.reasoning_units,
            cache_read_units=self.cache_read_units, cache_write_units=self.cache_write_units,
            cost_micro_units=self.cost_micro_units,
        )
        if self.payload_digest != got:
            raise TaskStoreError("usage_observation_digest_mismatch")


def _usage_payload_digest(*, observation_id: str, execution_id: str, role: str, model_id: str,
                          provider_id: str, source_kind: str, source_id: str, status: str,
                          input_units: int | None, output_units: int | None, reasoning_units: int | None,
                          cache_read_units: int | None, cache_write_units: int | None,
                          cost_micro_units: int | None) -> str:
    import hashlib
    import re

    labels = {
        "observation_id": observation_id,
        "execution_id": execution_id,
        "role": role,
        "model_id": model_id,
        "provider_id": provider_id,
        "source_kind": source_kind,
        "source_id": source_id,
    }
    safe_label = re.compile(r"^[A-Za-z0-9._:/@-]*$")
    for name, value in labels.items():
        if not isinstance(value, str) or len(value) > 256:
            raise TaskStoreError(f"invalid_usage_label:{name}")
        if name not in {"provider_id"} and not value:
            raise TaskStoreError(f"invalid_usage_label:{name}")
        if not safe_label.fullmatch(value) or "://" in value:
            raise TaskStoreError(f"invalid_usage_label:{name}")
    if status not in {"OBSERVED", "PARTIAL", "UNKNOWN"}:
        raise TaskStoreError("invalid_usage_status")
    metrics = {
        "input_units": input_units,
        "output_units": output_units,
        "reasoning_units": reasoning_units,
        "cache_read_units": cache_read_units,
        "cache_write_units": cache_write_units,
        "cost_micro_units": cost_micro_units,
    }
    if status == "OBSERVED":
        for name, value in metrics.items():
            if name == "cost_micro_units":
                if value is not None and (type(value) is not int or value < 0):
                    raise TaskStoreError(f"invalid_usage_metric:{name}")
            elif type(value) is not int or value < 0:
                raise TaskStoreError(f"invalid_usage_metric:{name}")
    elif status == "PARTIAL":
        if not any(value is not None for value in metrics.values()):
            raise TaskStoreError("partial_usage_requires_measurement")
        for name, value in metrics.items():
            if value is not None and (type(value) is not int or value < 0):
                raise TaskStoreError(f"invalid_usage_metric:{name}")
    elif any(value is not None for value in metrics.values()):
        raise TaskStoreError("unknown_usage_must_not_carry_numeric_zero")

    digest_payload = {**labels, "status": status, **metrics}
    return hashlib.sha256(
        json_dumps_stable(digest_payload).encode("utf-8")
    ).hexdigest()


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

def memory_task_workspace_root(db_path: Any) -> str | None:
    """A temp workspace root for an in-memory store, or None for a file-backed one.

    An in-memory or unnamed store has no directory of its own. Resolving it against
    the working directory would create ``task_workspaces`` inside whatever checkout a
    test or host check runs in, such as a frozen review worktree. File-backed stores
    return None so each caller keeps its existing path normalization unchanged.
    """
    import os
    import tempfile
    path = str(db_path or "")
    if not path or path == ":memory:" or path.startswith("file::memory:"):
        return os.path.join(tempfile.gettempdir(), f"nerelan-memory-task-workspaces-{os.getpid()}")
    return None


class TaskStoreError(Exception):
    """Raised on store-level failures (schema, integrity, invalid transitions)."""


class DuplicateTaskError(TaskStoreError):
    """Raised when an idempotency key collides with a different task request."""


class InvalidTransitionError(TaskStoreError):
    """Raised when a requested status transition is not allowed."""


class _LockedCursor:
    """A cursor whose every SQLite step holds the owning store's lock.

    ``fetch*`` steps the statement too, so it needs the lock as much as
    ``execute`` does: ``sqlite3`` releases the GIL inside ``sqlite3_step``.
    """

    __slots__ = ("_cursor", "_lock")

    def __init__(self, cursor: sqlite3.Cursor, lock: RLock) -> None:
        self._cursor = cursor
        self._lock = lock

    def execute(self, *args: Any, **kwargs: Any) -> "_LockedCursor":
        with self._lock:
            self._cursor.execute(*args, **kwargs)
        return self

    def executemany(self, *args: Any, **kwargs: Any) -> "_LockedCursor":
        with self._lock:
            self._cursor.executemany(*args, **kwargs)
        return self

    def executescript(self, *args: Any, **kwargs: Any) -> "_LockedCursor":
        with self._lock:
            self._cursor.executescript(*args, **kwargs)
        return self

    def fetchone(self) -> Any:
        with self._lock:
            return self._cursor.fetchone()

    def fetchmany(self, *args: Any, **kwargs: Any) -> list[Any]:
        with self._lock:
            return self._cursor.fetchmany(*args, **kwargs)

    def fetchall(self) -> list[Any]:
        with self._lock:
            return self._cursor.fetchall()

    def close(self) -> None:
        with self._lock:
            self._cursor.close()

    def __iter__(self):
        while True:
            with self._lock:
                row = self._cursor.fetchone()
            if row is None:
                return
            yield row

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


class _LockedConnection:
    """The one shared TaskStore connection, serialized by the store's lock.

    The connection is opened with ``check_same_thread=False`` and is reached
    from HTTP handlers, dispatchers and executor threads, many of them through
    ``store._conn`` directly rather than a locked store method. ``sqlite3``
    is not safe for concurrent use of one connection: unserialized use
    returned rows with swapped/NULL values in a stress test and crashed the
    host natively in ``_json.scanstring_unicode`` (#1528). Taking the store's
    re-entrant lock here covers every caller, including future ones.
    """

    __slots__ = ("_raw", "_lock")

    def __init__(self, raw: sqlite3.Connection, lock: RLock) -> None:
        object.__setattr__(self, "_raw", raw)
        object.__setattr__(self, "_lock", lock)

    def execute(self, *args: Any, **kwargs: Any) -> _LockedCursor:
        with self._lock:
            return _LockedCursor(self._raw.execute(*args, **kwargs), self._lock)

    def executemany(self, *args: Any, **kwargs: Any) -> _LockedCursor:
        with self._lock:
            return _LockedCursor(self._raw.executemany(*args, **kwargs), self._lock)

    def executescript(self, *args: Any, **kwargs: Any) -> _LockedCursor:
        with self._lock:
            return _LockedCursor(self._raw.executescript(*args, **kwargs), self._lock)

    def cursor(self, *args: Any, **kwargs: Any) -> _LockedCursor:
        with self._lock:
            return _LockedCursor(self._raw.cursor(*args, **kwargs), self._lock)

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._raw, name)
        if not callable(attribute):
            return attribute
        lock = self._lock

        def locked(*args: Any, **kwargs: Any) -> Any:
            with lock:
                return attribute(*args, **kwargs)

        return locked

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._raw, name, value)

    def __enter__(self) -> "_LockedConnection":
        self._lock.acquire()
        try:
            self._raw.__enter__()
        except BaseException:
            self._lock.release()
            raise
        return self

    def __exit__(self, *exc: Any) -> Any:
        try:
            return self._raw.__exit__(*exc)
        finally:
            self._lock.release()


def _with_store_lock(method):
    """Serialize one shared SQLite connection without covering executors.

    Durable helpers are private entry points called directly by
    ``DurableExecutionService``. They must obey the same TaskStore-owned
    connection boundary as public methods. The lock is re-entrant because
    fenced helpers intentionally call other locked store methods after their
    transaction commits.
    """

    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return locked


def _row_to_task(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    event_limit: int | None = None,
) -> Task:
    if event_limit is None:
        event_rows = conn.execute(
            "SELECT id, task_id, type, timestamp, title, description, raw_log, "
            "metadata FROM task_events WHERE task_id = ? ORDER BY seq ASC",
            (row["id"],),
        ).fetchall()
        event_count = len(event_rows)
    else:
        bounded_event_limit = int(event_limit)
        if bounded_event_limit == 0:
            # Control-plane outcomes only need the task scalar fields and the
            # exact count.  In particular, do not materialize any event row.
            event_rows = []
        else:
            bounded_event_limit = max(1, bounded_event_limit)
            event_rows = conn.execute(
                "SELECT id, task_id, type, timestamp, title, description, raw_log, "
                "metadata FROM task_events WHERE task_id = ? ORDER BY seq DESC LIMIT ?",
                (row["id"], bounded_event_limit),
            ).fetchall()
            event_rows.reverse()
        count_row = conn.execute(
            "SELECT COUNT(*) AS c FROM task_events WHERE task_id = ?",
            (row["id"],),
        ).fetchone()
        event_count = int(count_row["c"])
    events = [dict(event_row) for event_row in event_rows]
    changed_files = [dict(r) for r in conn.execute(
        "SELECT path, status, additions, deletions, diff_digest FROM task_changed_files "
        "WHERE task_id = ? ORDER BY seq ASC",
        (row["id"],),
    )]
    evidence = [dict(r) for r in conn.execute(
        "SELECT id, category, label, value, status, detail, raw_json_digest FROM "
        "task_evidence WHERE task_id = ? ORDER BY seq ASC",
        (row["id"],),
    )]
    return Task(
        id=row["id"],
        title=row["title"],
        repository=row["repository"],
        status=row["status"],
        executor_kind=row["executor_kind"],
        execution_id=row["execution_id"],
        model_profile_ref=row["model_profile_ref"],
        binding_ref=row["binding_ref"],
        permission_profile=row["permission_profile"],
        policy_ref=row["policy_ref"],
        workspace=row["workspace"],
        branch=row["branch"],
        orchestration_mode=row["orchestration_mode"] or "single",
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        failure_classification=row["failure_classification"] or "",
        failure_detail=row["failure_detail"] or "",
        failure_reset_at=row["failure_reset_at"] or "",
        failure_at=row["failure_at"] or "",
        validation_command_id=row["validation_command_id"] or "",
        validation_exit_code=row["validation_exit_code"],
        validation_output_digest=row["validation_output_digest"] or "",
        idempotency_key=row["idempotency_key"] or "",
        changed_files=changed_files,
        evidence_refs=evidence,
        events=events,
        event_count=event_count,
    )


class TaskStore:
    """Append-only, server-owned task state in SQLite."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self._path = db_path
        raw = sqlite3.connect(
            db_path if db_path != ":memory:" else "",
            uri=(db_path == ":memory:"),
            isolation_level=None,
            check_same_thread=False,
        )
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA journal_mode=WAL")
        self._lock = RLock()
        # Only the coordinator that owns this live local execution can signal it.
        self._desktop_stops: dict[str, Event] = {}
        self._conn = _LockedConnection(raw, self._lock)
        self._init_schema()

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                repository TEXT NOT NULL,
                status TEXT NOT NULL,
                executor_kind TEXT NOT NULL,
                execution_id TEXT NOT NULL,
                model_profile_ref TEXT NOT NULL,
                binding_ref TEXT NOT NULL DEFAULT '',
                permission_profile TEXT NOT NULL,
                policy_ref TEXT NOT NULL,
                workspace TEXT NOT NULL,
                branch TEXT NOT NULL,
                orchestration_mode TEXT NOT NULL DEFAULT 'single',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                failure_classification TEXT NOT NULL,
                failure_detail TEXT NOT NULL,
                validation_command_id TEXT NOT NULL,
                validation_exit_code INTEGER,
                validation_output_digest TEXT NOT NULL,
                idempotency_key TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS idempotency_keys (
                key TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                title TEXT NOT NULL,
                repository TEXT NOT NULL,
                executor_kind TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_events (
                id TEXT NOT NULL,
                task_id TEXT NOT NULL REFERENCES tasks(id),
                type TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                raw_log TEXT NOT NULL,
                metadata TEXT NOT NULL,
                seq INTEGER PRIMARY KEY AUTOINCREMENT
            );
            CREATE TABLE IF NOT EXISTS task_changed_files (
                task_id TEXT NOT NULL REFERENCES tasks(id),
                path TEXT NOT NULL,
                status TEXT NOT NULL,
                additions INTEGER NOT NULL,
                deletions INTEGER NOT NULL,
                diff_digest TEXT NOT NULL,
                seq INTEGER PRIMARY KEY AUTOINCREMENT
            );
            CREATE TABLE IF NOT EXISTS task_evidence (
                id TEXT NOT NULL,
                task_id TEXT NOT NULL REFERENCES tasks(id),
                category TEXT NOT NULL,
                label TEXT NOT NULL,
                value TEXT NOT NULL,
                status TEXT NOT NULL,
                detail TEXT NOT NULL,
                raw_json_digest TEXT NOT NULL,
                seq INTEGER PRIMARY KEY AUTOINCREMENT
            );
            CREATE TABLE IF NOT EXISTS task_usage_observations (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id),
                window_id TEXT NOT NULL DEFAULT '',
                claim_epoch INTEGER NOT NULL DEFAULT 0,
                execution_id TEXT NOT NULL,
                role TEXT NOT NULL,
                model_id TEXT NOT NULL,
                provider_id TEXT NOT NULL,
                source_kind TEXT NOT NULL,
                source_id TEXT NOT NULL,
                status TEXT NOT NULL,
                input_units INTEGER,
                output_units INTEGER,
                reasoning_units INTEGER,
                cache_read_units INTEGER,
                cache_write_units INTEGER,
                cost_micro_units INTEGER,
                payload_digest TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_task_usage_task
                ON task_usage_observations(task_id, created_at, id);
            CREATE INDEX IF NOT EXISTS idx_task_usage_window
                ON task_usage_observations(window_id, task_id, claim_epoch);
            CREATE TABLE IF NOT EXISTS durable_runs (
                run_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id),
                execution_id TEXT NOT NULL,
                execution_authority_sha TEXT NOT NULL DEFAULT '',
                planning_sha TEXT NOT NULL DEFAULT '',
                repository_base_sha TEXT NOT NULL DEFAULT '',
                worktree_path TEXT NOT NULL,
                worktree_head_sha TEXT NOT NULL DEFAULT '',
                worktree_prepared_at TEXT NOT NULL DEFAULT '',
                current_role TEXT NOT NULL DEFAULT '',
                role_attempt INTEGER NOT NULL DEFAULT 1,
                accepted_checkpoint TEXT NOT NULL DEFAULT '',
                planner_handoff_digest TEXT NOT NULL DEFAULT '',
                coder_product_diff_digest TEXT NOT NULL DEFAULT '',
                reviewer_handoff_digest TEXT NOT NULL DEFAULT '',
                partial_coder_diff_digest TEXT NOT NULL DEFAULT '',
                validation_command_id TEXT NOT NULL DEFAULT '',
                validation_exit_code INTEGER,
                validation_output_digest TEXT NOT NULL DEFAULT '',
                lease_owner TEXT NOT NULL DEFAULT '',
                lease_epoch INTEGER NOT NULL DEFAULT 0,
                heartbeat_at_ms INTEGER NOT NULL DEFAULT 0,
                lease_expiry_ms INTEGER NOT NULL DEFAULT 0,
                checkpoint_db_path TEXT NOT NULL DEFAULT '',
                recovery_classification TEXT NOT NULL DEFAULT 'normal',
                interrupted_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS quota_live_signals (
                run_id TEXT NOT NULL REFERENCES durable_runs(run_id),
                epoch INTEGER NOT NULL, attempt TEXT NOT NULL, account_ref TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY (run_id, epoch, attempt, account_ref)
            );
            CREATE TABLE IF NOT EXISTS quota_partial_checkpoints (
                checkpoint_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL REFERENCES durable_runs(run_id),
                request_epoch INTEGER NOT NULL,
                state TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS durable_checkpoint_history (
                checkpoint_id TEXT NOT NULL,
                run_id TEXT NOT NULL REFERENCES durable_runs(run_id),
                checkpoint_name TEXT NOT NULL,
                artifact_digest TEXT NOT NULL,
                role_attempt INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                seq INTEGER PRIMARY KEY AUTOINCREMENT
            );
            CREATE TABLE IF NOT EXISTS durable_external_operations (
                operation_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL REFERENCES durable_runs(run_id),
                task_id TEXT NOT NULL REFERENCES tasks(id),
                operation_key TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                request_digest TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'PENDING',
                external_operation_id TEXT NOT NULL DEFAULT '',
                result_state TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        task_columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(tasks)")
        }
        for column in ("failure_reset_at", "failure_at"):
            if column not in task_columns:
                self._conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        if "binding_ref" not in task_columns:
            self._conn.execute(
                "ALTER TABLE tasks ADD COLUMN binding_ref TEXT NOT NULL DEFAULT ''"
            )
        if "orchestration_mode" not in task_columns:
            self._conn.execute(
                "ALTER TABLE tasks ADD COLUMN orchestration_mode TEXT NOT NULL DEFAULT 'single'"
            )
        # Per-binding hold reads (limit-hit #1553, liveness #1596) and the recent-attempt
        # scan stay index range reads as run history grows.
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_binding_updated ON tasks(binding_ref, updated_at)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_updated ON tasks(updated_at)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_evidence_task ON task_evidence(task_id)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_changed_files_task ON task_changed_files(task_id)")

        # Keep run-detail polling and the fenced journal lookup bounded. These
        # indexes do not change uniqueness, prior receipts, or checkpoint states.
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_external_operations_idempotency_key "
            "ON durable_external_operations(idempotency_key)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_quota_partial_run_state "
            "ON quota_partial_checkpoints(run_id, state)")

        # Backfill run_id + task_id for any pre-existing external ops rows.
        _ext_cols = {
            row["name"] for row in self._conn.execute(
                "PRAGMA table_info(durable_external_operations)"
            )
        }
        if "run_id" not in _ext_cols:
            self._conn.execute(
                "ALTER TABLE durable_external_operations "
                "ADD COLUMN run_id TEXT NOT NULL DEFAULT ''"
            )
        if "task_id" not in _ext_cols:
            self._conn.execute(
                "ALTER TABLE durable_external_operations "
                "ADD COLUMN task_id TEXT NOT NULL DEFAULT ''"
            )

        run_columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(durable_runs)")
        }
        for col, dtype in [
            ("execution_authority_sha", "TEXT NOT NULL DEFAULT ''"),
            ("planning_sha", "TEXT NOT NULL DEFAULT ''"),
            ("worktree_head_sha", "TEXT NOT NULL DEFAULT ''"),
            ("worktree_prepared_at", "TEXT NOT NULL DEFAULT ''"),
            ("partial_coder_diff_digest", "TEXT NOT NULL DEFAULT ''"),
            ("checkpoint_db_path", "TEXT NOT NULL DEFAULT ''"),
        ]:
            if col not in run_columns:
                self._conn.execute(f"ALTER TABLE durable_runs ADD COLUMN {col} {dtype}")

        self._migrate_durable_runs_unique()

    def _migrate_durable_runs_unique(self) -> None:
        """Enforce SQLite-level one durable run per Task.

        Historical DBs may contain duplicate durable_runs rows for a single
        task from pre-v5 application-level race conditions. We DO NOT silently
        keep newest, delete old rows, or repair. If duplicates exist, fail
        closed with an explicit store/schema error.

        On a clean schema, a UNIQUE INDEX on durable_runs(task_id) is created
        so every future acquisition path is schema-enforced.
        """
        try:
            dup = self._conn.execute(
                "SELECT task_id, COUNT(*) AS c FROM durable_runs "
                "GROUP BY task_id HAVING c > 1 LIMIT 1"
            ).fetchone()
        except sqlite3.OperationalError:
            return
        if dup is not None:
            raise TaskStoreError(
                f"durable_run_task_uniqueness_violation:"
                f"task_id={dup['task_id']}:run_count={dup['c']}:"
                "historical_duplicate_runs_not_repaired_fail_closed"
            )
        try:
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "idx_durable_runs_task_id ON durable_runs(task_id)"
            )
        except sqlite3.OperationalError as exc:
            raise TaskStoreError(
                f"durable_run_unique_index_migration_failed:{exc}"
            ) from exc

    @property
    def db_path(self) -> str:
        return self._path

    # ------------------------------------------------------------------
    # Task CRUD
    # ------------------------------------------------------------------

    def create_task(
        self,
        *,
        title: str,
        repository: str = "dddd2024/reverse-agent",
        executor_kind: str = "deterministic_fixture",
        model_profile_ref: str = "",
        binding_ref: str = "",
        permission_profile: str = "ASK_FOR_APPROVAL",
        policy_ref: str = "",
        workspace: str = "",
        branch: str = "",
        idempotency_key: str = "",
        orchestration_mode: str = "single",
    ) -> Task:
        with self._lock:
            return self._create_task_impl(
                title=title,
                repository=repository,
                executor_kind=executor_kind,
                model_profile_ref=model_profile_ref,
                binding_ref=binding_ref,
                permission_profile=permission_profile,
                policy_ref=policy_ref,
                workspace=workspace,
                branch=branch,
                idempotency_key=idempotency_key,
                orchestration_mode=orchestration_mode,
            )

    def _create_task_impl(
        self,
        *,
        title: str,
        repository: str,
        executor_kind: str,
        model_profile_ref: str,
        binding_ref: str,
        permission_profile: str,
        policy_ref: str,
        workspace: str,
        branch: str,
        idempotency_key: str,
        orchestration_mode: str = "single",
    ) -> Task:
        if orchestration_mode not in ("single", "sequential_team"):
            raise TaskStoreError(f"unsupported_orchestration_mode:{orchestration_mode}")
        if orchestration_mode == "sequential_team" and executor_kind != "opencode":
            raise TaskStoreError(
                "sequential_team_requires_opencode_executor"
            )
        if binding_ref and executor_kind not in {"opencode", "codex", "claude_code"}:
            raise TaskStoreError("binding_ref_requires_opencode_executor")
        if executor_kind in {"codex", "claude_code"} and (not binding_ref or model_profile_ref):
            raise TaskStoreError(f"{executor_kind}_requires_binding_without_legacy_profile")
        if idempotency_key:
            existing = self._conn.execute(
                "SELECT keys_table.task_id, keys_table.title, keys_table.repository, "
                "keys_table.executor_kind, tasks.binding_ref, tasks.orchestration_mode "
                "FROM idempotency_keys "
                "AS keys_table JOIN tasks ON tasks.id = keys_table.task_id "
                "WHERE keys_table.key = ? LIMIT 1",
                (idempotency_key,),
            ).fetchone()
            if existing:
                if (
                    existing["title"] == title
                    and existing["repository"] == repository
                    and existing["executor_kind"] == executor_kind
                    and existing["binding_ref"] == binding_ref
                    and existing["orchestration_mode"] == orchestration_mode
                ):
                    return self.get_task(existing["task_id"])
                raise DuplicateTaskError(
                    f"idempotency_key_reused_with_different_request:{idempotency_key}"
                )

        now = _utc_now()
        now_ms = _utc_now_ms()
        task_id = f"task-{now_ms}-{_short_uuid()}"
        execution_id = f"exec-{task_id}"
        self._conn.execute(
            """
            INSERT INTO tasks (
                id, title, repository, status, executor_kind, execution_id,
                model_profile_ref, binding_ref, permission_profile, policy_ref, workspace,
                branch, orchestration_mode, created_at, updated_at, failure_classification,
                failure_detail, validation_command_id, validation_exit_code,
                validation_output_digest, idempotency_key
            ) VALUES (?, ?, ?, 'QUEUED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', '', NULL, '', ?)
            """,
            (
                task_id,
                title,
                repository,
                executor_kind,
                execution_id,
                model_profile_ref,
                binding_ref,
                permission_profile,
                policy_ref,
                workspace,
                branch,
                orchestration_mode,
                now,
                now,
                idempotency_key,
            ),
        )
        if idempotency_key:
            self._conn.execute(
                "INSERT INTO idempotency_keys "
                "(key, task_id, title, repository, executor_kind, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    idempotency_key,
                    task_id,
                    title,
                    repository,
                    executor_kind,
                    now,
                ),
            )

        self._append_event(
            task_id=task_id,
            event_type="DISCOVERED",
            title="Task queued",
            description=f"Task created for {repository}",
            metadata={"executor_kind": executor_kind, "status": "QUEUED"},
        )
        return _row_to_task(self._conn, self._conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,),
        ).fetchone())

    def create_task_and_execute(
        self,
        *,
        create_kwargs: dict[str, Any],
        executor_runner: Any,
    ) -> tuple[Task, Any]:
        task = self.create_task(**create_kwargs)
        self.transition_to(task.id, "PREPARING_WORKSPACE")
        self.transition_to(task.id, "RUNNING_FIXTURE")
        self.add_event(
            task.id,
            event_type="EXECUTOR_RUNNING",
            title="Executor running",
            description=f"Executor {task.executor_kind} started",
            metadata={"executor_kind": task.executor_kind},
        )
        result = executor_runner(task.id, self)
        self.add_event(
            task.id,
            event_type="EXECUTOR_FINISHED",
            title="Executor finished",
            description="Executor completed",
            metadata={
                "success": bool(result.get("success")) if isinstance(result, dict) else False,
            },
        )
        return task, result

    def get_task(self, task_id: str, *, event_limit: int | None = None) -> Task:
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT * FROM tasks WHERE id = ?", (task_id,),
                ).fetchone()
            except sqlite3.ProgrammingError as exc:
                raise TaskStoreError(f"task_lookup_error:{task_id}") from exc
            if row is None:
                raise TaskStoreError(f"task_not_found:{task_id}")
            return _row_to_task(self._conn, row, event_limit=event_limit)

    def list_tasks(
        self,
        limit: int = 100,
        offset: int = 0,
        *,
        event_limit: int | None = None,
    ) -> list[Task]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            return [
                _row_to_task(self._conn, row, event_limit=event_limit)
                for row in rows
            ]

    def list_tasks_page(
        self, *, limit: int = 100, cursor: str | None = None,
        event_limit: int | None = None,
    ) -> tuple[list[Task], int, str | None]:
        bounded = page_limit(limit)
        after = decode_cursor(cursor, "runs")
        with self._lock:
            where = " WHERE (created_at, id) < (?, ?)" if after else ""
            params = (*after, bounded + 1) if after else (bounded + 1,)
            rows = self._conn.execute(
                "SELECT * FROM tasks" + where + " ORDER BY created_at DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
            visible = rows[:bounded]
            next_cursor = (
                encode_cursor("runs", visible[-1]["created_at"], visible[-1]["id"])
                if len(rows) > bounded else None
            )
            return (
                [_row_to_task(self._conn, row, event_limit=event_limit) for row in visible],
                self.count_tasks(), next_cursor,
            )

    def count_tasks(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()
            return int(row["c"])

    def find_by_idempotency_key(self, key: str) -> Task | None:
        with self._lock:
            if not key:
                return None
            row = self._conn.execute(
                "SELECT ik.task_id FROM idempotency_keys ik "
                "WHERE ik.key = ? LIMIT 1",
                (key,),
            ).fetchone()
            if row is None:
                return None
            return self.get_task(row["task_id"])

    # ------------------------------------------------------------------
    # State transitions
    # ------------------------------------------------------------------

    def set_state(self, task_id: str, status: str) -> Task:
        with self._lock:
            if status not in TASK_STATUS_ORDER:
                raise TaskStoreError(f"invalid_status:{status}")
            self._update_task_fields(task_id, {"status": status})
            return self.get_task(task_id)

    def transition_to(self, task_id: str, status: str) -> Task:
        with self._lock:
            if status not in TASK_STATUS_ORDER:
                raise TaskStoreError(f"invalid_status:{status}")
            current = self.get_task(task_id)
            if current.status == status:
                return current
            allowed = TRANSITION_RULES.get(current.status, ())
            if status not in allowed:
                raise InvalidTransitionError(
                    f"invalid_transition:{current.status}->{status} "
                    f"allowed={allowed}"
                )
            if current.status in TERMINAL_STATUSES:
                raise InvalidTransitionError(
                    f"terminal_status:{current.status}"
                )
            self._update_task_fields(task_id, {"status": status})
            return self.get_task(task_id)

    def queue_cancel_capability(self, task_id: str) -> dict[str, str]:
        """Return an advisory, bounded queue-cancellation descriptor.

        This read never reconciles or mutates claims, leases, reservations,
        durable runs, or publication records.  The POST operation repeats the
        same checks under ``BEGIN IMMEDIATE`` before it changes task truth.
        """

        with self._lock:
            row = self._conn.execute(
                "SELECT id, status FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise TaskStoreError(f"task_not_found:{task_id}")
            reason = self._queue_cancel_reason_locked(row["id"], str(row["status"]))
            if reason == "QUEUED_UNCLAIMED":
                availability = "AVAILABLE"
            elif reason == "ALREADY_CANCELLED":
                availability = "ALREADY_APPLIED"
            else:
                availability = "UNAVAILABLE"
            return {
                "action": "CANCEL",
                "scope": "QUEUE_ONLY",
                "availability": availability,
                "reason_code": reason,
            }

    def cancel_queued_task(
        self, task_id: str, *, scope_check: Callable[[], bool] | None = None,
        operation_id: str = "",
    ) -> QueueCancelOutcome:
        """Atomically cancel only a never-claimed queued task.

        A trusted caller may provide a read-only scope check against the same
        store. It runs inside SQLite's writer transaction, so a different
        connection cannot change Goal ownership after validation. An optional
        operation ID correlates the committed event with the caller's intent.

        All execution-history checks, the conditional status update, and the
        fixed semantic event share one SQLite ``BEGIN IMMEDIATE`` transaction.
        No claim, lease, reservation, publication, or worker state is cleaned
        up by this operation.
        """

        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                row = cur.execute(
                    "SELECT status FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                if row is None:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(f"task_not_found:{task_id}")
                status = str(row["status"])
                reason = ("GOAL_SCOPE_CHANGED" if scope_check is not None and not scope_check()
                          else self._queue_cancel_reason_locked(task_id, status))
                if reason == "ALREADY_CANCELLED":
                    cur.execute("COMMIT")
                    return QueueCancelOutcome(
                        status="ALREADY_APPLIED",
                        reason_code=reason,
                        task=self.get_task(task_id, event_limit=0),
                    )
                if reason != "QUEUED_UNCLAIMED":
                    cur.execute("COMMIT")
                    return QueueCancelOutcome(
                        status="UNAVAILABLE",
                        reason_code=reason,
                        task=self.get_task(task_id, event_limit=0),
                    )

                now = _utc_now()
                changed = cur.execute(
                    "UPDATE tasks SET status = 'CANCELLED', updated_at = ? "
                    "WHERE id = ? AND status = 'QUEUED'",
                    (now, task_id),
                )
                if changed.rowcount != 1:
                    # A concurrent writer won after the snapshot.  Re-read
                    # inside the same write boundary and report only the
                    # bounded outcome; never claim that cancellation won.
                    latest = cur.execute(
                        "SELECT status FROM tasks WHERE id = ?", (task_id,)
                    ).fetchone()
                    latest_status = str(latest["status"]) if latest else ""
                    cur.execute("ROLLBACK")
                    if latest_status == "CANCELLED":
                        return QueueCancelOutcome(
                            status="ALREADY_APPLIED",
                            reason_code="ALREADY_CANCELLED",
                            task=self.get_task(task_id, event_limit=0),
                        )
                    return QueueCancelOutcome(
                        status="UNAVAILABLE",
                        reason_code=(
                            "STATUS_NOT_CANCELLABLE"
                            if latest_status
                            else "EXECUTION_HISTORY_PRESENT"
                        ),
                        task=self.get_task(task_id, event_limit=0),
                    )

                self._append_event(
                    task_id=task_id,
                    event_type="QUEUE_CANCELLED",
                    title="Queued task cancelled",
                    description="Queued task cancellation completed",
                    raw_log="",
                    metadata={"operation_id": operation_id} if operation_id else {},
                )
                cur.execute("COMMIT")
                return QueueCancelOutcome(
                    status="APPLIED",
                    reason_code="QUEUED_UNCLAIMED",
                    task=self.get_task(task_id, event_limit=0),
                )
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
                raise TaskStoreError("queue_cancel_failed") from exc

    def _queue_cancel_reason_locked(self, task_id: str, status: str) -> str:
        if status == "CANCELLED":
            return "ALREADY_CANCELLED"
        if status != "QUEUED":
            return "STATUS_NOT_CANCELLABLE"
        if self._has_execution_history_locked(task_id):
            return "EXECUTION_HISTORY_PRESENT"
        return "QUEUED_UNCLAIMED"

    def _has_execution_history_locked(self, task_id: str) -> bool:
        for table in (
            "platform_coordinator_claims",
            "durable_runs",
            "platform_budget_reservations",
            "platform_publications",
        ):
            exists = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            if exists is None:
                continue
            if self._conn.execute(
                f"SELECT 1 FROM {table} WHERE task_id = ? LIMIT 1",
                (task_id,),
            ).fetchone() is not None:
                return True
        return False

    def block_model_selection(self, task_id: str, *, decision: Mapping[str, Any]) -> Task:
        """A settled or undispatched task with no admissible model is BLOCKED."""
        with self._lock:
            task = self.get_task(task_id)
            if task.status not in {"DISCOVERED", "QUEUED", "FAILED"}:
                raise TaskStoreError("model_selection_task_not_settled")
            reason = str(decision.get("reason", "no_runnable_model"))
            self._update_task_fields(task_id, {"status": "BLOCKED", "failure_classification": reason,
                                               "failure_detail": json.dumps(dict(decision))})
            self._append_event(task_id=task_id, event_type="MODEL_SELECTION_FAILED", title="Model selection blocked",
                               description=reason, metadata=dict(decision))
        return self.get_task(task_id)

    def block_refused_task(self, task_id: str, *, refusals: list[str], decision: Mapping[str, Any] | None = None) -> Task:
        """Finish routing a settled refusal without turning it into a skill failure."""
        with self._lock:
            task = self.get_task(task_id)
            if task.status != "FAILED" or task.failure_classification != "MODEL_REFUSED":
                raise TaskStoreError("refusal_task_not_settled")
            return self.block_model_selection(task_id, decision={**dict(decision or {}),
                "reason": "no_willing_model", "refusals": list(refusals)})

    def classify_failure(
        self,
        task_id: str,
        *,
        classification: str,
        detail: str = "",
        failure_reset_at: str = "",
    ) -> Task:
        with self._lock:
            task = self.get_task(task_id)
            if task.status in TERMINAL_STATUSES:
                raise TaskStoreError(f"terminal_status:{task.status}")
            self._update_task_fields(
                task_id,
                {
                    "failure_classification": classification,
                    "failure_detail": detail,
                    "failure_reset_at": failure_reset_at[:128],
                    "failure_at": _utc_now(),
                },
            )
            target = "BLOCKED" if classification == "blocked" else "FAILED"
            if task.status != target:
                self._update_task_fields(task_id, {"status": target})
            self._append_event(
                task_id=task_id,
            event_type="EXECUTOR_FINISHED",
            title="Executor failed",
            description=f"failure_classification={classification}",
            metadata={"failure_classification": classification, "detail": detail},
        )
        return self.get_task(task_id)

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def add_event(
        self,
        task_id: str,
        *,
        event_type: str,
        title: str,
        description: str = "",
        raw_log: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> TaskEvent:
        with self._lock:
            self.get_task(task_id)
            return self._append_event(
                task_id=task_id,
                event_type=event_type,
                title=title,
                description=description,
                raw_log=raw_log,
                metadata=metadata,
            )

    def _handle_server_progress(
        self,
        task_id: str,
        event: Mapping[str, Any],
        *,
        lease: tuple[str, str, int] | None = None,
        role_scope: tuple[str, int, str] | None = None,
    ) -> bool:
        """Handle an optional stream breadcrumb without occupying the normal store lock."""
        if event.get("type") != "EXECUTOR_PROGRESS":
            return False
        metadata = event.get("metadata")
        if (not isinstance(metadata, Mapping) or metadata.get("transport_kind") != "server"
                or metadata.get("progress_kind") != "stream"):
            return False
        observed_at = event.get("observed_at")
        if not isinstance(observed_at, str) or not observed_at:
            return True

        # Store only the existing envelope and the optional attested phase.
        # Unfenced callers can still record a generic progress breadcrumb.
        retained = {key: metadata[key] for key in (
            "executor_kind", "transport_kind", "execution_id", "role", "progress_kind", "stream_event",
        ) if key in metadata}
        phase = server_tool_phase(metadata) if lease is not None and role_scope is not None else ""

        def persist(connection: Any) -> None:
            cur = connection.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                execution_id = retained.get("execution_id")
                if lease is not None:
                    run = self._fenced_validate_lease(cur, *lease)
                    current_scope = (run["current_role"], run["role_attempt"], run["accepted_checkpoint"])
                    if run["task_id"] != task_id or run["execution_id"] != execution_id or current_scope != role_scope:
                        raise TaskStoreError("executor_progress_identity_mismatch")
                task = cur.execute("SELECT execution_id, status FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if (task is not None and task["execution_id"] == execution_id
                        and task["status"] not in TERMINAL_STATUSES | {"INTERRUPTED"}):
                    observation = retained
                    if phase:
                        # The existing owner/epoch fence permits late writes
                        # before takeover. Only tool evidence also needs a
                        # live lease; don't change generic diagnostic writes.
                        expiry = cur.execute(
                            "SELECT lease_expiry_ms FROM durable_runs WHERE run_id=?", (lease[0],),
                        ).fetchone()[0]
                        if expiry > int(time.time() * 1000):
                            observation = {**retained, "tool_phase": phase,
                                           "tool_observation_id": metadata["tool_observation_id"]}
                    self._insert_task_event(
                        cur, task_id=task_id, event_type="EXECUTOR_PROGRESS",
                        title=event["title"], description=event["description"], metadata=observation,
                        observed_at=observed_at,
                    )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

        if self._path == ":memory:":
            if self._lock.acquire(blocking=False):
                try:
                    persist(self._conn)
                finally:
                    self._lock.release()
        else:
            # Zero SQLite busy timeout: a conflicting writer wins and this breadcrumb is dropped.
            uri = Path(self._path).resolve().as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None)) as connection:
                connection.row_factory = sqlite3.Row
                persist(connection)
        return True

    def latest_events(self, task_id: str, *, limit: int = 1,
                      types: tuple[str, ...] = ()) -> list[dict[str, Any]]:
        """Newest public events first, without the bulk per-action evidence rows.

        One indexed query, so a polled goal response never loads a task's
        whole event history.
        """
        sql = ("SELECT type, title, description, timestamp FROM task_events "
               "WHERE task_id = ? AND title != 'Executor action evidence'")
        params: list[Any] = [task_id]
        if types:
            sql += " AND type IN (%s)" % ",".join("?" for _ in types)
            params.extend(types)
        sql += " ORDER BY seq DESC LIMIT ?"
        params.append(max(1, min(int(limit), 50)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [{"type": row[0], "title": row[1], "description": (row[2] or "")[:400],
                 "timestamp": row[3]} for row in rows]

    def public_events(self, task_id: str, *, limit: int = 200) -> tuple[list[dict[str, Any]], int]:
        """Newest public events in time order, and how many public events exist.

        Excludes the per-action evidence rows and never returns raw_log.
        """
        bounded = max(1, min(int(limit), 500))
        where = "task_id = ? AND title != 'Executor action evidence'"
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, task_id, type, timestamp, title, description, metadata FROM task_events "
                f"WHERE {where} ORDER BY seq DESC LIMIT ?", (task_id, bounded)).fetchall()
            total = self._conn.execute(f"SELECT COUNT(*) FROM task_events WHERE {where}", (task_id,)).fetchone()[0]
        events = [dict(zip(("id", "task_id", "type", "timestamp", "title", "description", "metadata"), row))
                  for row in reversed(rows)]
        return events, int(total)

    def agent_record(self, task_id: str, *, narration_limit: int = 20) -> dict[str, Any]:
        """What the agent said and how many tools it used, from its exit evidence.

        Runs before live progress existed only kept per-action evidence rows:
        their ``text`` rows hold the agent's own (already redacted) sentences,
        and the final ``OpenCode response`` holds its summary.
        """
        evidence = "title = 'Executor action evidence' AND task_id = ?"
        with self._lock:
            text_rows = self._conn.execute(
                f"SELECT timestamp, metadata FROM task_events WHERE {evidence} "
                "AND metadata LIKE '%\"evidence_label\":\"text\"%' ORDER BY seq LIMIT ?",
                (task_id, max(1, min(int(narration_limit), 50)))).fetchall()
            tools = self._conn.execute(
                f"SELECT COUNT(*) FROM task_events WHERE {evidence} "
                "AND metadata LIKE '%\"evidence_label\":\"tool_use\"%'", (task_id,)).fetchone()[0]
            final = self._conn.execute(
                "SELECT metadata FROM task_events WHERE task_id = ? AND type = 'EXECUTOR_COMPLETED' "
                "ORDER BY seq DESC LIMIT 1", (task_id,)).fetchone()
        narration = []
        for timestamp, raw in text_rows:
            try:
                value = json.loads(raw or "{}").get("evidence_value")
            except ValueError:
                continue
            if isinstance(value, str) and value.strip():
                narration.append({"timestamp": timestamp, "text": value})
        summary = ""
        if final is not None:
            try:
                summary = json.loads(final[0] or "{}").get("final_text") or ""
            except ValueError:
                summary = ""
        return {"narration": narration, "tool_actions": int(tools), "summary": summary if isinstance(summary, str) else ""}

    def get_events(self, task_id: str) -> list[TaskEvent]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, task_id, type, timestamp, title, description, raw_log, "
                "metadata FROM task_events WHERE task_id = ? ORDER BY seq ASC",
                (task_id,),
            ).fetchall()
            return [
                TaskEvent(
                    id=r["id"],
                    task_id=r["task_id"],
                    type=r["type"],
                    timestamp=r["timestamp"],
                    title=r["title"],
                    description=r["description"],
                    raw_log=r["raw_log"],
                    metadata=dict(self._decode_json(r["metadata"])),
                )
                for r in rows
            ]

    def _append_event(
        self,
        *,
        task_id: str,
        event_type: str,
        title: str,
        description: str,
        raw_log: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> TaskEvent:
        if event_type not in VALID_EVENT_TYPES:
            raise TaskStoreError(f"invalid_event_type:{event_type}")
        event = self._insert_task_event(
            self._conn, task_id=task_id, event_type=event_type, title=title,
            description=description, raw_log=raw_log, metadata=metadata,
        )
        self._update_task_fields(task_id, {"updated_at": event.timestamp})
        return event

    @staticmethod
    def _insert_task_event(
        writer: Any,
        *,
        task_id: str,
        event_type: str,
        title: str,
        description: str,
        raw_log: str = "",
        metadata: Mapping[str, Any] | None = None,
        observed_at: str | None = None,
    ) -> TaskEvent:
        now = observed_at or _utc_now()
        event_id = f"event-{task_id}-{_short_uuid()}"
        writer.execute(
            "INSERT INTO task_events "
            "(id, task_id, type, timestamp, title, description, raw_log, metadata) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (event_id, task_id, event_type, now, title, description, raw_log, json_dumps_stable(metadata or {})),
        )
        return TaskEvent(
            id=event_id,
            task_id=task_id,
            type=event_type,
            timestamp=now,
            title=title,
            description=description,
            raw_log=raw_log,
            metadata=dict(metadata or {}),
        )

    # ------------------------------------------------------------------
    # Changed files and evidence
    # ------------------------------------------------------------------

    def set_changed_files(self, task_id: str, files: Sequence[Mapping[str, Any]]) -> Task:
        with self._lock:
            self.get_task(task_id)
            self._conn.execute("DELETE FROM task_changed_files WHERE task_id = ?", (task_id,))
            for idx, f in enumerate(files, start=1):
                self._conn.execute(
                    "INSERT INTO task_changed_files "
                    "(task_id, path, status, additions, deletions, diff_digest) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        task_id,
                        str(f.get("path", "")),
                        str(f.get("status", "modified")),
                        int(f.get("additions", 0)),
                        int(f.get("deletions", 0)),
                        str(f.get("diff_digest", "")),
                    ),
                )
            self._update_task_fields(task_id, {"updated_at": _utc_now()})
            return self.get_task(task_id)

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
    ) -> Task:
        with self._lock:
            self.get_task(task_id)
            ev_id = f"ev-{task_id}-{_short_uuid()}"
            self._conn.execute(
                "INSERT INTO task_evidence "
                "(id, task_id, category, label, value, status, detail, raw_json_digest) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ev_id, task_id, category, label, value, status, detail, raw_json_digest),
            )
            self._update_task_fields(task_id, {"updated_at": _utc_now()})
            return self.get_task(task_id)

    def _bind_artifact_evidence(
        self, task_id: str, *, category: str, label: str,
        document: Mapping[str, Any], lease: Any = None,
    ) -> Task:
        """Bind one immutable artifact fact using the existing evidence table.

        Lease validation and insert-or-identical comparison share the SQLite
        transaction. Goal launch can include this write in its outer transaction.
        """
        import hashlib
        import json

        if category not in {"ArtifactContract", "AcceptedArtifact", "ArtifactInput", "ModelReview",
                            "ModelReviewInvalidOutput", "ReviewRepair",
                            "FailedAttemptTree", "ContractFixup", "FailedTreeRestored", "AttemptDisposition",
                            "TimeoutCheckAttempt", "ConflictRepairAttempt", "ConflictRepairResolution",
                            "ConflictMergeBinding", "FunctionalContract", "LocalDraft", "LocalStart"}:
            raise TaskStoreError("artifact_evidence_category_invalid")
        if category == "FunctionalContract" and label != "approved_goal_checks":
            raise TaskStoreError("functional_contract_conflict")
        if category == "ModelReview" and lease is None:
            raise TaskStoreError("model_review_lease_required")
        detail = json.dumps(document, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        identity = hashlib.sha256(detail.encode("utf-8")).hexdigest()
        status = "APPROVED" if category in {"ArtifactContract", "FunctionalContract"} else "BOUND"
        with self._lock:
            owns_transaction = not self._conn.in_transaction
            try:
                if owns_transaction:
                    self._conn.execute("BEGIN IMMEDIATE")
                task = self.get_task(task_id)
                if category not in {"ArtifactContract", "FunctionalContract"} and label != task.execution_id:
                    raise TaskStoreError("artifact_execution_mismatch")
                if lease is not None:
                    cur = self._conn.cursor()
                    self._fenced_validate_lease(cur, lease.run_id, lease.owner, lease.epoch)
                    run = cur.execute("SELECT task_id, execution_id FROM durable_runs WHERE run_id = ?",
                                      (lease.run_id,)).fetchone()
                    if run["task_id"] != task_id or run["execution_id"] != task.execution_id:
                        raise TaskStoreError("artifact_lease_task_mismatch")
                if category == "ArtifactInput":
                    producer = document["producer"]
                    source = self.get_task(producer["task_id"])
                    goal = self._conn.execute(
                        "SELECT repository, revision, artifact_digest FROM platform_goals WHERE id = ?",
                        (document["goal_id"],),
                    ).fetchone()
                    retained = self._conn.execute(
                        "SELECT value FROM task_evidence WHERE task_id = ? AND category = 'AcceptedArtifact' AND label = ?",
                        (source.id, producer["execution_id"]),
                    ).fetchall()
                    if (source.status != "READY_FOR_REVIEW" or source.execution_id != producer["execution_id"]
                            or source.repository != task.repository or source.validation_exit_code != 0
                            or source.validation_output_digest != producer["result_digest"]
                            or goal is None or goal["repository"] != document["repository"]
                            or goal["revision"] != document["goal_revision"]
                            or goal["artifact_digest"] != document["goal_artifact_digest"]
                            or len(retained) != 1 or retained[0]["value"] != document["producer_digest"]):
                        raise TaskStoreError("artifact_producer_changed_before_bind")
                # There is one functional contract per task, regardless of
                # label. Other evidence stays scoped to the existing label.
                rows = self._conn.execute(
                    "SELECT value, status, detail, raw_json_digest, label FROM task_evidence "
                    "WHERE task_id = ? AND category = ? AND (label = ? OR category = 'FunctionalContract')",
                    (task_id, category, label),
                ).fetchall()
                if rows:
                    if len(rows) != 1 or tuple(rows[0]) != (identity, status, detail, identity, label):
                        if category == "FunctionalContract":
                            raise TaskStoreError("functional_contract_conflict")
                        raise TaskStoreError("artifact_binding_conflict")
                else:
                    self.add_evidence(task_id, category=category, label=label, value=identity,
                                      status=status, detail=detail, raw_json_digest=identity)
                if owns_transaction:
                    self._conn.execute("COMMIT")
                return self.get_task(task_id)
            except BaseException:
                if owns_transaction and self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    # ------------------------------------------------------------------
    # Sanitized model usage observations
    # ------------------------------------------------------------------

    def append_usage_observation(
        self,
        task_id: str,
        *,
        observation_id: str,
        execution_id: str,
        role: str,
        model_id: str,
        provider_id: str,
        source_kind: str,
        source_id: str,
        status: str,
        input_units: int | None = None,
        output_units: int | None = None,
        reasoning_units: int | None = None,
        cache_read_units: int | None = None,
        cache_write_units: int | None = None,
        cost_micro_units: int | None = None,
    ) -> UsageObservation:
        """Append one numeric usage fact with replay-safe identity.

        Only the explicit scalar fields above can enter SQLite. The caller has
        no raw-event parameter, which keeps prompts, responses, tool payloads,
        headers and adjacent secret sentinels outside the persistence surface.
        """

        payload_digest = _usage_payload_digest(
            observation_id=observation_id, execution_id=execution_id, role=role, model_id=model_id,
            provider_id=provider_id, source_kind=source_kind, source_id=source_id, status=status,
            input_units=input_units, output_units=output_units, reasoning_units=reasoning_units,
            cache_read_units=cache_read_units, cache_write_units=cache_write_units, cost_micro_units=cost_micro_units,
        )
        now = _utc_now()
        with self._lock:
            task = self._conn.execute(
                "SELECT id FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if task is None:
                raise TaskStoreError(f"task_not_found:{task_id}")
            window_id = ""
            claim_epoch = 0
            claims_table = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'platform_coordinator_claims'"
            ).fetchone()
            if claims_table is not None:
                claim = self._conn.execute(
                    "SELECT window_id, epoch FROM platform_coordinator_claims "
                    "WHERE task_id = ? AND status = 'ACTIVE'",
                    (task_id,),
                ).fetchone()
                if claim is not None:
                    window_id = str(claim["window_id"])
                    claim_epoch = int(claim["epoch"])
            try:
                self._conn.execute(
                    "INSERT INTO task_usage_observations "
                    "(id, task_id, window_id, claim_epoch, execution_id, role, model_id, "
                    "provider_id, source_kind, source_id, status, input_units, output_units, "
                    "reasoning_units, cache_read_units, cache_write_units, cost_micro_units, "
                    "payload_digest, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        observation_id, task_id, window_id, claim_epoch,
                        execution_id, role, model_id, provider_id, source_kind,
                        source_id, status, input_units, output_units,
                        reasoning_units, cache_read_units, cache_write_units,
                        cost_micro_units, payload_digest, now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                existing = self._conn.execute(
                    "SELECT * FROM task_usage_observations WHERE id = ?",
                    (observation_id,),
                ).fetchone()
                if existing is None or existing["payload_digest"] != payload_digest:
                    raise TaskStoreError(
                        f"usage_observation_identity_collision:{observation_id}"
                    ) from exc
                return self._row_to_usage_observation(existing)
            row = self._conn.execute(
                "SELECT * FROM task_usage_observations WHERE id = ?",
                (observation_id,),
            ).fetchone()
            return self._row_to_usage_observation(row)

    def list_usage_observations(self, task_id: str) -> tuple[UsageObservation, ...]:
        with self._lock:
            if self._conn.execute(
                "SELECT 1 FROM tasks WHERE id = ?", (task_id,)
            ).fetchone() is None:
                raise TaskStoreError(f"task_not_found:{task_id}")
            rows = self._conn.execute(
                "SELECT * FROM task_usage_observations WHERE task_id = ? "
                "ORDER BY created_at ASC, id ASC",
                (task_id,),
            ).fetchall()
            return tuple(self._row_to_usage_observation(row) for row in rows)

    def usage_summary(self, task_id: str, *, separate_overlapping_sources: bool = False) -> dict[str, Any]:
        observations = self.list_usage_observations(task_id)
        if separate_overlapping_sources:
            # An execution ID names a run, not a provider request. A gateway
            # aggregate may include requests from a reused native session.
            # Retain both observations without asserting an additive total.
            native = {
                o.execution_id for o in observations
                if o.source_kind == "native_summary" and o.role == "executor"
            }
            gateway = {
                o.execution_id for o in observations
                if o.source_kind == "magpie_measured" and o.role == "executor"
            }
            overlap = native & gateway
            if overlap:
                groups: dict[str, list[UsageObservation]] = {
                    "native_summary": [], "magpie_measured": [], "other": [],
                }
                for o in observations:
                    source = (
                        o.source_kind if o.execution_id in overlap and o.role == "executor"
                        and o.source_kind in {"native_summary", "magpie_measured"} else "other"
                    )
                    groups[source].append(o)
                sources = []
                for source, rows in groups.items():
                    if not rows:
                        continue
                    breakdown = self._summarize_usage_observations(rows)
                    # Top-level provenance is an existing wire field. Source
                    # breakdowns need only quantities and roles, not more IDs.
                    breakdown.pop("provenance_ids")
                    for role in breakdown["per_role"]:
                        role.pop("provenance_ids")
                    sources.append({"source": source, "usage": breakdown})
                return {
                    "status": "USAGE_UNKNOWN",
                    "cost_coverage": "unknown",
                    **dict.fromkeys((
                        "input_units", "output_units", "reasoning_units", "cache_read_units",
                        "cache_write_units", "cost_micro_units", "total_token_units",
                    )),
                    "observation_count": len(observations),
                    # No row can establish a combined numeric total. Legacy
                    # clients use these counts to decide whether to print it.
                    # The per-source counts below retain actual completeness.
                    "unknown_observation_count": len(observations),
                    "provenance_ids": [o.id for o in observations],
                    "per_role": [],
                    "unreconciled_sources": sources,
                }
        return self._summarize_usage_observations(observations)

    @staticmethod
    def _summarize_usage_observations(observations: Sequence[UsageObservation]) -> dict[str, Any]:
        totals = {
            "input_units": 0,
            "output_units": 0,
            "reasoning_units": 0,
            "cache_read_units": 0,
            "cache_write_units": 0,
            "cost_micro_units": 0,
        }
        roles: dict[str, dict[str, Any]] = {}
        unknown = 0
        known_costs = 0
        for observation in observations:
            role_totals = roles.setdefault(
                observation.role,
                {
                    "role": observation.role,
                    **{key: 0 for key in totals},
                    "observation_count": 0,
                    "unknown_observation_count": 0,
                    "provenance_ids": [],
                },
            )
            role_totals["observation_count"] += 1
            role_totals["provenance_ids"].append(observation.id)
            if observation.status != "OBSERVED":
                unknown += 1
                role_totals["unknown_observation_count"] += 1
                if observation.status == "UNKNOWN":
                    continue
            # Proxy zero on token traffic is not confirmed cash. Missing
            # counters must not be promoted to measured zero either.
            cost = observation.cost_micro_units
            if cost is not None and (
                cost > 0 or (
                    cost == 0 and observation.status == "OBSERVED"
                    and all(getattr(observation, key) == 0 for key in totals
                            if key != "cost_micro_units")
                )
            ):
                known_costs += 1
            for key in totals:
                value = int(getattr(observation, key) or 0)
                totals[key] += value
                role_totals[key] += value
        return {
            "status": "USAGE_UNKNOWN" if unknown or not observations else "OBSERVED",
            "cost_coverage": (
                "unknown" if not known_costs else
                "observed" if not unknown and known_costs == len(observations) else
                "partial"
            ),
            **totals,
            "total_token_units": sum(
                totals[key] for key in (
                    "input_units", "output_units", "reasoning_units",
                    "cache_read_units", "cache_write_units",
                )
            ),
            "observation_count": len(observations),
            "unknown_observation_count": unknown,
            "provenance_ids": [observation.id for observation in observations],
            "per_role": [roles[key] for key in sorted(roles)],
        }

    def active_usage_budget_snapshot(self, task_id: str) -> dict[str, int]:
        """Return one numeric task/window budget snapshot for stream enforcement.

        Observations are summed across every retained claim epoch for the
        active task/window. This is the same window-wide accounting boundary
        used by final reservation reconciliation, so planner/coder/reviewer
        roles and retries cannot each receive the full reservation again.
        Direct/manual execution has no active coordinator claim and returns
        the closed zero snapshot.
        """

        zero = {
            "token_units": 0,
            "cost_micro_units": 0,
            "claim_epoch": 0,
            "observed_token_units": 0,
            "observed_cost_micro_units": 0,
            "unknown_observation_count": 0,
            "observation_count": 0,
        }
        with self._lock:
            tables = {
                str(row["name"])
                for row in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND "
                    "name IN ('platform_coordinator_claims', "
                    "'platform_budget_reservations')"
                ).fetchall()
            }
            if tables != {
                "platform_coordinator_claims",
                "platform_budget_reservations",
            }:
                return dict(zero)
            row = self._conn.execute(
                "SELECT reservation.reserved_token_units, "
                "reservation.reserved_cost_micro_units, claim.epoch, "
                "claim.window_id, COALESCE(win.confirmation_mode, '') AS confirmation_mode "
                "FROM platform_coordinator_claims AS claim "
                "JOIN platform_budget_reservations AS reservation "
                "ON reservation.task_id = claim.task_id "
                "AND reservation.window_id = claim.window_id "
                "AND reservation.claim_epoch = claim.epoch "
                "LEFT JOIN platform_autonomous_windows AS win "
                "ON win.id = claim.window_id "
                "WHERE claim.task_id = ? AND claim.status = 'ACTIVE' "
                "AND reservation.state = 'ACTIVE'",
                (task_id,),
            ).fetchone()
            if row is None:
                return dict(zero)
            usage_rows = self._conn.execute(
                "SELECT status, source_kind, input_units, output_units, "
                "reasoning_units, cache_read_units, cache_write_units, "
                "cost_micro_units FROM task_usage_observations "
                "WHERE task_id = ? AND window_id = ?",
                (task_id, str(row["window_id"])),
            ).fetchall()
            # #1504: the in-run check uses the same cost-equivalent units as the
            # final reservation reconciliation, so stream enforcement and the
            # settled charge agree on one budget unit.
            observed_tokens = 0
            observed_cost = 0
            unknown_count = 0
            cost_limit = int(row["reserved_cost_micro_units"])
            free_route: bool | None = None
            for usage in usage_rows:
                if usage["status"] != "OBSERVED":
                    unknown_count += 1
                    continue
                if cost_limit > 0 and usage["cost_micro_units"] is None:
                    if free_route is None:
                        if str(row["confirmation_mode"]) == "OWNER_WINDOW":
                            from .control_store import PlatformControlStore
                            free_route = PlatformControlStore._task_route_is_free(self._conn, task_id)
                        else:
                            free_route = False
                    if not free_route:
                        unknown_count += 1
                        continue
                observed_tokens += cost_equivalent_units(usage) or 0
                observed_cost += int(usage["cost_micro_units"] or 0)
            return {
                "token_units": int(row["reserved_token_units"]),
                "cost_micro_units": int(row["reserved_cost_micro_units"]),
                "claim_epoch": int(row["epoch"]),
                "observed_token_units": int(observed_tokens),
                "observed_cost_micro_units": int(observed_cost),
                "unknown_observation_count": int(unknown_count),
                "observation_count": len(usage_rows),
            }

    def active_quota_reservation(self, task_id: str) -> dict[str, Any] | None:
        """Return account metadata only through the existing active claim fence."""
        with self._lock:
            row = self._conn.execute(
                "SELECT r.account_ref, r.binding_ref, r.quota_windows_json, r.quota_state "
                "FROM platform_budget_reservations r JOIN platform_coordinator_claims c "
                "ON r.task_id=c.task_id AND r.claim_epoch=c.epoch AND r.window_id=c.window_id "
                "WHERE r.task_id=? AND r.state='ACTIVE' AND c.status='ACTIVE' AND c.expires_at_ms>?",
                (task_id, int(time.time() * 1000))).fetchone()
            if row is None:
                return None
            return {"account_ref": row["account_ref"], "binding_ref": row["binding_ref"],
                    "windows": json.loads(row["quota_windows_json"]), "state": row["quota_state"]}

    def active_usage_reservation(self, task_id: str) -> dict[str, int]:
        """Compatibility projection of the exact active reservation limits."""

        snapshot = self.active_usage_budget_snapshot(task_id)
        return {
            "token_units": snapshot["token_units"],
            "cost_micro_units": snapshot["cost_micro_units"],
            "claim_epoch": snapshot["claim_epoch"],
        }

    @staticmethod
    def _row_to_usage_observation(row: Any) -> UsageObservation:
        return UsageObservation(
            id=row["id"], task_id=row["task_id"], window_id=row["window_id"],
            claim_epoch=int(row["claim_epoch"]), execution_id=row["execution_id"],
            role=row["role"], model_id=row["model_id"], provider_id=row["provider_id"],
            source_kind=row["source_kind"], source_id=row["source_id"], status=row["status"],
            input_units=row["input_units"], output_units=row["output_units"],
            reasoning_units=row["reasoning_units"], cache_read_units=row["cache_read_units"],
            cache_write_units=row["cache_write_units"], cost_micro_units=row["cost_micro_units"],
            payload_digest=row["payload_digest"], created_at=row["created_at"],
        )

    def set_validation_result(
        self,
        task_id: str,
        *,
        command_id: str,
        exit_code: int,
        output_digest: str,
    ) -> Task:
        with self._lock:
            self.get_task(task_id)
            self._update_task_fields(
                task_id,
                {
                    "validation_command_id": command_id,
                    "validation_exit_code": exit_code,
                    "validation_output_digest": output_digest,
                },
            )
            return self.get_task(task_id)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _update_task_fields(self, task_id: str, fields: Mapping[str, Any]) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields.keys())
        values = list(fields.values()) + [
            _utc_now(),
            task_id,
        ]
        self._conn.execute(
            f"UPDATE tasks SET {sets}, updated_at = ? WHERE id = ?",
            values,
        )

    def _decode_json(self, raw: str) -> dict[str, Any]:
        if not raw:
            return {}
        return json_loads_stable(raw)

    # ------------------------------------------------------------------
    # Durable run management (Level-1)
    # ------------------------------------------------------------------

    def _research_lease_control(self):
        if self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'platform_research_goal_sources'",
        ).fetchone():
            # Resolve the control store before BEGIN so older connections can
            # initialize control schema without committing this lease write.
            from .control_store import PlatformControlStore
            return PlatformControlStore(self)
        return None

    @_with_store_lock
    def _acquire_durable_lease(
        self,
        *,
        task_id: str,
        execution_id: str,
        lease_owner: str,
        expiry_ms: int = 600000,
        execution_authority_sha: str = "",
        planning_sha: str = "",
        task_status: str | None = None,
        repository_base_sha: str = "",
        worktree_path: str = "",
        checkpoint_db_path: str = "",
    ) -> Any:
        """Atomically claim a durable lease in a single SQLite write transaction.

        Validates in ONE BEGIN IMMEDIATE transaction:
        - Task exists
        - Task.status == QUEUED (or matches the provided task_status override)
        - Task.executor_kind == "opencode"
        - Task.orchestration_mode == "sequential_team"
        - No durable run already exists for this task
        - Creates the run with empty worktree identity and transitions
          Task QUEUED -> PREPARING_WORKSPACE.

        Two concurrent TaskStore connections racing on the same SQLite file
        are serialized at the SQLite level: only one wins.
        """
        research_control = self._research_lease_control()
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            task_row = cur.execute(
                "SELECT id, status, execution_id, executor_kind, "
                "orchestration_mode, repository FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if task_row is None:
                cur.execute("ROLLBACK")
                raise TaskStoreError(f"task_not_found:{task_id}")
            current_status = task_row["status"]
            current_executor_kind = task_row["executor_kind"]
            current_orchestration_mode = task_row["orchestration_mode"]
            if current_executor_kind not in ("opencode", "deterministic_fixture", "codex", "claude_code"):
                cur.execute("ROLLBACK")
                raise TaskStoreError(
                    f"durable_claim_wrong_executor_kind:{task_id}:"
                    f"expected=opencode_or_deterministic_fixture:actual={current_executor_kind}"
                )
            if current_orchestration_mode not in ("sequential_team", "single"):
                cur.execute("ROLLBACK")
                raise TaskStoreError(
                    f"durable_claim_wrong_orchestration_mode:{task_id}:"
                    f"expected=sequential_team_or_single:actual={current_orchestration_mode}"
                )
            if task_status is not None and current_status != task_status:
                cur.execute("ROLLBACK")
                raise TaskStoreError(
                    f"durable_claim_wrong_task_status:{task_id}:"
                    f"expected={task_status}:actual={current_status}"
                )
            if task_status is None and current_status not in (
                "QUEUED", "PREPARING_WORKSPACE", "RUNNING",
                "RUNNING_FIXTURE", "VALIDATING",
            ):
                cur.execute("ROLLBACK")
                raise TaskStoreError(
                    f"durable_claim_task_not_active:{task_id}:"
                    f"status={current_status}"
                )
            if research_control is not None:
                research_control._require_research_worker_slot(task_id, task_row["repository"])
            existing = cur.execute(
                "SELECT dr.run_id FROM durable_runs dr WHERE dr.task_id = ? "
                "LIMIT 1",
                (task_id,),
            ).fetchone()
            if existing is not None:
                cur.execute("ROLLBACK")
                raise TaskStoreError(
                    f"durable_run_already_active:{task_id}"
                )
            now = _utc_now()
            now_ms = _utc_now_ms()
            run_id = f"run-{task_id}-{_short_uuid()}"
            cur.execute(
                "INSERT INTO durable_runs "
                "(run_id, task_id, execution_id, execution_authority_sha, planning_sha, "
                "repository_base_sha, worktree_path, worktree_head_sha, worktree_prepared_at, "
                "current_role, role_attempt, accepted_checkpoint, "
                "planner_handoff_digest, coder_product_diff_digest, reviewer_handoff_digest, "
                "partial_coder_diff_digest, "
                "validation_command_id, validation_exit_code, validation_output_digest, "
                "lease_owner, lease_epoch, heartbeat_at_ms, lease_expiry_ms, "
                "checkpoint_db_path, "
                "recovery_classification, interrupted_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, '', '', '', '', '', 1, '', '', '', '', '', '', "
                "NULL, '', ?, 1, ?, ?, '', 'normal', '', ?, ?)",
                (
                    run_id, task_id, execution_id,
                    execution_authority_sha or "",
                    planning_sha or "",
                    lease_owner, now_ms, now_ms + expiry_ms,
                    now, now,
                ),
            )
            cur.execute(
                "UPDATE tasks SET status = 'PREPARING_WORKSPACE', updated_at = ? "
                "WHERE id = ?",
                (now, task_id),
            )
            cur.execute("COMMIT")
            row = cur.execute(
                "SELECT * FROM durable_runs WHERE run_id = ?", (run_id,),
            ).fetchone()
            return self._lease_handle_from_row(row)
        except TaskStoreError:
            if self._conn.in_transaction:
                cur.execute("ROLLBACK")
            raise
        except Exception as exc:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise TaskStoreError(
                f"acquire_durable_lease_failed:{exc}"
            ) from exc

    def _find_active_durable_run(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT dr.*, t.status FROM durable_runs dr "
                "JOIN tasks t ON t.id = dr.task_id "
                "WHERE dr.task_id = ? "
                "AND t.status NOT IN ('READY_FOR_REVIEW', 'READY_FOR_REVIEW_FIXTURE', "
                "'FAILED', 'BLOCKED', 'CANCELLED') "
                "ORDER BY dr.created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if row is None:
                return None
            return dict(row)

    def _get_durable_run(self, run_id: str) -> Any:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM durable_runs WHERE run_id = ?", (run_id,),
            ).fetchone()
            if row is None:
                raise TaskStoreError(f"durable_run_not_found:{run_id}")
            return _row_to_durable_run(row)

    def get_latest_durable_run_observation(
        self, task_id: str
    ) -> "DurableRunObservation | None":
        """Return the bounded durable facts safe for RunReadModel.

        This is deliberately a read-only projection accessor.  The durable
        run remains owned by this TaskStore and the query does not reconcile,
        claim, heartbeat, or otherwise mutate the run.  Unlike
        ``_find_active_durable_run`` it also returns terminal/interrupted runs
        so a read model can explain the complete lifecycle after completion.
        Sensitive execution identity such as worktree, checkpoint DB,
        lease-owner, authority and planning fields are intentionally excluded.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT run_id, execution_id, current_role, role_attempt, "
                "accepted_checkpoint, heartbeat_at_ms, lease_expiry_ms, "
                "recovery_classification, interrupted_at, updated_at "
                "FROM durable_runs WHERE task_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if row is None:
                return None
            return DurableRunObservation(
                run_id=row["run_id"],
                execution_id=row["execution_id"],
                current_role=row["current_role"],
                role_attempt=int(row["role_attempt"]),
                accepted_checkpoint=row["accepted_checkpoint"],
                heartbeat_at_ms=int(row["heartbeat_at_ms"]),
                lease_expiry_ms=int(row["lease_expiry_ms"]),
                recovery_classification=row["recovery_classification"],
                interrupted_at=row["interrupted_at"],
                updated_at=row["updated_at"],
            )

    @_with_store_lock
    def _atomic_fenced_update(
        self,
        run_id: str,
        owner: str,
        epoch: int,
        mutation_sql: str,
        mutation_params: tuple,
        *,
        allow_not_found: bool = False,
    ) -> int:
        """Atomically validate owner/epoch at SQLite level and apply mutation.

        Uses BEGIN IMMEDIATE to obtain a RESERVED write lock on the SQLite
        database. This guarantees that no other TaskStore instance pointing
        to the SAME SQLite file can modify the durable_runs row between our
        validation read and our mutation write. Two distinct TaskStore
        instances opening the same file are serialized at the SQLite level.

        Returns the rowcount of the mutation UPDATE.
        """
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            row = cur.execute(
                "SELECT lease_owner, lease_epoch FROM durable_runs "
                "WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                cur.execute("ROLLBACK")
                if allow_not_found:
                    return 0
                raise TaskStoreError(f"durable_run_not_found:{run_id}")
            current_epoch = int(row["lease_epoch"])
            current_owner = row["lease_owner"]
            if current_epoch != epoch or current_owner != owner:
                cur.execute("ROLLBACK")
                raise TaskStoreError(
                    f"lease_fenced:{run_id}:owner={owner}:epoch={epoch} "
                    f"current_owner={current_owner}:"
                    f"current_epoch={current_epoch}"
                )
            cur.execute(mutation_sql, mutation_params)
            rowcount = cur.rowcount
            cur.execute("COMMIT")
            return rowcount
        except TaskStoreError:
            raise
        except Exception as exc:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise TaskStoreError(
                f"atomic_durable_mutation_failed:{exc}"
            ) from exc

    def _validate_durable_lease(
        self, run_id: str, owner: str, epoch: int
    ) -> None:
        """Validate that the given owner/epoch is still the active lease.

        Raises TaskStoreError if the lease has been superseded (stale fencing).
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT lease_owner, lease_epoch FROM durable_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise TaskStoreError(f"durable_run_not_found:{run_id}")
            current_epoch = int(row["lease_epoch"])
            current_owner = row["lease_owner"]
            if current_epoch != epoch or current_owner != owner:
                raise TaskStoreError(
                    f"lease_fenced:{run_id}:owner={owner}:epoch={epoch} "
                    f"current_owner={current_owner}:current_epoch={current_epoch}"
                )

    def _heartbeat_durable_lease(
        self, run_id: str, owner: str, epoch: int,
        expiry_ms: int, *, renew_expired: bool = False,
    ) -> None:
        """Renew a live lease; ``renew_expired`` also renews one that only aged.

        ``renew_expired`` is for a holder whose machine slept past the expiry
        (#1321): it succeeds only while this owner and epoch still hold the run,
        i.e. nobody reconciled or took it over (reconciling clears the owner).
        """
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                now_ms = _utc_now_ms()
                row = cur.execute(
                    "SELECT lease_owner, lease_epoch, lease_expiry_ms FROM durable_runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(f"durable_run_not_found:{run_id}")
                if int(row["lease_epoch"]) != epoch or row["lease_owner"] != owner:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(
                        f"lease_fenced:{run_id}:owner={owner}:epoch={epoch} "
                        f"current_owner={row['lease_owner']}:"
                        f"current_epoch={row['lease_epoch']}"
                    )
                if int(row["lease_expiry_ms"] or 0) <= now_ms and not renew_expired:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(f"lease_expired:{run_id}:owner={owner}:epoch={epoch}")
                cur.execute(
                    "UPDATE durable_runs SET heartbeat_at_ms = ?, "
                    "lease_expiry_ms = ?, updated_at = ? WHERE run_id = ?",
                    (now_ms, now_ms + expiry_ms, _utc_now(), run_id),
                )
                cur.execute("COMMIT")
            except TaskStoreError:
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise TaskStoreError(
                    f"heartbeat_durable_lease_failed:{exc}"
                ) from exc

    def _release_durable_lease(
        self, run_id: str, owner: str, epoch: int
    ) -> None:
        """Release active ownership with fenced semantics.

        Requires run_id, owner, and epoch. Release succeeds only when the
        supplied owner+epoch still equals the current active lease. A stale
        release (after another worker has taken over) MUST NOT clear the
        new worker's owner, expiry, or epoch.
        """
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                row = cur.execute(
                    "SELECT lease_owner, lease_epoch FROM durable_runs "
                    "WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(f"durable_run_not_found:{run_id}")
                current_epoch = int(row["lease_epoch"])
                current_owner = row["lease_owner"]
                if current_epoch != epoch or current_owner != owner:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(
                        f"lease_fenced_release:{run_id}:"
                        f"owner={owner}:epoch={epoch} "
                        f"current_owner={current_owner}:"
                        f"current_epoch={current_epoch}"
                    )
                cur.execute(
                    "UPDATE durable_runs SET lease_owner = '', "
                    "lease_expiry_ms = 0, updated_at = ? "
                    "WHERE run_id = ? AND lease_owner = ? AND lease_epoch = ?",
                    (_utc_now(), run_id, owner, epoch),
                )
                if cur.rowcount == 0:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(
                        f"lease_release_failed:{run_id}:"
                        "lease_changed_during_release"
                    )
                cur.execute("COMMIT")
            except TaskStoreError:
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise TaskStoreError(
                    f"lease_release_error:{exc}"
                ) from exc

    def _set_repository_base_sha(
        self, run_id: str, base_sha: str,
        owner: str, epoch: int,
    ) -> None:
        """Persist repository_base_sha exactly once, fenced and immutable.

        The repository base SHA must be empty before this call; if already
        set, the mutation is rejected. This guarantees repository_base_sha
        remains immutable for the run's lifetime.
        """
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                row = cur.execute(
                    "SELECT lease_owner, lease_epoch, repository_base_sha "
                    "FROM durable_runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(f"durable_run_not_found:{run_id}")
                if int(row["lease_epoch"]) != epoch or row["lease_owner"] != owner:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(
                        f"lease_fenced:{run_id}:owner={owner}:epoch={epoch}"
                    )
                if row["repository_base_sha"] and row["repository_base_sha"] != "":
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(
                        f"repository_base_immutable:{run_id}:"
                        f"already_set={row['repository_base_sha']}"
                    )
                cur.execute(
                    "UPDATE durable_runs SET repository_base_sha = ?, "
                    "updated_at = ? WHERE run_id = ?",
                    (base_sha, _utc_now(), run_id),
                )
                cur.execute("COMMIT")
            except TaskStoreError:
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise TaskStoreError(
                    f"set_repository_base_failed:{exc}"
                ) from exc

    def native_quota_snapshot(self, run_id, owner, epoch):
        """Read frozen admission and current competing reservations under the lease."""
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._validate_durable_lease(run_id, owner, epoch)
                run = self._get_durable_run(run_id)
                if not self._conn.execute("SELECT 1 FROM sqlite_master WHERE name='platform_quota_admissions'").fetchone():
                    return None
                admission = self._conn.execute("SELECT * FROM platform_quota_admissions WHERE task_id=?", (run.task_id,)).fetchone()
                if admission is None:
                    return None
                own = self.active_quota_reservation(run.task_id)
                if own is None or own["account_ref"] != admission["account_ref"]:
                    raise TaskStoreError("native_quota_reservation_missing")
                rows = self._conn.execute("SELECT * FROM platform_budget_reservations WHERE account_ref=?", (own["account_ref"],)).fetchall()
                outstanding = []
                estimate = None
                for raw in rows:
                    row = dict(raw)
                    if row["task_id"] == run.task_id and row["state"] == "ACTIVE":
                        estimate = json.loads(row["estimate_json"])
                        continue
                    row["quota_windows"] = json.loads(row["quota_windows_json"])
                    fact = json.loads(row["settlement_json"])
                    row.update(actual_windows=fact.get("actual_windows", {}), actual_observations=fact.get("actual_observations", []))
                    outstanding.append(row)
                if not estimate:
                    raise TaskStoreError("native_quota_estimate_missing")
                return {"evidence": json.loads(admission["evidence_json"]), "need": estimate,
                        "outstanding": outstanding, "headroom": admission["safety_buffer"],
                        "account_ref": own["account_ref"], "reservation_id": run.task_id,
                        "attempt": str(run.role_attempt),
                        "usage_before": [r[0] for r in self._conn.execute(
                            "SELECT id FROM task_usage_observations WHERE task_id=?", (run.task_id,))],
                        "reservation_claim": dict(self._conn.execute(
                            "SELECT window_id,owner,epoch FROM platform_coordinator_claims WHERE task_id=?",
                            (run.task_id,)).fetchone())}
            finally:
                self._conn.execute("ROLLBACK")  # Read snapshot only; release its ownership fence.

    def interrupt_for_quota(self, run_id, task_id, owner, epoch, pause, *, recovering=False):
        """Atomically park verified work and settle its original reservation."""
        with self._lock:
            # Initialize the control view before BEGIN: schema initialization may commit.
            control = None
            if self._conn.execute("SELECT 1 FROM sqlite_master WHERE name='platform_quota_admissions'").fetchone():
                from .control_store import PlatformControlStore
                control = PlatformControlStore(self)
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                self._fenced_validate_lease(cur, run_id, owner, epoch)
                row = cur.execute("SELECT task_id,lease_expiry_ms FROM durable_runs WHERE run_id=?", (run_id,)).fetchone()
                if (row["task_id"] != task_id or (not recovering and row["lease_expiry_ms"] <= int(time.time()*1000))
                        or (recovering and row["lease_expiry_ms"] > int(time.time()*1000))):
                    raise TaskStoreError("quota_pause_lease_invalid")
                checkpoint = cur.execute("SELECT * FROM quota_partial_checkpoints WHERE checkpoint_id=?",
                                         (pause["checkpoint_id"],)).fetchone()
                if (checkpoint is None or checkpoint["run_id"] != run_id or checkpoint["request_epoch"] != epoch
                        or checkpoint["state"] != pause["state"] or pause["state"] not in {"PAUSED", "FAILED"}):
                    raise TaskStoreError("quota_pause_checkpoint_invalid")
                parked = pause["state"] == "PAUSED"
                task = self.get_task(task_id)
                encoded = json.dumps(pause, sort_keys=True)
                if task.status == "QUOTA_WAIT":
                    if task.failure_detail != encoded:
                        raise TaskStoreError("quota_pause_conflicting_retry")
                    cur.execute("COMMIT")
                    return
                reset = ""
                if parked:
                    from .native_quota import digest, workspace_manifest
                    from pathlib import Path
                    payload = json.loads(checkpoint["payload_json"])
                    proof = dict(payload)
                    artifact_digest = proof.pop("artifact_digest", None)
                    identity = Path(payload["workspace"]).stat()
                    if (artifact_digest != digest(proof)
                            or payload["workspace_identity"] != [identity.st_dev, identity.st_ino]
                            or payload["manifest"] != workspace_manifest(Path(payload["workspace"]))
                            or payload["resume_state"]["run_id"] != run_id
                            or payload["resume_state"]["epoch"] != epoch
                            or payload["resume_state"]["execution_id"] != task.execution_id
                            or payload["resume_state"]["checkpoint_id"] != pause["checkpoint_id"]
                            or any(payload[k] != pause[k] for k in ("provenance", "agent_acknowledged"))):
                        raise TaskStoreError("quota_pause_proof_changed")
                    verdict = payload.get("quota_wait")
                    if not verdict or verdict.get("decision") != "quota_wait":
                        raise TaskStoreError("quota_pause_wait_missing")
                    reset = verdict.get("until") or ""
                    claim = payload.get("reservation_claim")
                    if claim is None and self._conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='platform_budget_reservations'").fetchone():
                        if cur.execute("SELECT 1 FROM platform_budget_reservations WHERE task_id=? AND state='ACTIVE'",
                                       (task_id,)).fetchone():
                            raise TaskStoreError("quota_pause_claim_missing")
                    if claim is not None:
                        if control is None:
                            raise TaskStoreError("quota_pause_claim_missing")
                        current = cur.execute("SELECT * FROM platform_coordinator_claims WHERE task_id=?",
                                              (task_id,)).fetchone()
                        if (current is None or current["status"] != "ACTIVE"
                                or (not recovering and current["expires_at_ms"] <= int(time.time()*1000))
                                or any(current[k] != claim[k] for k in ("window_id", "owner", "epoch"))):
                            raise TaskStoreError("quota_pause_claim_fenced")
                        control._finalize_task_claim(window_id=claim["window_id"], task_id=task_id,
                            owner=claim["owner"], epoch=claim["epoch"], claim_status="FAILED",
                            count_completion=False, receipt_reason="native_quota_paused",
                            receipt_result="provider_exhaustion" if verdict.get("confirmed_exhaustion") else "quota_forecast_wait",
                            in_transaction=True, quota_usage_before=payload.get("usage_before", ()))
                        cur.execute("UPDATE platform_quota_admissions SET verdict_json=? WHERE task_id=?",
                                    (json.dumps(dict(verdict, checkpoint_id=pause["checkpoint_id"])), task_id))
                classification = "quota_paused" if parked else "quota_checkpoint_failed"
                cur.execute("UPDATE tasks SET status=?, failure_classification=?, failure_detail=?, failure_reset_at=?, updated_at=? WHERE id=?",
                            ("QUOTA_WAIT" if parked else "INTERRUPTED", classification, encoded, reset, _utc_now(), task_id))
                cur.execute("UPDATE durable_runs SET recovery_classification=? WHERE run_id=?",
                            ("quota_wait" if parked else "interrupted", run_id))
                cur.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    cur.execute("ROLLBACK")
                raise

    def recover_quota_pauses(self, *, now_ms):
        """Finish verified PAUSED journals left by a dead host; never dispatch work."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT dr.run_id,dr.task_id,dr.lease_owner,dr.lease_epoch,cp.checkpoint_id,cp.payload_json "
                "FROM durable_runs dr JOIN quota_partial_checkpoints cp ON cp.run_id=dr.run_id "
                "JOIN tasks t ON t.id=dr.task_id WHERE cp.state='PAUSED' "
                "AND cp.request_epoch=dr.lease_epoch AND dr.lease_expiry_ms<=? "
                "AND t.status IN ('RUNNING','PREPARING_WORKSPACE','INTERRUPTED','VALIDATING')",
                (now_ms,)).fetchall()
            recovered = []
            for row in rows:
                payload = json.loads(row["payload_json"])
                pause = {"state": "PAUSED", "checkpoint_id": row["checkpoint_id"],
                         "provenance": payload["provenance"], "agent_acknowledged": payload["agent_acknowledged"]}
                self.interrupt_for_quota(row["run_id"], row["task_id"], row["lease_owner"],
                                         row["lease_epoch"], pause, recovering=True)
                recovered.append({"run_id": row["run_id"], "task_id": row["task_id"],
                                  "recovery_classification": "quota_wait"})
            return tuple(recovered)

    def quota_live_signal(self, run_id, owner, epoch, attempt, account_ref, *,
                          source=None, sequence=None, signal=None, estimate=None):
        """Atomically fence, normalize and persist live accounting, never milestones."""
        from .quota_inflight import reduce_signal
        if not attempt or not account_ref:
            raise ValueError("live accounting identity required")
        if estimate is not None and estimate.get("account_ref", account_ref) != account_ref:
            raise ValueError("live estimate account mismatch")
        key = (run_id, epoch, str(attempt), account_ref)
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                self._fenced_validate_lease(cur, run_id, owner, epoch)
                lease = cur.execute("SELECT lease_expiry_ms FROM durable_runs WHERE run_id=?", (run_id,)).fetchone()
                if lease[0] <= int(time.time() * 1000):
                    raise TaskStoreError("quota_signal_lease_expired")
                row = cur.execute("SELECT payload_json FROM quota_live_signals WHERE run_id=? AND epoch=? AND attempt=? AND account_ref=?", key).fetchone()
                state = json.loads(row[0]) if row else {
                    "account_ref": account_ref, "estimate": estimate or {}, "sequences": {}, "sources": {},
                    "high_water": {}, "pressure": {}, "uncertain": False}
                if row and estimate is not None and state["estimate"] != estimate:
                    raise TaskStoreError("quota_signal_frozen_estimate_changed")
                accepted = False
                if source is not None:
                    state, accepted = reduce_signal(state, source, sequence, signal)
                cur.execute("INSERT OR REPLACE INTO quota_live_signals VALUES (?,?,?,?,?)",
                            (*key, json.dumps(state, sort_keys=True, allow_nan=False)))
                cur.execute("COMMIT")
                return dict(state, accepted=accepted)
            except BaseException:
                if self._conn.in_transaction:
                    cur.execute("ROLLBACK")
                raise

    def _quota_resume_payload(self, task_id):
        task = self.get_task(task_id)
        pause = json.loads(task.failure_detail)
        row = self._conn.execute(
            "SELECT cp.* FROM quota_partial_checkpoints cp JOIN durable_runs dr ON dr.run_id=cp.run_id "
            "WHERE dr.task_id=? AND cp.checkpoint_id=? AND cp.state IN ('PAUSED','RESUMING')",
            (task_id, pause["checkpoint_id"])).fetchone()
        if row is None:
            raise TaskStoreError("quota_resume_checkpoint_missing_or_ambiguous")
        value = json.loads(row["payload_json"])
        if (value["resume_state"]["run_id"] != row["run_id"]
                or value["resume_state"]["epoch"] != row["request_epoch"]
                or value["resume_state"]["checkpoint_id"] != row["checkpoint_id"]):
            raise TaskStoreError("quota_resume_checkpoint_identity_changed")
        return value

    def _verify_quota_resume(self, task_id):
        """Verify saved bytes without trusting native session persistence."""
        from pathlib import Path
        from .native_quota import digest, workspace_manifest
        try:
            task = self.get_task(task_id)
            value = self._quota_resume_payload(task_id)
            proof = dict(value)
            expected = proof.pop("artifact_digest")
            state = value["resume_state"]
            run = self._get_durable_run(state["run_id"])
            root = Path(value["workspace"])
            identity = root.stat()
            original = value.get("reservation_claim")
            if original and task.status == "QUOTA_WAIT":
                reservation = self._conn.execute("SELECT binding_ref,account_ref FROM platform_budget_reservations WHERE task_id=? AND claim_epoch=? AND window_id=?",
                    (task_id, original["epoch"], original["window_id"])).fetchone()
                if (reservation is None or reservation["binding_ref"] != task.binding_ref
                        or reservation["account_ref"] != state["account_ref"]):
                    raise ValueError("binding changed")
            if (task.orchestration_mode != "single" or task.executor_kind not in {"codex", "claude_code"}
                    or (task.status == "QUOTA_WAIT" and state["executor_kind"] != task.executor_kind)
                    or run.task_id != task_id or run.execution_id != task.execution_id
                    or str(root) != run.worktree_path or state["execution_id"] != task.execution_id
                    or expected != digest(proof)
                    or value["workspace_identity"] != [identity.st_dev, identity.st_ino]
                    or value["manifest"] != workspace_manifest(root)):
                raise ValueError("proof mismatch")
            return value
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise TaskStoreError("quota_resume_proof_changed") from exc

    def quota_checkpoint(self, run_id, checkpoint_id, owner, epoch, *, state=None, payload=None):
        """Fenced partial-work journal, separate from completed role milestones.

        REQUESTED is never resume evidence. SAVED requires a host-verified payload;
        the transport/controller must verify workspace and artifact proof first.
        Mutations and lease validation share one SQLite transaction.
        """
        transitions = {None: {"REQUESTED", "LIMIT_HIT"}, "REQUESTED": {"SAVED", "LIMIT_HIT", "FAILED"},
                       "SAVED": {"PAUSED", "LIMIT_HIT"}, "PAUSED": {"RESUMING"},
                       "RESUMING": {"RESUMED", "FAILED"}}
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                self._fenced_validate_lease(cur, run_id, owner, epoch)
                lease = cur.execute("SELECT lease_expiry_ms FROM durable_runs WHERE run_id=?", (run_id,)).fetchone()
                if lease[0] <= int(time.time() * 1000):
                    raise TaskStoreError("quota_checkpoint_lease_expired")
                row = cur.execute("SELECT * FROM quota_partial_checkpoints WHERE checkpoint_id=?",
                                  (checkpoint_id,)).fetchone()
                if row is not None and row["run_id"] != run_id:
                    raise TaskStoreError("quota_checkpoint_identity_mismatch")
                if state == "RESUMING" and self.get_task(self._get_durable_run(run_id).task_id).status == "QUOTA_WAIT":
                    raise TaskStoreError("quota_pause_requires_readmission")
                old = row["state"] if row else None
                if payload is not None and state != "SAVED":
                    raise TaskStoreError("quota_checkpoint_payload_immutable")
                encoded = json.dumps(payload, sort_keys=True) if payload is not None else None
                transitioned = False
                if state is not None:
                    if old == state:
                        if encoded is not None and encoded != row["payload_json"]:
                            raise TaskStoreError("quota_checkpoint_conflicting_retry")
                    elif state not in transitions.get(old, set()):
                        raise TaskStoreError("quota_checkpoint_invalid_transition")
                    elif old is None:
                        cur.execute("INSERT INTO quota_partial_checkpoints VALUES (?,?,?,?,?)",
                                    (checkpoint_id, run_id, epoch, state, encoded or '{}'))
                    else:
                        if state == "SAVED" and (not payload or any(not payload.get(k) for k in
                                ("workspace", "artifact_digest", "summary", "remaining_work", "resume_state"))):
                            raise TaskStoreError("quota_checkpoint_save_proof_missing")
                        cur.execute("UPDATE quota_partial_checkpoints SET state=?, payload_json=? WHERE checkpoint_id=?",
                                    (state, encoded or row["payload_json"], checkpoint_id))
                    transitioned = old != state
                result = cur.execute("SELECT * FROM quota_partial_checkpoints WHERE checkpoint_id=?",
                                     (checkpoint_id,)).fetchone()
                cur.execute("COMMIT")
                return dict(result, transitioned=transitioned) if result else None
            except BaseException:
                if self._conn.in_transaction:
                    cur.execute("ROLLBACK")
                raise

    def _accept_checkpoint(
        self,
        run_id: str,
        checkpoint_name: str,
        artifact_digest: str,
        role_attempt: int,
        owner: str,
        epoch: int,
    ) -> Any:
        """Accept a checkpoint (append-only, idempotent). Never overwrite a completed checkpoint.

        Idempotency: if the same checkpoint already exists in history with
        the same accepted state, return the existing record without inserting
        a duplicate. Backward checkpoints always fail. Forward progression
        always inserts a new record.

        The owner+epoch validation and the checkpoint mutation are performed
        atomically at the SQLite level using BEGIN IMMEDIATE, so two
        TaskStore instances on the same file cannot race.
        """
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                run_row = cur.execute(
                    "SELECT * FROM durable_runs WHERE run_id = ?", (run_id,),
                ).fetchone()
                if run_row is None:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(f"durable_run_not_found:{run_id}")
                if int(run_row["lease_epoch"]) != epoch or run_row["lease_owner"] != owner:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(
                        f"lease_fenced:{run_id}:owner={owner}:epoch={epoch} "
                        f"current_owner={run_row['lease_owner']}:"
                        f"current_epoch={run_row['lease_epoch']}"
                    )
                current_accepted = run_row["accepted_checkpoint"]
                current_rank = _CHECKPOINT_INDEX.get(current_accepted, -1)
                new_rank = _CHECKPOINT_INDEX.get(checkpoint_name, -1)
                if new_rank < 0:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(f"invalid_checkpoint_name:{checkpoint_name}")
                if current_accepted == "" and checkpoint_name != "PRE_PLANNER":
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(
                        f"checkpoint_first_must_be_pre_planner:"
                        f"run={run_id}:first_attempted={checkpoint_name}"
                    )
                if new_rank < current_rank:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(
                        f"checkpoint_sequence_regression:"
                        f"{current_accepted}->{checkpoint_name}"
                    )
                if new_rank > current_rank + 1 and current_rank >= 0:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(
                        f"checkpoint_sequence_jump:"
                        f"{current_accepted}->{checkpoint_name}"
                    )

                if new_rank == current_rank:
                    existing = cur.execute(
                        "SELECT * FROM durable_checkpoint_history "
                        "WHERE run_id = ? AND checkpoint_name = ? "
                        "ORDER BY seq DESC LIMIT 1",
                        (run_id, checkpoint_name),
                    ).fetchone()
                    if existing is not None:
                        stored_digest = existing["artifact_digest"]
                        stored_attempt = int(existing["role_attempt"])
                        if stored_digest != artifact_digest or stored_attempt != role_attempt:
                            cur.execute("ROLLBACK")
                            raise TaskStoreError(
                                f"conflicting_checkpoint_acceptance:"
                                f"run={run_id}:checkpoint={checkpoint_name}:"
                                f"stored_digest={stored_digest}:"
                                f"attempted_digest={artifact_digest}:"
                                f"stored_attempt={stored_attempt}:"
                                f"attempted_attempt={role_attempt}"
                            )
                        cur.execute("COMMIT")
                        return DurableCheckpoint(
                            checkpoint_id=existing["checkpoint_id"],
                            run_id=existing["run_id"],
                            checkpoint_name=existing["checkpoint_name"],
                            artifact_digest=existing["artifact_digest"],
                            role_attempt=stored_attempt,
                            created_at=existing["created_at"],
                        )

                cp_id = f"cp-{run_id}-{_short_uuid()}"
                cur.execute(
                    "INSERT INTO durable_checkpoint_history "
                    "(checkpoint_id, run_id, checkpoint_name, artifact_digest, "
                    "role_attempt, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (cp_id, run_id, checkpoint_name, artifact_digest, role_attempt, _utc_now()),
                )
                cur.execute(
                    "UPDATE durable_runs SET "
                    "accepted_checkpoint = ?, "
                    "current_role = ?, "
                    "updated_at = ? "
                    "WHERE run_id = ?",
                    (
                        checkpoint_name,
                        _checkpoint_to_role(checkpoint_name),
                        _utc_now(),
                        run_id,
                    ),
                )
                cur.execute("COMMIT")
                return DurableCheckpoint(
                    checkpoint_id=cp_id,
                    run_id=run_id,
                    checkpoint_name=checkpoint_name,
                    artifact_digest=artifact_digest,
                    role_attempt=role_attempt,
                    created_at=_utc_now(),
                )
            except TaskStoreError:
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise TaskStoreError(
                    f"accept_checkpoint_failed:{exc}"
                ) from exc

    def _get_durable_checkpoints(self, run_id: str) -> tuple[Any, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM durable_checkpoint_history "
                "WHERE run_id = ? ORDER BY seq ASC",
                (run_id,),
            ).fetchall()
            return tuple(
                DurableCheckpoint(
                    checkpoint_id=r["checkpoint_id"],
                    run_id=r["run_id"],
                    checkpoint_name=r["checkpoint_name"],
                    artifact_digest=r["artifact_digest"],
                    role_attempt=int(r["role_attempt"]),
                    created_at=r["created_at"],
                )
                for r in rows
            )

    def _set_planner_handoff_digest(
        self, run_id: str, digest: str, owner: str, epoch: int
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET planner_handoff_digest = ?, "
                "updated_at = ? WHERE run_id = ?",
                (digest, _utc_now(), run_id),
            )

    def _set_coder_product_diff_digest(
        self, run_id: str, digest: str, owner: str, epoch: int
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET coder_product_diff_digest = ?, "
                "updated_at = ? WHERE run_id = ?",
                (digest, _utc_now(), run_id),
            )

    def _set_reviewer_handoff_digest(
        self, run_id: str, digest: str, owner: str, epoch: int
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET reviewer_handoff_digest = ?, "
                "updated_at = ? WHERE run_id = ?",
                (digest, _utc_now(), run_id),
            )

    def _set_role_attempt(
        self, run_id: str, role: str, attempt: int,
        owner: str, epoch: int,
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET current_role = ?, role_attempt = ?, "
                "updated_at = ? WHERE run_id = ?",
                (role, attempt, _utc_now(), run_id),
            )

    def _set_recovery_classification(
        self, run_id: str, classification: str, owner: str, epoch: int
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET recovery_classification = ?, "
                "updated_at = ? WHERE run_id = ?",
                (classification, _utc_now(), run_id),
            )

    def _set_validation_result(
        self,
        run_id: str,
        *,
        command_id: str,
        exit_code: int,
        output_digest: str,
        owner: str,
        epoch: int,
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET "
                "validation_command_id = ?, validation_exit_code = ?, "
                "validation_output_digest = ?, updated_at = ? "
                "WHERE run_id = ?",
                (command_id, exit_code, output_digest, _utc_now(), run_id),
            )

    def _set_worktree_identity(
        self, run_id: str, worktree_path: str, worktree_head_sha: str,
        owner: str, epoch: int,
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET "
                "worktree_path = ?, worktree_head_sha = ?, "
                "worktree_prepared_at = ?, updated_at = ? "
                "WHERE run_id = ?",
                (worktree_path, worktree_head_sha, _utc_now(), _utc_now(), run_id),
            )

    def _set_authority_identity(
        self, run_id: str, execution_authority_sha: str,
        planning_sha: str, owner: str, epoch: int,
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET "
                "execution_authority_sha = ?, planning_sha = ?, "
                "updated_at = ? WHERE run_id = ?",
                (execution_authority_sha, planning_sha, _utc_now(), run_id),
            )

    def _set_partial_coder_diff_digest(
        self, run_id: str, digest: str, owner: str, epoch: int,
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET partial_coder_diff_digest = ?, "
                "updated_at = ? WHERE run_id = ?",
                (digest, _utc_now(), run_id),
            )

    def _set_checkpoint_db_path(
        self, run_id: str, checkpoint_db_path: str,
        owner: str, epoch: int,
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET checkpoint_db_path = ?, "
                "updated_at = ? WHERE run_id = ?",
                (checkpoint_db_path, _utc_now(), run_id),
            )

    @_with_store_lock
    def _recover_durable_lease(
        self, run_id: str, lease_owner: str,
        *, expiry_ms: int = 300000,
        require_interrupted: bool = False,
    ) -> Any:
        """Atomically recover a durable lease with a strictly larger epoch.

        In ONE BEGIN IMMEDIATE transaction:
        - Verify the durable run exists
        - Verify task status is INTERRUPTED (or matches the required recovery state)
        - Re-check orchestration_mode == "sequential_team"
        - Re-check executor_kind == "opencode"
        - Re-check valid recovery classification
        - Re-check current epoch has not already advanced (same durable run)
        - Advance epoch exactly once
        - Transition Task INTERRUPTED -> RUNNING
        - Set new owner and expiry

        Two concurrent TaskStore connections cannot produce the same epoch;
        only the first BEGIN IMMEDIATE holder wins.
        """
        research_control = self._research_lease_control()
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            row = cur.execute(
                "SELECT dr.*, t.status as task_status, "
                "t.orchestration_mode, t.executor_kind, t.repository FROM durable_runs dr "
                "JOIN tasks t ON t.id = dr.task_id "
                "WHERE dr.run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                cur.execute("ROLLBACK")
                raise TaskStoreError(f"durable_run_not_found:{run_id}")
            if research_control is not None:
                research_control._require_research_worker_slot(row["task_id"], row["repository"])
            paused = cur.execute("SELECT checkpoint_id FROM quota_partial_checkpoints WHERE run_id=? AND state='PAUSED'", (run_id,)).fetchall()
            if row["recovery_classification"] == "quota_wait":
                raise TaskStoreError("quota_pause_requires_readmission")
            if paused:
                claim = cur.execute(
                    "SELECT c.* FROM platform_coordinator_claims c JOIN platform_budget_reservations r "
                    "ON r.task_id=c.task_id AND r.claim_epoch=c.epoch AND r.window_id=c.window_id "
                    "JOIN platform_autonomous_windows w ON w.id=c.window_id "
                    "JOIN platform_goal_task_links l ON l.task_id=c.task_id "
                    "JOIN platform_goals g ON g.id=l.goal_id AND g.revision=l.goal_revision AND g.window_id=w.id "
                    "WHERE w.status='ACTIVE' AND ((w.confirmation_mode='OWNER_WINDOW' AND w.expires_at='') "
                    "OR julianday(w.expires_at)>julianday('now')) AND g.status='RUNNING' "
                    "AND c.task_id=? AND c.owner=? AND c.status='ACTIVE' AND c.expires_at_ms>? AND r.state='ACTIVE' AND r.binding_ref=(SELECT binding_ref FROM tasks WHERE id=c.task_id)",
                    (row["task_id"], lease_owner, _utc_now_ms())).fetchone()
                if len(paused) != 1 or claim is None or row["task_status"] != "INTERRUPTED":
                    raise TaskStoreError("quota_pause_requires_readmission")
                self._verify_quota_resume(row["task_id"])
                cur.execute("UPDATE quota_partial_checkpoints SET state='RESUMING' WHERE checkpoint_id=? AND state='PAUSED'", (paused[0][0],))
                cur.execute("UPDATE durable_runs SET recovery_classification='normal' WHERE run_id=?", (run_id,))
            elif cur.execute("SELECT 1 FROM quota_partial_checkpoints WHERE run_id=? AND state='RESUMING'", (run_id,)).fetchone():
                raise TaskStoreError("quota_resume_dispatch_ambiguous")
            task_status = row["task_status"]
            if require_interrupted and task_status != "INTERRUPTED":
                cur.execute("ROLLBACK")
                raise TaskStoreError(
                    f"durable_recover_wrong_task_status:{run_id}:"
                    f"expected=INTERRUPTED:actual={task_status}"
                )
            if row["orchestration_mode"] not in ("sequential_team", "single"):
                cur.execute("ROLLBACK")
                raise TaskStoreError(
                    f"durable_recover_wrong_orchestration_mode:{run_id}:"
                    f"actual={row['orchestration_mode']}"
                )
            if row["executor_kind"] not in ("opencode", "deterministic_fixture", "codex", "claude_code"):
                cur.execute("ROLLBACK")
                raise TaskStoreError(
                    f"durable_recover_wrong_executor_kind:{run_id}:"
                    f"actual={row['executor_kind']}"
                )
            recovery_class = row["recovery_classification"]
            allowed_recovery = ("orphan_stale_lease", "interrupted", "recovering")
            all_recovery = allowed_recovery + ("normal",)
            if require_interrupted:
                if recovery_class not in allowed_recovery:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(
                        f"durable_recover_invalid_recovery_classification:{run_id}:"
                        f"actual={recovery_class}"
                    )
            else:
                if recovery_class not in all_recovery:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(
                        f"durable_recover_invalid_recovery_classification:{run_id}:"
                        f"actual={recovery_class}"
                    )
            existing_epoch = int(row["lease_epoch"])
            new_epoch = existing_epoch + 1
            now_ms = _utc_now_ms()
            now = _utc_now()
            cur.execute(
                "UPDATE durable_runs SET "
                "lease_owner = ?, lease_epoch = ?, heartbeat_at_ms = ?, "
                "lease_expiry_ms = ?, updated_at = ? "
                "WHERE run_id = ? AND lease_epoch = ?",
                (lease_owner, new_epoch, now_ms, now_ms + expiry_ms, now, run_id, existing_epoch),
            )
            if cur.rowcount == 0:
                cur.execute("ROLLBACK")
                raise TaskStoreError(
                    f"durable_recover_lease_changed:{run_id}:"
                    f"epoch={existing_epoch}"
                )
            if require_interrupted:
                cur.execute(
                    "UPDATE tasks SET status = 'RUNNING', updated_at = ? "
                    "WHERE id = ? AND status = 'INTERRUPTED'",
                    (now, row["task_id"]),
                )
                if cur.rowcount == 0:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(
                        f"durable_recover_task_not_interrupted:{row['task_id']}"
                    )
            cur.execute("COMMIT")
            row2 = cur.execute(
                "SELECT * FROM durable_runs WHERE run_id = ?", (run_id,),
            ).fetchone()
            return self._lease_handle_from_row(row2)
        except TaskStoreError:
            if self._conn.in_transaction:
                cur.execute("ROLLBACK")
            raise
        except Exception as exc:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise TaskStoreError(
                f"recover_durable_lease_failed:{exc}"
            ) from exc
    @staticmethod
    def _external_operation_key_exists(
        reader: sqlite3.Connection | sqlite3.Cursor, idempotency_key: str
    ) -> bool:
        # The key alone is authoritative; any existing state (or digest conflict)
        # prevents rerunning the same call.
        return reader.execute(
            "SELECT 1 FROM durable_external_operations WHERE idempotency_key = ? LIMIT 1",
            (idempotency_key,),
        ).fetchone() is not None

    def single_dispatch_resume_blocker(self, task_id: str, run: DurableRunObservation) -> str:
        """Read known manual-resume blockers without taking a write lease."""
        with self._lock:
            if run.recovery_classification == "quota_wait":
                return "QUOTA_RESUME_REQUIRES_READMISSION"
            for state, reason in (
                ("PAUSED", "QUOTA_RESUME_REQUIRES_READMISSION"),
                ("RESUMING", "QUOTA_RESUME_ALREADY_STARTED"),
            ):
                if self._conn.execute(
                    "SELECT 1 FROM quota_partial_checkpoints WHERE run_id = ? AND state = ? LIMIT 1",
                    (run.run_id, state),
                ).fetchone() is not None:
                    return reason
            if self._external_operation_key_exists(
                self._conn, _single_dispatch_idempotency_key(task_id, run.execution_id),
            ):
                return "SINGLE_DISPATCH_RECEIPT_EXISTS"
            return ""

    def _external_operation_prevents_dispatch(
        self, idempotency_key: str, request_digest: str,
        run_id: str = "", owner: str = "", epoch: int = 0,
    ) -> bool:
        """Return True if dispatch should be prevented (operation already exists/succeeded).

        Validates run_id + owner + epoch under the same lock as the query.
        """
        with self._lock:
            if not idempotency_key:
                return False
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                if run_id:
                    run_row = cur.execute(
                        "SELECT lease_owner, lease_epoch FROM durable_runs WHERE run_id = ?",
                        (run_id,),
                    ).fetchone()
                    if run_row is None:
                        cur.execute("ROLLBACK")
                        return False
                    if (
                        int(run_row["lease_epoch"]) != epoch
                        or run_row["lease_owner"] != owner
                    ):
                        cur.execute("ROLLBACK")
                        return False
                recorded = self._external_operation_key_exists(cur, idempotency_key)
                cur.execute("COMMIT")
                return recorded
            except Exception:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                return False

    def _record_external_operation(
        self,
        *,
        operation_key: str,
        idempotency_key: str,
        request_digest: str,
        run_id: str = "",
        task_id: str = "",
        owner: str = "",
        epoch: int = 0,
        require_new: bool = False,
    ) -> Any:
        """Record an external operation BEFORE dispatch.

        Validates run_id + owner + epoch under the same lock as the INSERT.
        With ``require_new`` the caller must win the reservation: an existing
        identical row raises ``external_operation_already_recorded`` instead of
        being replayed, so only the inserting caller may dispatch.
        """
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                if run_id:
                    run_row = cur.execute(
                        "SELECT lease_owner, lease_epoch FROM durable_runs WHERE run_id = ?",
                        (run_id,),
                    ).fetchone()
                    if run_row is None:
                        cur.execute("ROLLBACK")
                        raise TaskStoreError(f"durable_run_not_found:{run_id}")
                    if (
                        int(run_row["lease_epoch"]) != epoch
                        or run_row["lease_owner"] != owner
                    ):
                        cur.execute("ROLLBACK")
                        raise TaskStoreError(
                            f"lease_fenced_external_op:{run_id}:"
                            f"owner={owner}:epoch={epoch} "
                            f"current_owner={run_row['lease_owner']}:"
                            f"current_epoch={run_row['lease_epoch']}"
                        )
                existing_rows = cur.execute(
                    "SELECT * FROM durable_external_operations "
                    "WHERE idempotency_key = ? "
                    "ORDER BY created_at ASC LIMIT 2",
                    (idempotency_key,),
                ).fetchall()
                if len(existing_rows) > 1:
                    # Historical duplicate rows: fail closed, touch nothing.
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(
                        f"external_operation_idempotency_ambiguous:{idempotency_key}"
                    )
                if existing_rows:
                    existing = dict(existing_rows[0])
                    mismatched = [
                        name for name, requested in (
                            ("request_digest", request_digest),
                            ("operation_key", operation_key),
                            ("run_id", run_id),
                            ("task_id", task_id),
                        )
                        if existing[name] != requested
                    ]
                    if mismatched:
                        cur.execute("ROLLBACK")
                        raise TaskStoreError(
                            f"external_operation_idempotency_conflict:"
                            f"{idempotency_key}:{','.join(mismatched)}"
                        )
                    if require_new:
                        cur.execute("ROLLBACK")
                        raise TaskStoreError(
                            f"external_operation_already_recorded:"
                            f"{idempotency_key}:{existing['state']}"
                        )
                    cur.execute("COMMIT")
                    return _row_to_external_operation(existing)
                now = _utc_now()
                op_id = f"op-{_short_uuid()}"
                cur.execute(
                    "INSERT INTO durable_external_operations "
                    "(operation_id, run_id, task_id, operation_key, idempotency_key, "
                    "request_digest, state, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)",
                    (op_id, run_id, task_id, operation_key, idempotency_key, request_digest, now, now),
                )
                cur.execute("COMMIT")
                row = cur.execute(
                    "SELECT * FROM durable_external_operations WHERE operation_id = ?",
                    (op_id,),
                ).fetchone()
                return _row_to_external_operation(dict(row))
            except TaskStoreError:
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise TaskStoreError(
                    f"record_external_operation_failed:{exc}"
                ) from exc

    def _reconcile_external_operation(
        self,
        *,
        operation_id: str,
        external_operation_id: str,
        result_state: str,
        run_id: str = "",
        owner: str = "",
        epoch: int = 0,
    ) -> Any:
        """Reconcile an external operation with the result of a dispatch.

        Validates run_id + owner + epoch under the same lock as the UPDATE.
        Only PENDING may transition; terminal rows are immutable.
        """
        if result_state not in ("success", "failure"):
            raise TaskStoreError(
                f"invalid_external_operation_result_state:{result_state}"
            )
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                if run_id:
                    run_row = cur.execute(
                        "SELECT lease_owner, lease_epoch FROM durable_runs WHERE run_id = ?",
                        (run_id,),
                    ).fetchone()
                    if run_row is None:
                        cur.execute("ROLLBACK")
                        raise TaskStoreError(f"durable_run_not_found:{run_id}")
                    if (
                        int(run_row["lease_epoch"]) != epoch
                        or run_row["lease_owner"] != owner
                    ):
                        cur.execute("ROLLBACK")
                        raise TaskStoreError(
                            f"lease_fenced_external_op_reconcile:{run_id}:"
                            f"owner={owner}:epoch={epoch} "
                            f"current_owner={run_row['lease_owner']}:"
                            f"current_epoch={run_row['lease_epoch']}"
                        )
                if run_id:
                    row = cur.execute(
                        "SELECT * FROM durable_external_operations WHERE operation_id = ? "
                        "AND run_id = ?",
                        (operation_id, run_id),
                    ).fetchone()
                else:
                    row = cur.execute(
                        "SELECT * FROM durable_external_operations WHERE operation_id = ?",
                        (operation_id,),
                    ).fetchone()
                if row is None:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(f"external_operation_not_found:{operation_id}")
                target_state = "SUCCESS" if result_state == "success" else "RECONCILED"
                if row["state"] != "PENDING":
                    # Terminal receipts are immutable: only an exact replay of
                    # the same result and provider ID is accepted, unchanged.
                    if (
                        row["state"] == target_state
                        and row["result_state"] == result_state
                        and row["external_operation_id"] == external_operation_id
                    ):
                        cur.execute("ROLLBACK")
                        return _row_to_external_operation(dict(row))
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(
                        f"external_operation_terminal_conflict:{operation_id}:"
                        f"state={row['state']}:result={row['result_state']} "
                        f"requested={result_state}"
                    )
                updated_count = cur.execute(
                    "UPDATE durable_external_operations SET "
                    "external_operation_id = ?, result_state = ?, "
                    "state = ?, updated_at = ? "
                    "WHERE operation_id = ? AND state = 'PENDING'",
                    (
                        external_operation_id, result_state, target_state,
                        _utc_now(), operation_id,
                    ),
                ).rowcount
                if updated_count != 1:
                    cur.execute("ROLLBACK")
                    raise TaskStoreError(
                        f"external_operation_terminal_conflict:{operation_id}"
                    )
                cur.execute("COMMIT")
                updated = cur.execute(
                    "SELECT * FROM durable_external_operations WHERE operation_id = ?",
                    (operation_id,),
                ).fetchone()
                return _row_to_external_operation(dict(updated))
            except TaskStoreError:
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise TaskStoreError(
                    f"reconcile_external_operation_failed:{exc}"
                ) from exc

    @_with_store_lock
    def _reconcile_expired_runs(
        self,
        *,
        now_ms: int,
        max_age_ms: int,
        live_owner: str = "",
        live_task_ids: Any = (),
    ) -> tuple[dict[str, Any], ...]:
        """Reconcile expired leases to INTERRUPTED and ownerless preparation to FAILED.

        For each candidate stale run, re-checks expiry/epoch/task_status
        inside a BEGIN IMMEDIATE transaction. Only interrupts if the run
        is STILL expired and STILL in the same observed stale epoch/state.

        If heartbeat renewed the lease: NO OP.
        If another worker already owns a newer epoch: NO OP.
        If another reconciler already handled it: NO OP.

        This guarantees exactly one interruption event per stale run, even
        when two reconcilers run concurrently.
        """
        runs = self._conn.execute(
            "SELECT dr.*, t.status as task_status FROM durable_runs dr "
            "JOIN tasks t ON t.id = dr.task_id "
            "WHERE ((dr.lease_expiry_ms > 0 "
            "AND dr.lease_expiry_ms < ?) OR "
            "(t.status = 'PREPARING_WORKSPACE' AND dr.lease_owner = '')) "
            "AND t.status IN ('PREPARING_WORKSPACE', 'RUNNING', "
            "'RUNNING_FIXTURE', 'VALIDATING') "
            "ORDER BY dr.created_at ASC",
            (now_ms,),
        ).fetchall()
        records: list[dict[str, Any]] = []
        live = frozenset(live_task_ids or ())
        for row in runs:
            run_id = row["run_id"]
            task_id = row["task_id"]
            task_status = row["task_status"]
            if live_owner and row["lease_owner"] == live_owner and task_id in live:
                # This process's own executor is still running it: an expiry here means the
                # machine slept past the lease, not that the run was orphaned (#1321). Its
                # heartbeat renews the lease on wake.
                continue
            if task_status in {"RUNNING", "VALIDATING"}:
                from .local_drafts import desktop_owns_recovery
                if desktop_owns_recovery(self, task_id):
                    continue
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                recheck = cur.execute(
                    "SELECT dr.lease_expiry_ms, dr.lease_epoch, dr.lease_owner, "
                    "dr.recovery_classification, t.status as task_status2 "
                    "FROM durable_runs dr "
                    "JOIN tasks t ON t.id = dr.task_id "
                    "WHERE dr.run_id = ?",
                    (run_id,),
                ).fetchone()
                if recheck is None:
                    cur.execute("ROLLBACK")
                    continue
                current_expiry = int(recheck["lease_expiry_ms"])
                orphaned = (
                    recheck["task_status2"] == "PREPARING_WORKSPACE"
                    and not recheck["lease_owner"]
                )
                if (int(recheck["lease_epoch"]) != int(row["lease_epoch"])
                        or recheck["lease_owner"] != row["lease_owner"]):
                    cur.execute("ROLLBACK")
                    continue
                if not orphaned and current_expiry >= now_ms:
                    cur.execute("ROLLBACK")
                    continue
                current_status = recheck["task_status2"]
                if current_status not in (
                    "PREPARING_WORKSPACE", "RUNNING",
                    "RUNNING_FIXTURE", "VALIDATING",
                ):
                    cur.execute("ROLLBACK")
                    continue
                try:
                    pre_dispatch = (not orphaned and current_status == "PREPARING_WORKSPACE"
                                    and pre_dispatch_interruption(cur.connection, self.get_task(task_id),
                                                                  now_ms=now_ms))
                except TaskStoreError:
                    pre_dispatch = False  # unreadable: the INTERRUPTED path below, as before
                if pre_dispatch:
                    # A host restart stopped preparation before anything was dispatched
                    # (2026-11-17): resume has no reconstruction path for such a run, so it
                    # is closed as a host fault that the goal's retry path replaces.
                    fenced = cur.execute(
                        "UPDATE durable_runs SET recovery_classification = 'orphan_stale_lease', "
                        "lease_owner = '', interrupted_at = ?, updated_at = ? "
                        "WHERE run_id = ? AND lease_owner = ? AND lease_epoch = ? AND lease_expiry_ms < ? "
                        "AND recovery_classification IN ('normal', 'orphan_stale_lease')",
                        (_utc_now(), _utc_now(), run_id, row["lease_owner"], int(row["lease_epoch"]),
                         now_ms)).rowcount
                    closed = fenced and cur.execute(
                        "UPDATE tasks SET status = 'FAILED', failure_classification = ?, failure_detail = ?, "
                        "failure_at = ?, updated_at = ? WHERE id = ? AND status = 'PREPARING_WORKSPACE'",
                        (ORPHANED_PREPARATION, ORPHANED_PREPARATION, _utc_now(), _utc_now(),
                         task_id)).rowcount
                    if not closed:
                        cur.execute("ROLLBACK")
                        continue
                    cur.execute(
                        "INSERT INTO task_events "
                        "(id, task_id, type, timestamp, title, description, raw_log, metadata) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (f"event-{task_id}-{_short_uuid()}", task_id, "EXECUTOR_FINISHED",
                         _utc_now(), "Orphaned preparation failed",
                         "lease expired before anything was dispatched", "",
                         json_dumps_stable({"run_id": run_id, "failure_classification": ORPHANED_PREPARATION,
                                            "previous_status": task_status,
                                            "lease_owner": row["lease_owner"],
                                            "lease_epoch": int(row["lease_epoch"])})),
                    )
                    cur.execute("COMMIT")
                    records.append({"run_id": run_id, "task_id": task_id,
                                    "previous_status": task_status,
                                    "recovery_classification": ORPHANED_PREPARATION})
                    continue
                if orphaned:
                    cur.execute(
                        "UPDATE tasks SET status = 'FAILED', "
                        "failure_classification = 'orphaned_preparation', "
                        "failure_detail = 'orphaned_preparation', updated_at = ? WHERE id = ?",
                        (_utc_now(), task_id),
                    )
                    cur.execute(
                        "INSERT INTO task_events "
                        "(id, task_id, type, timestamp, title, description, raw_log, metadata) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (f"event-{task_id}-{_short_uuid()}", task_id, "EXECUTOR_FINISHED",
                         _utc_now(), "Orphaned preparation failed", "orphaned_preparation",
                         "", json_dumps_stable({"run_id": run_id})),
                    )
                    cur.execute("COMMIT")
                    records.append({"run_id": run_id, "task_id": task_id,
                                    "previous_status": task_status,
                                    "recovery_classification": "orphaned_preparation"})
                    continue
                cur.execute(
                    "UPDATE durable_runs SET "
                    "recovery_classification = 'orphan_stale_lease', "
                    "lease_owner = '', "
                    "interrupted_at = ?, updated_at = ? "
                    "WHERE run_id = ? "
                    "AND lease_expiry_ms < ? "
                    "AND recovery_classification IN ('normal', 'orphan_stale_lease')",
                    (_utc_now(), _utc_now(), run_id, now_ms),
                )
                if cur.rowcount == 0:
                    cur.execute("ROLLBACK")
                    continue
                cur.execute(
                    "UPDATE tasks SET status = 'INTERRUPTED', "
                    "updated_at = ? "
                    "WHERE id = ? AND status IN (?, ?, ?, ?)",
                    (_utc_now(), task_id,
                     "PREPARING_WORKSPACE", "RUNNING",
                     "RUNNING_FIXTURE", "VALIDATING"),
                )
                if cur.rowcount == 0:
                    cur.execute("ROLLBACK")
                    continue
                cur.execute(
                    "INSERT INTO task_events "
                    "(id, task_id, type, timestamp, title, description, raw_log, metadata) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        f"event-{task_id}-{_short_uuid()}",
                        task_id, "EXECUTOR_FINISHED",
                        _utc_now(), "Durable run interrupted",
                        "lease expired, reconciled to INTERRUPTED",
                        "",
                        json_dumps_stable({
                            "run_id": run_id,
                            "recovery_classification": "orphan_stale_lease",
                            "previous_status": task_status,
                        }),
                    ),
                )
                cur.execute("COMMIT")
                records.append({
                    "run_id": run_id,
                    "task_id": task_id,
                    "previous_status": task_status,
                    "recovery_classification": "orphan_stale_lease",
                })
            except Exception:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                continue
        return tuple(records)

    def _lease_handle_from_row(self, row: sqlite3.Row) -> Any:
        cols = set(row.keys())
        return LeaseHandle(
            run_id=row["run_id"],
            task_id=row["task_id"],
            execution_id=row["execution_id"],
            owner=row["lease_owner"],
            epoch=int(row["lease_epoch"]),
            expiry_ms=int(row["lease_expiry_ms"]),
            worktree_path=row["worktree_path"],
            repository_base_sha=row["repository_base_sha"],
            checkpoint_db_path=row["checkpoint_db_path"] if "checkpoint_db_path" in cols else "",
        )

    # ------------------------------------------------------------------
    # Fenced durable-path Task/business mutations
    # ------------------------------------------------------------------

    @_with_store_lock
    def _fenced_transition_to(
        self,
        run_id: str,
        task_id: str,
        status: str,
        owner: str,
        epoch: int,
    ) -> Task:
        """SQLite-atomic: validate lease owner+epoch AND perform status transition
        under ONE BEGIN IMMEDIATE transaction. No TOCTOU window across processes."""
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._fenced_validate_lease(cur, run_id, owner, epoch)
            if status not in TASK_STATUS_ORDER:
                cur.execute("ROLLBACK")
                raise TaskStoreError(f"invalid_status:{status}")
            current_row = cur.execute(
                "SELECT status FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            if current_row is None:
                cur.execute("ROLLBACK")
                raise TaskStoreError(f"task_not_found:{task_id}")
            current_status = current_row["status"]
            if current_status == status:
                cur.execute("COMMIT")
                return self.get_task(task_id)
            allowed = TRANSITION_RULES.get(current_status, ())
            if status not in allowed:
                cur.execute("ROLLBACK")
                raise InvalidTransitionError(
                    f"invalid_transition:{current_status}->{status} allowed={allowed}"
                )
            if current_status in TERMINAL_STATUSES:
                cur.execute("ROLLBACK")
                raise InvalidTransitionError(f"terminal_status:{current_status}")
            cur.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                (status, _utc_now(), task_id),
            )
            cur.execute("COMMIT")
            return self.get_task(task_id)
        except (TaskStoreError, InvalidTransitionError):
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
            raise TaskStoreError(
                f"fenced_transition_to_failed:{exc}"
            ) from exc

    @_with_store_lock
    def _fenced_set_changed_files(
        self,
        run_id: str,
        task_id: str,
        files: Sequence[Mapping[str, Any]],
        owner: str,
        epoch: int,
    ) -> Task:
        """SQLite-atomic fenced set_changed_files."""
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._fenced_validate_lease(cur, run_id, owner, epoch)
            cur.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone()
            cur.execute("DELETE FROM task_changed_files WHERE task_id = ?", (task_id,))
            for f in files:
                cur.execute(
                    "INSERT INTO task_changed_files "
                    "(task_id, path, status, additions, deletions, diff_digest) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        task_id,
                        str(f.get("path", "")),
                        str(f.get("status", "modified")),
                        int(f.get("additions", 0)),
                        int(f.get("deletions", 0)),
                        str(f.get("diff_digest", "")),
                    ),
                )
            cur.execute(
                "UPDATE tasks SET updated_at = ? WHERE id = ?",
                (_utc_now(), task_id),
            )
            cur.execute("COMMIT")
            return self.get_task(task_id)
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
            raise TaskStoreError(
                f"fenced_set_changed_files_failed:{exc}"
            ) from exc

    @_with_store_lock
    def _fenced_add_event(
        self,
        run_id: str,
        task_id: str,
        *,
        event_type: str,
        title: str,
        description: str = "",
        raw_log: str = "",
        metadata: Mapping[str, Any] | None = None,
        owner: str,
        epoch: int,
    ) -> TaskEvent:
        """SQLite-atomic fenced add_event."""
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._fenced_validate_lease(cur, run_id, owner, epoch)
            cur.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone()
            event = self._insert_task_event(
                cur, task_id=task_id, event_type=event_type, title=title,
                description=description, raw_log=raw_log, metadata=metadata,
            )
            cur.execute(
                "UPDATE tasks SET updated_at = ? WHERE id = ?",
                (event.timestamp, task_id),
            )
            cur.execute("COMMIT")
            return event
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
            raise TaskStoreError(
                f"fenced_add_event_failed:{exc}"
            ) from exc

    @_with_store_lock
    def _fenced_add_evidence(
        self,
        run_id: str,
        task_id: str,
        *,
        category: str,
        label: str,
        value: str,
        status: str,
        detail: str = "",
        raw_json_digest: str = "",
        owner: str,
        epoch: int,
    ) -> Task:
        """SQLite-atomic fenced add_evidence."""
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._fenced_validate_lease(cur, run_id, owner, epoch)
            cur.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone()
            ev_id = f"ev-{task_id}-{_short_uuid()}"
            cur.execute(
                "INSERT INTO task_evidence "
                "(id, task_id, category, label, value, status, detail, raw_json_digest) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ev_id, task_id, category, label, value, status, detail, raw_json_digest),
            )
            cur.execute(
                "UPDATE tasks SET updated_at = ? WHERE id = ?",
                (_utc_now(), task_id),
            )
            cur.execute("COMMIT")
            return self.get_task(task_id)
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
            raise TaskStoreError(
                f"fenced_add_evidence_failed:{exc}"
            ) from exc

    def _fenced_append_usage_observation(
        self,
        run_id: str,
        task_id: str,
        *,
        observation_id: str,
        execution_id: str,
        role: str,
        model_id: str,
        provider_id: str,
        source_kind: str,
        source_id: str,
        status: str,
        input_units: int | None = None,
        output_units: int | None = None,
        reasoning_units: int | None = None,
        cache_read_units: int | None = None,
        cache_write_units: int | None = None,
        cost_micro_units: int | None = None,
        owner: str,
        epoch: int,
    ) -> UsageObservation:
        """Atomically fence and append one sanitized usage observation."""

        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                self._fenced_validate_lease(cur, run_id, owner, epoch)
                bound = cur.execute(
                    "SELECT task_id FROM durable_runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if bound is None or bound["task_id"] != task_id:
                    raise TaskStoreError("fenced_usage_task_mismatch")
                result = self.append_usage_observation(
                    task_id,
                    observation_id=observation_id,
                    execution_id=execution_id,
                    role=role,
                    model_id=model_id,
                    provider_id=provider_id,
                    source_kind=source_kind,
                    source_id=source_id,
                    status=status,
                    input_units=input_units,
                    output_units=output_units,
                    reasoning_units=reasoning_units,
                    cache_read_units=cache_read_units,
                    cache_write_units=cache_write_units,
                    cost_micro_units=cost_micro_units,
                )
                cur.execute("COMMIT")
                return result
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
                raise TaskStoreError(
                    f"fenced_append_usage_failed:{type(exc).__name__}"
                ) from exc

    def _fenced_active_usage_reservation(
        self,
        run_id: str,
        task_id: str,
        *,
        owner: str,
        epoch: int,
    ) -> dict[str, int]:
        """Read a reservation only while the durable owner/epoch is current."""

        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN")
                self._fenced_validate_lease(cur, run_id, owner, epoch)
                bound = cur.execute(
                    "SELECT task_id FROM durable_runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if bound is None or bound["task_id"] != task_id:
                    raise TaskStoreError("fenced_usage_task_mismatch")
                result = self.active_usage_reservation(task_id)
                cur.execute("COMMIT")
                return result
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
                raise TaskStoreError(
                    f"fenced_usage_reservation_failed:{type(exc).__name__}"
                ) from exc

    def _fenced_active_usage_budget_snapshot(
        self,
        run_id: str,
        task_id: str,
        *,
        owner: str,
        epoch: int,
    ) -> dict[str, int]:
        """Read cumulative budget truth only for the current durable lease."""

        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN")
                self._fenced_validate_lease(cur, run_id, owner, epoch)
                bound = cur.execute(
                    "SELECT task_id FROM durable_runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if bound is None or bound["task_id"] != task_id:
                    raise TaskStoreError("fenced_usage_task_mismatch")
                result = self.active_usage_budget_snapshot(task_id)
                cur.execute("COMMIT")
                return result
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
                raise TaskStoreError(
                    f"fenced_usage_snapshot_failed:{type(exc).__name__}"
                ) from exc

    @_with_store_lock
    def _fenced_classify_failure(
        self,
        run_id: str,
        task_id: str,
        *,
        classification: str,
        detail: str = "",
        failure_reset_at: str = "",
        dispatch_phase: str = "",
        owner: str,
        epoch: int,
    ) -> Task:
        """SQLite-atomic fenced classify_failure."""
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._fenced_validate_lease(cur, run_id, owner, epoch)
            task_row = cur.execute(
                "SELECT status FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            if task_row is None:
                cur.execute("ROLLBACK")
                raise TaskStoreError(f"task_not_found:{task_id}")
            if task_row["status"] in TERMINAL_STATUSES:
                cur.execute("ROLLBACK")
                raise TaskStoreError(f"terminal_status:{task_row['status']}")
            target = "BLOCKED" if classification == "blocked" else "FAILED"
            cur.execute(
                "UPDATE tasks SET failure_classification = ?, failure_detail = ?, "
                "failure_reset_at = ?, failure_at = ?, status = ?, updated_at = ? WHERE id = ?",
                (classification, detail, failure_reset_at[:128], _utc_now(), target, _utc_now(), task_id),
            )
            now = _utc_now()
            event_id = f"event-{task_id}-{_short_uuid()}"
            event_meta: dict[str, Any] = {"failure_classification": classification, "detail": detail}
            if dispatch_phase in {"pre_prompt", "post_prompt"}:
                event_meta["dispatch_phase"] = dispatch_phase
            cur.execute(
                "INSERT INTO task_events "
                "(id, task_id, type, timestamp, title, description, raw_log, metadata) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    event_id, task_id, "EXECUTOR_FINISHED", now,
                    "Executor failed",
                    f"failure_classification={classification}",
                    "",
                    json_dumps_stable(event_meta),
                ),
            )
            cur.execute("COMMIT")
            return self.get_task(task_id)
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
            raise TaskStoreError(
                f"fenced_classify_failure_failed:{exc}"
            ) from exc

    @_with_store_lock
    def _fenced_set_task_validation(
        self,
        run_id: str,
        task_id: str,
        *,
        command_id: str,
        exit_code: int,
        output_digest: str,
        owner: str,
        epoch: int,
    ) -> Task:
        """SQLite-atomic fenced set_task_validation."""
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._fenced_validate_lease(cur, run_id, owner, epoch)
            cur.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone()
            cur.execute(
                "UPDATE tasks SET validation_command_id = ?, "
                "validation_exit_code = ?, validation_output_digest = ?, "
                "updated_at = ? WHERE id = ?",
                (command_id, exit_code, output_digest, _utc_now(), task_id),
            )
            cur.execute("COMMIT")
            return self.get_task(task_id)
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
            raise TaskStoreError(
                f"fenced_set_task_validation_failed:{exc}"
            ) from exc

    @_with_store_lock
    def _fenced_terminalize(
        self,
        run_id: str,
        task_id: str,
        *,
        terminal_status: str,
        validation_command_id: str,
        validation_exit_code: int,
        validation_output_digest: str,
        failure_classification: str,
        failure_detail: str,
        failure_reset_at: str = "",
        owner: str,
        epoch: int,
    ) -> Task:
        """SQLite-atomic fenced terminal publication."""
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._fenced_validate_lease(cur, run_id, owner, epoch)
            task_row = cur.execute(
                "SELECT status FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            if task_row is None:
                cur.execute("ROLLBACK")
                raise TaskStoreError(f"task_not_found:{task_id}")
            if task_row["status"] in TERMINAL_STATUSES:
                cur.execute("COMMIT")
                return self.get_task(task_id)
            if terminal_status not in TERMINAL_STATUSES:
                cur.execute("ROLLBACK")
                raise TaskStoreError(f"invalid_terminal_status:{terminal_status}")
            cur.execute(
                "UPDATE tasks SET "
                "validation_command_id = ?, validation_exit_code = ?, "
                "validation_output_digest = ?, failure_classification = ?, "
                "failure_detail = ?, failure_reset_at = ?, failure_at = ?, status = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    validation_command_id, validation_exit_code,
                    validation_output_digest, failure_classification,
                    failure_detail, failure_reset_at[:128], _utc_now(), terminal_status, _utc_now(), task_id,
                ),
            )
            cur.execute("COMMIT")
            return self.get_task(task_id)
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
            raise TaskStoreError(
                f"fenced_terminalize_failed:{exc}"
            ) from exc

    @staticmethod
    def _fenced_validate_lease(
        cur: Any, run_id: str, owner: str, epoch: int
    ) -> sqlite3.Row:
        """Validate owner+epoch under the caller's BEGIN IMMEDIATE transaction.

        Must be called AFTER BEGIN IMMEDIATE and BEFORE any mutation.
        Raises TaskStoreError on mismatch (caller must ROLLBACK).
        """
        row = cur.execute(
            "SELECT lease_owner, lease_epoch, task_id, execution_id, current_role, role_attempt, "
            "accepted_checkpoint FROM durable_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise TaskStoreError(f"durable_run_not_found:{run_id}")
        if int(row["lease_epoch"]) != epoch or row["lease_owner"] != owner:
            raise TaskStoreError(
                f"lease_fenced:{run_id}:owner={owner}:epoch={epoch} "
                f"current_owner={row['lease_owner']}:"
                f"current_epoch={row['lease_epoch']}"
            )
        return row

class LeaseHandle:
    """Immutable lease handle returned by durable lease operations."""
    __slots__ = (
        "run_id", "task_id", "execution_id", "owner", "epoch",
        "expiry_ms", "worktree_path", "repository_base_sha",
        "checkpoint_db_path",
    )
    def __init__(
        self,
        *,
        run_id: str,
        task_id: str,
        execution_id: str,
        owner: str,
        epoch: int,
        expiry_ms: int,
        worktree_path: str,
        repository_base_sha: str,
        checkpoint_db_path: str = "",
    ) -> None:
        self.run_id = run_id
        self.task_id = task_id
        self.execution_id = execution_id
        self.owner = owner
        self.epoch = epoch
        self.expiry_ms = expiry_ms
        self.worktree_path = worktree_path
        self.repository_base_sha = repository_base_sha
        self.checkpoint_db_path = checkpoint_db_path


@dataclass(frozen=True)
class DurableRunObservation:
    """Non-sensitive durable facts exposed to read-only projections."""

    run_id: str
    execution_id: str
    current_role: str
    role_attempt: int
    accepted_checkpoint: str
    heartbeat_at_ms: int
    lease_expiry_ms: int
    recovery_classification: str
    interrupted_at: str
    updated_at: str


class DurableCheckpoint:
    """Immutable durable checkpoint record."""
    __slots__ = (
        "checkpoint_id", "run_id", "checkpoint_name",
        "artifact_digest", "role_attempt", "created_at",
    )
    def __init__(
        self,
        *,
        checkpoint_id: str,
        run_id: str,
        checkpoint_name: str,
        artifact_digest: str,
        role_attempt: int,
        created_at: str,
    ) -> None:
        self.checkpoint_id = checkpoint_id
        self.run_id = run_id
        self.checkpoint_name = checkpoint_name
        self.artifact_digest = artifact_digest
        self.role_attempt = role_attempt
        self.created_at = created_at


# ---------------------------------------------------------------------------
# Durable run row helpers
# ---------------------------------------------------------------------------

_ACCEPTED_CHECKPOINTS = frozenset({
    "PRE_PLANNER", "POST_PLANNER", "POST_CODER",
    "POST_REVIEWER", "POST_VALIDATION",
})
_CHECKPOINT_INDEX: dict[str, int] = {
    "PRE_PLANNER": 0, "POST_PLANNER": 1, "POST_CODER": 2,
    "POST_REVIEWER": 3, "POST_VALIDATION": 4,
}

def _checkpoint_to_role(checkpoint_name: str) -> str:
    role_map = {
        "PRE_PLANNER": "planner",
        "POST_PLANNER": "coder",
        "POST_CODER": "reviewer",
        "POST_REVIEWER": "verifier",
        "POST_VALIDATION": "complete",
    }
    return role_map.get(checkpoint_name, "")


def _row_to_durable_run(row: sqlite3.Row) -> Any:
    from dataclasses import dataclass
    cols = set(row.keys())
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
    return DurableRun(
        run_id=row["run_id"],
        task_id=row["task_id"],
        execution_id=row["execution_id"],
        execution_authority_sha=row["execution_authority_sha"] if "execution_authority_sha" in cols else "",
        planning_sha=row["planning_sha"] if "planning_sha" in cols else "",
        repository_base_sha=row["repository_base_sha"],
        worktree_path=row["worktree_path"],
        worktree_head_sha=row["worktree_head_sha"] if "worktree_head_sha" in cols else "",
        worktree_prepared_at=row["worktree_prepared_at"] if "worktree_prepared_at" in cols else "",
        current_role=row["current_role"],
        role_attempt=int(row["role_attempt"]),
        accepted_checkpoint=row["accepted_checkpoint"],
        planner_handoff_digest=row["planner_handoff_digest"],
        coder_product_diff_digest=row["coder_product_diff_digest"],
        reviewer_handoff_digest=row["reviewer_handoff_digest"],
        partial_coder_diff_digest=row["partial_coder_diff_digest"] if "partial_coder_diff_digest" in cols else "",
        validation_command_id=row["validation_command_id"],
        validation_exit_code=row["validation_exit_code"],
        validation_output_digest=row["validation_output_digest"],
        lease_owner=row["lease_owner"],
        lease_epoch=int(row["lease_epoch"]),
        heartbeat_at_ms=int(row["heartbeat_at_ms"]),
        lease_expiry_ms=int(row["lease_expiry_ms"]),
        checkpoint_db_path=row["checkpoint_db_path"] if "checkpoint_db_path" in cols else "",
        recovery_classification=row["recovery_classification"],
        interrupted_at=row["interrupted_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_external_operation(row: dict[str, Any]) -> Any:
    from dataclasses import dataclass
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
    return ExternalOperation(
        operation_id=row["operation_id"],
        operation_key=row["operation_key"],
        idempotency_key=row["idempotency_key"],
        request_digest=row["request_digest"],
        state=row["state"],
        external_operation_id=row["external_operation_id"],
        result_state=row["result_state"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _checkpoint_rank_lookup(value: str) -> int:
    return _CHECKPOINT_INDEX.get(value, -1)


def json_dumps_stable(obj: Any) -> str:
    """Deterministic, compact JSON serialization for SQLite storage."""

    import json

    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def json_loads_stable(raw: str) -> Any:
    import json

    return json.loads(raw) if raw else {}
