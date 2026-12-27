"""SQLite schema initialization and migrations for TaskStore (R-A2 split of #1575)."""

from __future__ import annotations

import sqlite3
from typing import Any


def _task_store_error(message: str) -> Exception:
    from .run_store import TaskStoreError

    return TaskStoreError(message)


def init_task_store_schema(conn: Any) -> None:
    conn.executescript(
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
        row["name"] for row in conn.execute("PRAGMA table_info(tasks)")
    }
    for column in ("failure_reset_at", "failure_at"):
        if column not in task_columns:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
    if "binding_ref" not in task_columns:
        conn.execute(
            "ALTER TABLE tasks ADD COLUMN binding_ref TEXT NOT NULL DEFAULT ''"
        )
    if "orchestration_mode" not in task_columns:
        conn.execute(
            "ALTER TABLE tasks ADD COLUMN orchestration_mode TEXT NOT NULL DEFAULT 'single'"
        )
    # Per-binding hold reads (limit-hit #1553, liveness #1596) and the recent-attempt
    # scan stay index range reads as run history grows.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tasks_binding_updated ON tasks(binding_ref, updated_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_updated ON tasks(updated_at)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_task_evidence_task ON task_evidence(task_id)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_task_changed_files_task ON task_changed_files(task_id)")

    # Historical duplicate keys remain valid evidence against another dispatch.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_external_operations_idempotency_key "
        "ON durable_external_operations(idempotency_key)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_quota_partial_run_state "
        "ON quota_partial_checkpoints(run_id, state)")

    # Backfill run_id + task_id for any pre-existing external ops rows.
    _ext_cols = {
        row["name"] for row in conn.execute(
            "PRAGMA table_info(durable_external_operations)"
        )
    }
    if "run_id" not in _ext_cols:
        conn.execute(
            "ALTER TABLE durable_external_operations "
            "ADD COLUMN run_id TEXT NOT NULL DEFAULT ''"
        )
    if "task_id" not in _ext_cols:
        conn.execute(
            "ALTER TABLE durable_external_operations "
            "ADD COLUMN task_id TEXT NOT NULL DEFAULT ''"
        )

    run_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(durable_runs)")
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
            conn.execute(f"ALTER TABLE durable_runs ADD COLUMN {col} {dtype}")

    migrate_durable_runs_unique(conn)

def migrate_durable_runs_unique(conn: Any) -> None:
    """Enforce SQLite-level one durable run per Task.

    Historical DBs may contain duplicate durable_runs rows for a single
    task from pre-v5 application-level race conditions. We DO NOT silently
    keep newest, delete old rows, or repair. If duplicates exist, fail
    closed with an explicit store/schema error.

    On a clean schema, a UNIQUE INDEX on durable_runs(task_id) is created
    so every future acquisition path is schema-enforced.
    """
    try:
        dup = conn.execute(
            "SELECT task_id, COUNT(*) AS c FROM durable_runs "
            "GROUP BY task_id HAVING c > 1 LIMIT 1"
        ).fetchone()
    except sqlite3.OperationalError:
        return
    if dup is not None:
        raise _task_store_error(
            f"durable_run_task_uniqueness_violation:"
            f"task_id={dup['task_id']}:run_count={dup['c']}:"
            "historical_duplicate_runs_not_repaired_fail_closed"
        )
    try:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "idx_durable_runs_task_id ON durable_runs(task_id)"
        )
    except sqlite3.OperationalError as exc:
        raise _task_store_error(
            f"durable_run_unique_index_migration_failed:{exc}"
        ) from exc
