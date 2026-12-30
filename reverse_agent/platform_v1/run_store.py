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
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, RLock
from typing import Any, Callable, Iterator, Mapping, Sequence

from .history_pagination import decode_cursor, encode_cursor, page_limit
from .run_store_locking import _with_store_lock as _with_store_lock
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
    "MODEL_UNAVAILABLE",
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
    "UNKNOWN",
})

# Reserved callback-owned diagnostic field; arbitrary metadata cannot impersonate it.
REPORTED_EVENT_TYPE_KEY = "_nerelan_reported_event_type"
MAX_REPORTED_EVENT_TYPE = 128


def normalize_task_event_type(value: Any, *, preserve_unrecognized: bool = False) -> str:
    """Recognize exact event codes; incomplete or malformed codes cannot imply completion.

    A raw task history read may preserve an explicit unfamiliar historical code.
    Callback writers and derived Goal/Run views use the canonical set instead.
    """
    if isinstance(value, str) and value.strip() and (preserve_unrecognized or value in VALID_EVENT_TYPES):
        return value
    return "UNKNOWN"


def normalize_executor_callback_event(event: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Keep unknown observations and require an object-shaped metadata record."""
    raw_type = normalize_task_event_type(event.get("type"), preserve_unrecognized=True)
    event_type = normalize_task_event_type(raw_type)
    raw_metadata = event.get("metadata")
    # Neither SQLite callback path may persist non-object metadata; the
    # readers decode it as a mapping. A list of pairs is not a mapping either.
    metadata = dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {}
    metadata.pop(REPORTED_EVENT_TYPE_KEY, None)
    if raw_type != event_type:
        metadata[REPORTED_EVENT_TYPE_KEY] = (
            raw_type if len(raw_type) <= MAX_REPORTED_EVENT_TYPE
            else raw_type[:MAX_REPORTED_EVENT_TYPE - 1] + "…"
        )
    return event_type, metadata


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


USAGE_COUNTERS = ("input_units", "cache_read_units", "cache_write_units", "output_units", "reasoning_units")


def reported_usage_cost(row: Mapping[str, Any]) -> int | None:
    """Old OpenCode proxy rows used zero even when the price was unavailable."""
    status, cost = row.get("status"), row.get("cost_micro_units")
    if status not in {"OBSERVED", "PARTIAL"} or type(cost) is not int or cost < 0:
        return None
    if cost == 0 and row.get("source_kind") in {"assistant_message", "step_finish"}:
        if status != "OBSERVED" or any(type(row.get(k)) is not int or row[k] != 0 for k in USAGE_COUNTERS):
            return None
    return cost


@dataclass(frozen=True)
class ReportSelection:
    rows: tuple[UsageObservation, ...]
    unresolved: set[str]
    disputed_prices: set[str]
    partial_fees: int
    # An earlier step may be more expensive than its replacement message.
    # The difference protects a limit only. Never add it to a reported price.
    step_price_excess: int


def _covers_counts(total: UsageObservation, details: Sequence[UsageObservation]) -> bool:
    return (total.status == "OBSERVED" and all(r.status == "OBSERVED" for r in details)
            and all(sum(getattr(r, k) for r in details) == getattr(total, k) for k in USAGE_COUNTERS))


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


_DELIVERY_PRIVATE = ("LocalDeliveryIntent", "RefObservation", "LocalDeliveryResolution")
_DELIVERY_RESERVED = (*_DELIVERY_PRIVATE, "LocalDelivery")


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
    # Keep the receipt and its authority chain in one ordered SQL snapshot.
    records = conn.execute(
        "SELECT id,task_id,category,label,value,status,detail,raw_json_digest "
        "FROM task_evidence WHERE task_id=? ORDER BY seq",
        (row["id"],),
    ).fetchall()
    delivery = [r for r in records if r["category"] in _DELIVERY_RESERVED]
    hidden = _DELIVERY_RESERVED
    if delivery:
        from .delivery_intent import authoritative_receipt
        if authoritative_receipt(row, delivery):
            hidden = _DELIVERY_PRIVATE
    evidence = []
    for record in records:
        if record["category"] not in hidden:
            item = dict(record)
            del item["task_id"]
            evidence.append(item)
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


from .run_store_durable import TaskStoreDurableMixin
from .run_store_schema import init_task_store_schema, migrate_durable_runs_unique


class TaskStore(TaskStoreDurableMixin):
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
        init_task_store_schema(self._conn)

    def _migrate_durable_runs_unique(self) -> None:
        migrate_durable_runs_unique(self._conn)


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
                      types: tuple[str, ...] = (), include_id: bool = False) -> list[dict[str, Any]]:
        """Newest public events first, without the bulk per-action evidence rows.

        One indexed query, so a polled goal response never loads a task's
        whole event history. Include the existing event id only on request.
        """
        sql = ("SELECT type, title, description, timestamp, id FROM task_events "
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
                 "timestamp": row[3], **({"id": row[4]} if include_id else {})} for row in rows]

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

    @contextmanager
    def _validation_evidence_batch(self) -> Iterator[None]:
        """Never expose a prefix of successful commands without the final failure."""
        with self._lock:
            try:
                self._conn.execute("SAVEPOINT validation_evidence")
                try:
                    yield
                    self._conn.execute("RELEASE validation_evidence")
                except BaseException:
                    if self._conn.in_transaction:
                        self._conn.execute("ROLLBACK TO validation_evidence")
                        self._conn.execute("RELEASE validation_evidence")
                    raise
            except sqlite3.Error as exc:
                raise TaskStoreError("validation_evidence_persist_failed") from exc

    def local_delivery_state(self, task: Task) -> str:
        from .delivery_intent import state
        return state(self, task)

    def _reserve_local_delivery(self, task: Task, **fields: str) -> str | None:
        from .delivery_intent import reserve
        return reserve(self, task, **fields)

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
        if category in _DELIVERY_RESERVED:
            raise TaskStoreError("reserved_delivery_evidence")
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
                            "ConflictMergeBinding", "FunctionalContract", "LocalDraft", "LocalStart",
                            "MagpieReportedCredits"}:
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

    def select_report_usage(self, observations: Sequence[UsageObservation]) -> ReportSelection:
        """Keep quantity, price and claim evidence separate when replacing details by a total."""
        groups: dict[tuple[str, str], list[UsageObservation]] = {}
        for row in observations:
            groups.setdefault((row.task_id, row.execution_id), []).append(row)
        excluded: set[str] = set()
        unresolved: set[str] = set()
        disputed_prices: set[str] = set()
        partial_fees = 0
        step_price_excess = 0
        for group in groups.values():
            local = [r for r in group if r.source_kind in {"assistant_message", "step_finish"}]
            step_fees: dict[str, int] = {}
            complete_steps: set[str] = set()
            if {r.source_kind for r in local} == {"assistant_message", "step_finish"}:
                from .usage_ledger import accounting_rows

                # Parts and the whole message can arrive in separate writes.
                selected = accounting_rows(self, [vars(r) for r in local], {})
                kept = {r["id"] for r in selected}
                replaced: dict[tuple[str, str], list[UsageObservation]] = {}
                for r in local:
                    if r.id not in kept:
                        excluded.add(r.id)
                        replaced.setdefault((r.role, r.source_id.rpartition(":")[0]), []).append(r)
                local = [r for r in local if r.id in kept]
                # When both survived, the message was incomplete or its zero
                # contradicted a positive step. Count only the step subtotal.
                parts = {(r.role, r.source_id.rpartition(":")[0]) for r in local
                         if r.source_kind == "step_finish" and r.status != "UNKNOWN"}
                unresolved.update(r.id for r in local if r.source_kind == "assistant_message"
                                  and (r.role, r.source_id) in parts)
                for message in local:
                    steps = replaced.get((message.role, message.source_id))
                    if not steps or message.source_kind != "assistant_message":
                        continue
                    values = [price for step in steps if (price := reported_usage_cost(vars(step))) is not None]
                    if not values:
                        continue
                    subtotal = sum(values)
                    complete = len(values) == len(steps) and _covers_counts(message, steps)
                    charge = reported_usage_cost(vars(message))
                    if charge is None:
                        step_fees[message.id] = subtotal
                        partial_fees += subtotal
                        if complete:
                            complete_steps.add(message.id)
                    elif subtotal > charge or (complete and subtotal != charge):
                        disputed_prices.add(message.id)
                        step_price_excess += max(0, subtotal - charge)
            gateways = [r for r in group if r.role == "executor" and r.source_kind == "magpie_measured"]
            if not gateways:
                continue
            native = [r for r in group if r.role == "executor" and r.source_kind == "native_summary"]
            if native:
                # A reused native session does not identify the request.
                unresolved.update(r.id for r in [*native, *gateways])
                continue
            if not local:
                continue
            from .real_settlement import gateway_receipt_roles

            gateway = gateways[0]
            roles = gateway_receipt_roles(self, vars(gateway), [vars(r) for r in local]) if len(gateways) == 1 else set()
            covered = [r for r in local if r.role in roles]
            if roles == {"executor"} and not covered and all(r.role == "reviewer" for r in local):
                continue  # Only an independent review is beside the executor receipt.
            # A later message does not change the claim that produced its parts.
            claims = {(r.window_id, r.claim_epoch) for r in group if r.window_id and
                      (r is gateway or (r.role in roles and r.source_kind in {"assistant_message", "step_finish"}))}
            prices = [price for r in covered if (price := reported_usage_cost(vars(r))) is not None]
            known = sum(prices) + sum(step_fees.get(r.id, 0) for r in covered)
            complete = len(prices) + sum(r.id in complete_steps for r in covered) == len(covered)
            price = reported_usage_cost(vars(gateway))
            price_conflict = price is not None and (known > price or (complete and known != price))
            if (covered and roles == {r.role for r in covered}
                    and all(r.role in roles or (roles == {"executor"} and r.role == "reviewer") for r in local)
                    and len(claims) <= 1 and not price_conflict
                    and all(r.id not in unresolved and r.id not in disputed_prices for r in covered)
                    and _covers_counts(gateway, covered)):
                # Supplement the subtotal without reallocating any gateway price to a role.
                excluded.add(gateway.id)
                if price is not None:
                    partial_fees += price - known
            else:
                unresolved.update(r.id for r in gateways)
        return ReportSelection(tuple(r for r in observations if r.id not in excluded), unresolved,
                               disputed_prices, partial_fees, step_price_excess)

    def usage_summary(self, task_id: str, *, separate_overlapping_sources: bool = False) -> dict[str, Any]:
        if separate_overlapping_sources:
            with self._lock:
                selection = self.select_report_usage(self.list_usage_observations(task_id))
            observations, unresolved = selection.rows, selection.unresolved
            masked = frozenset(o.id for o in observations if o.id in unresolved and o.source_kind == "assistant_message")
            if unresolved - masked:
                groups: dict[str, list[UsageObservation]] = {
                    "native_summary": [], "magpie_measured": [], "other": [],
                }
                for o in observations:
                    source = o.source_kind if o.id in unresolved and o.id not in masked else "other"
                    groups[source].append(o)
                sources = []
                for source, rows in groups.items():
                    if not rows:
                        continue
                    breakdown = self._summarize_usage_observations(rows, masked, selection if source == "other" else None)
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
            return self._summarize_usage_observations(observations, masked, selection)
        return self._summarize_usage_observations(self.list_usage_observations(task_id))

    @staticmethod
    def _summarize_usage_observations(
        observations: Sequence[UsageObservation], masked: frozenset[str] = frozenset(),
        selection: ReportSelection | None = None,
    ) -> dict[str, Any]:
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
            if observation.status != "OBSERVED" or observation.id in masked:
                unknown += 1
                role_totals["unknown_observation_count"] += 1
                if observation.status == "UNKNOWN" or observation.id in masked:
                    continue
            # Proxy zero on token traffic is not confirmed cash. Missing
            # counters must not be promoted to measured zero either.
            cost = (None if selection and observation.id in selection.disputed_prices else observation.cost_micro_units)
            if cost is not None and (
                cost > 0 or (
                    cost == 0 and observation.status == "OBSERVED"
                    and all(getattr(observation, key) == 0 for key in totals
                            if key != "cost_micro_units")
                )
            ):
                known_costs += 1
            for key in totals:
                value = int((cost if key == "cost_micro_units" else getattr(observation, key)) or 0)
                totals[key] += value
                role_totals[key] += value
        partial_fees = selection.partial_fees if selection else 0
        totals["cost_micro_units"] += partial_fees
        return {
            "status": "USAGE_UNKNOWN" if unknown or not observations else "OBSERVED",
            "cost_coverage": (
                "partial" if partial_fees else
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
