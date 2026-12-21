"""SQLite schema initialization for PlatformControlStore (R-A2 split of #1575)."""

from __future__ import annotations

import sqlite3
from typing import Any


def init_control_store_schema(conn: sqlite3.Connection, lock: Any) -> None:
    from .control_store import OWNER_WINDOW_MODE
    with lock:
        conn.executescript(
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
        conn.execute("CREATE TABLE IF NOT EXISTS platform_conflict_repair_attempts (identity TEXT NOT NULL, authority TEXT NOT NULL, failure_reason TEXT NOT NULL DEFAULT '', rearmed_from TEXT NOT NULL DEFAULT '', PRIMARY KEY(identity, authority))")
        conn.execute("CREATE TABLE IF NOT EXISTS platform_quota_admissions (task_id TEXT PRIMARY KEY REFERENCES tasks(id), binding_ref TEXT NOT NULL, account_ref TEXT NOT NULL, evidence_json TEXT NOT NULL, need_json TEXT NOT NULL, small_task INTEGER NOT NULL, safety_buffer REAL NOT NULL, verdict_json TEXT NOT NULL DEFAULT '{}')")
        # Owner-approved standing window policies (Governance v2.1 D, #1310).
        conn.execute("CREATE TABLE IF NOT EXISTS platform_standing_windows (policy_id TEXT PRIMARY KEY, window_hours INTEGER NOT NULL, renew_until TEXT NOT NULL, status TEXT NOT NULL, stop_reason TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS platform_quota_observations (account_ref TEXT PRIMARY KEY, observed_at TEXT NOT NULL, evidence_json TEXT NOT NULL)")
        from .quota_resets import SCHEMA as QUOTA_RESET_SCHEMA
        for statement in QUOTA_RESET_SCHEMA:
            conn.execute(statement)
        conn.execute("CREATE TABLE IF NOT EXISTS platform_quota_calibrations (account_ref TEXT PRIMARY KEY, rates_json TEXT NOT NULL, evidence_json TEXT NOT NULL)")
        conn.execute(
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
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_platform_goal_planning_usage_goal "
            "ON platform_goal_planning_usage(goal_id, id)"
        )
        # When the attempt ended (#1300): routing reads planner failures as
        # availability evidence and needs their real time, not an estimate.
        planning_columns = {r["name"] for r in conn.execute(
            "PRAGMA table_info(platform_goal_planning_usage)")}
        for column in ("settled_at", "dispatch_lock_ref"):
            if column not in planning_columns:
                conn.execute(
                    f"ALTER TABLE platform_goal_planning_usage ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        quota_columns = {r["name"] for r in conn.execute("PRAGMA table_info(platform_budget_reservations)")}
        for column, definition in (("account_ref", "TEXT NOT NULL DEFAULT ''"), ("binding_ref", "TEXT NOT NULL DEFAULT ''"), ("quota_windows_json", "TEXT NOT NULL DEFAULT '{}'"), ("quota_state", "TEXT NOT NULL DEFAULT 'UNKNOWN'"), ("settlement_json", "TEXT NOT NULL DEFAULT '{}'"), ("estimate_json", "TEXT NOT NULL DEFAULT '{}'")):
            if column not in quota_columns:
                conn.execute(f"ALTER TABLE platform_budget_reservations ADD COLUMN {column} {definition}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_platform_quota_account ON platform_budget_reservations(account_ref, state)")
        window_columns = {
            row["name"]
            for row in conn.execute(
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
                conn.execute(
                    f"ALTER TABLE platform_autonomous_windows ADD COLUMN {column} {definition}"
                )
        conn.execute(
            "UPDATE platform_autonomous_windows SET cost_cohort_id = id "
            "WHERE cost_cohort_id = '' AND confirmation_mode = ? AND expires_at = ''",
            (OWNER_WINDOW_MODE,),
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_platform_window_delegation_slot "
            "ON platform_autonomous_windows(delegation_slot_id) WHERE delegation_slot_id <> ''"
        )
        receipt_columns = {row["name"] for row in conn.execute("PRAGMA table_info(platform_operation_receipts)")}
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
                conn.execute(f"ALTER TABLE platform_operation_receipts ADD COLUMN {column} {definition}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_platform_receipt_window_seq ON platform_operation_receipts(window_id, seq)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_platform_claim_window ON platform_coordinator_claims(window_id, task_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_platform_goal_window ON platform_goals(window_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_platform_event_task_time ON task_events(task_id, timestamp)")
