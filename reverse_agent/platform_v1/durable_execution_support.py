"""Fencing, callback, strict serde, and heartbeat helpers for durable execution (R-A2 split of #1575)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from .run_store import TaskEvent, TaskStore, TaskStoreError, normalize_executor_callback_event


def _de() -> Any:
    from . import durable_execution as de

    return de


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
                        or row["lease_expiry_ms"] <= _de()._utc_now_ms()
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
        except (TaskStoreError, _de().sqlite3.Error):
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
            except (TaskStoreError, _de().sqlite3.Error):
                pass
        return persist

    def __call__(self, task_id: str, event: dict[str, Any]) -> None:
        if self._forward is not None:
            self._forward(task_id, event)
            return
        try:
            event_type, metadata = normalize_executor_callback_event(event)
            persisted = self._store._fenced_add_event(
                self._run_id, self._task_id,
                event_type=event_type,
                title=event.get("title", "Executor event"),
                description=event.get("description", ""),
                raw_log=event.get("raw_log", ""),
                metadata=metadata,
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
            slept = (time.time() - last_wall) - (attempt_at - last_mono) >= _de().SUSPEND_GAP_SECONDS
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
                    and isinstance(cause, _de().sqlite3.OperationalError)
                    and isinstance(error_code, int)
                    and error_code & 0xff in {_de().sqlite3.SQLITE_BUSY, _de().sqlite3.SQLITE_LOCKED})
                if not transient:
                    code = str(exc).partition(":")[0]
                    self.stop_reason = code if code in {
                        "lease_fenced", "lease_expired", "durable_run_not_found"} else "heartbeat_error"
                    break
                failures += 1
                if failures >= _de().HEARTBEAT_STORAGE_MAX_FAILURES:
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
