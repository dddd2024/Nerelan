"""Tests for #1597 / #1473: unified evidence-based PENDING reconciliation for local CLIs."""

from __future__ import annotations

import pytest

from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.goal_service import (
    HOST_VERSION_CHANGED,
    REFUSED_SECOND_DISPATCH,
    _abandoned_local_executions,
)
from reverse_agent.platform_v1.run_store import TaskStore


def _seed_pending(
    store: TaskStore,
    *,
    executor_kind: str = "codex",
    status: str = "INTERRUPTED",
    failure_classification: str = "",
    failure_detail: str = "",
    operation_key: str | None = None,
    external_operation_id: str = "",
    recovery_classification: str = "orphan_stale_lease",
    lease_expiry_ms: int = 0,
):
    PlatformControlStore(store)
    task = store.create_task(
        title="t",
        repository="dddd2024/Nerelan",
        executor_kind=executor_kind,
        binding_ref="b1",
    )
    run_id = f"run-{task.id}"
    op_key = operation_key if operation_key is not None else f"single-exec-{task.id}"
    with store._lock:
        store._conn.execute(
            "UPDATE tasks SET status=?, failure_classification=?, failure_detail=? WHERE id=?",
            (status, failure_classification, failure_detail, task.id),
        )
        store._conn.execute(
            "INSERT INTO durable_runs (run_id, task_id, execution_id, execution_authority_sha, planning_sha, "
            "worktree_path, lease_owner, lease_epoch, lease_expiry_ms, recovery_classification, created_at, updated_at) "
            "VALUES (?, ?, ?, 'sha', 'sha', 'F:/ws/t', ?, 1, ?, ?, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
            (run_id, task.id, task.execution_id, "owner-1" if lease_expiry_ms else "", lease_expiry_ms, recovery_classification),
        )
        store._conn.execute(
            "INSERT INTO durable_external_operations (operation_id, run_id, task_id, operation_key, "
            "idempotency_key, request_digest, state, external_operation_id, result_state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'dig', 'PENDING', ?, '', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
            (f"op-{task.id}", run_id, task.id, op_key, f"idem-{task.id}", external_operation_id),
        )
        store._conn.commit()
    return store.get_task(task.id)


@pytest.mark.parametrize("executor_kind", ["opencode", "codex", "claude_code"])
@pytest.mark.parametrize("status,cls,detail", [
    ("FAILED", HOST_VERSION_CHANGED, ""),
    ("INTERRUPTED", "", ""),
    ("FAILED", "ambiguous_external_operation", REFUSED_SECOND_DISPATCH),
])
def test_abandoned_local_executions_recognizes_all_local_clis_and_restart_states(tmp_path, executor_kind, status, cls, detail):
    store = TaskStore(str(tmp_path / "tasks.sqlite3"))
    try:
        task = _seed_pending(store, executor_kind=executor_kind, status=status,
                             failure_classification=cls, failure_detail=detail)
        rows = _abandoned_local_executions(store._conn, task)
        assert len(rows) == 1
        assert rows[0]["operation_key"] == f"single-exec-{task.id}"
    finally:
        store._conn.close()


def test_abandoned_local_executions_keeps_hold_for_review_remote_or_live_lease(tmp_path):
    store = TaskStore(str(tmp_path / "tasks.sqlite3"))
    try:
        # Review RPC must stay held
        t_rev = _seed_pending(store, executor_kind="codex", status="INTERRUPTED", operation_key="model_review_rpc")
        assert _abandoned_local_executions(store._conn, t_rev) == []

        # Non-empty external_operation_id must stay held
        t_ext = _seed_pending(store, executor_kind="claude_code", status="INTERRUPTED", external_operation_id="remote-123")
        assert _abandoned_local_executions(store._conn, t_ext) == []

        # Live lease must stay held
        t_live = _seed_pending(store, executor_kind="opencode", status="INTERRUPTED", lease_expiry_ms=9_999_999_999_000)
        assert _abandoned_local_executions(store._conn, t_live) == []

        # Non-orphan recovery classification must stay held
        t_norm = _seed_pending(store, executor_kind="codex", status="INTERRUPTED", recovery_classification="normal")
        assert _abandoned_local_executions(store._conn, t_norm) == []
    finally:
        store._conn.close()
