"""Agent Runs read-model contract tests: the view is derived from TaskStore,
goal links and publications, and mutating the store changes the view with no
read-model write path."""

from dataclasses import fields
from datetime import datetime, timedelta, timezone
import json

import pytest

from reverse_agent.platform_v1.autonomy import AutonomyService
from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.run_read_model import MAX_DETAIL_EVENTS, RunReadModel, _usage_evidence
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError


@pytest.fixture()
def read_model():
    store = TaskStore()
    control = PlatformControlStore(store)
    return RunReadModel(store=store, control_store=control), store, control


def _seed_goal_with_task(control, store, key: str):
    goal = control.create_goal(
        title=f"goal-{key}",
        objective="objective",
        repository="dddd2024/reverse-agent",
        idempotency_key=key,
    )
    task = store.create_task(
        title=f"task-{key}",
        repository="dddd2024/reverse-agent",
        executor_kind="deterministic_fixture",
    )
    control.link_goal_task(
        goal.id,
        goal_revision=1,
        plan_task_id="T001",
        task_id=task.id,
        dependencies=[],
        seq=0,
    )
    return goal, task


@pytest.mark.parametrize("with_detail", [False, True])
def test_quota_wait_is_a_pause_not_an_owner_action_after_reopen(tmp_path, with_detail):
    from reverse_agent.platform_v1.task_service import _map_task_to_frontend

    database = tmp_path / "paused.sqlite"
    store = TaskStore(database)
    control = PlatformControlStore(store)
    _, task = _seed_goal_with_task(control, store, "quota-view")
    note = '{"checkpoint_id":"example-checkpoint","state":"PAUSED"}' if with_detail else ""
    store._conn.execute(
        "UPDATE tasks SET status='QUOTA_WAIT', failure_classification=?, failure_detail=? WHERE id=?",
        ("quota_paused" if with_detail else "", note, task.id))
    store._conn.close()
    store = TaskStore(database)
    try:
        control = PlatformControlStore(store)
        now = datetime.now(timezone.utc) + timedelta(days=2)
        model = RunReadModel(store=store, control_store=control, clock=lambda: now)
        before = store._conn.total_changes
        listed, = model.list_runs()["runs"]
        detail = model.run_detail(task.id)
        for run in (listed, detail):
            assert run["status"] == run["state"] == "QUOTA_WAIT"
            assert run["liveness"] == run["liveness_detail"]["state"] == "WAITING"
            assert not run["liveness_detail"]["stale_reason"]
        assert detail["controls"]["cancel"]["availability"] == "UNAVAILABLE"
        assert detail["controls"]["resume"]["availability"] == "UNAVAILABLE"
        stored = store.get_task(task.id)
        ui = _map_task_to_frontend(vars(stored))
        assert ui["state"] == "QUOTA_WAIT" and ui["blocker"] == "quota_paused"
        assert ui["nextAction"] == "Check available quota before continuing"
        assert stored.failure_detail == note and "example-checkpoint" not in ui["blocker"]
        assert store._conn.total_changes == before
    finally:
        store._conn.close()


def test_listing_derives_from_task_store_with_goal_links(read_model) -> None:
    model, store, control = read_model
    goal, task = _seed_goal_with_task(control, store, "rm-list")
    result = model.list_runs()
    assert result["total"] == 1
    run = result["runs"][0]
    assert run["task_id"] == task.id
    assert run["status"] == "QUEUED"
    assert run["state"] == "WAITING_FOR_OWNER"
    assert run["goal_id"] == goal.id
    assert run["goal_title"] == "goal-rm-list"
    assert run["publication"] is None


def test_store_mutation_changes_run_view_without_read_model_writes(read_model) -> None:
    model, store, control = read_model
    _, task = _seed_goal_with_task(control, store, "rm-mut")
    assert model.list_runs()["runs"][0]["status"] == "QUEUED"

    changes_before = control._conn.total_changes
    store.set_state(task.id, "RUNNING")
    run = model.list_runs()["runs"][0]
    assert run["status"] == "RUNNING"
    assert run["state"] == "RUNNING"

    store.set_state(task.id, "VALIDATING")
    store.set_state(task.id, "READY_FOR_REVIEW")
    run = model.list_runs()["runs"][0]
    assert run["status"] == "READY_FOR_REVIEW"
    assert run["state"] == "READY_FOR_HUMAN"

    # Every change above came from TaskStore itself; the read model performed
    # zero writes of its own between the two observations.
    store_changes_for_read = control._conn.total_changes - changes_before
    before_second = control._conn.total_changes
    model.list_runs()
    model.run_detail(task.id)
    assert control._conn.total_changes == before_second
    assert store_changes_for_read >= 0


def test_publication_pr_link_is_derived(read_model) -> None:
    model, store, control = read_model
    _, task = _seed_goal_with_task(control, store, "rm-pub")
    control.upsert_publication(
        task_id=task.id,
        repository="dddd2024/reverse-agent",
        base_branch="main",
        branch="codex/demo",
        status="COMPLETE",
        request_digest="digest-1",
        commit_sha="abc123",
        pr_number=42,
        pr_url="https://github.com/dddd2024/reverse-agent/pull/42",
    )
    run = model.list_runs()["runs"][0]
    assert run["publication"] == {
        "status": "COMPLETE",
        "branch": "codex/demo",
        "pr_number": 42,
        "pr_url": "https://github.com/dddd2024/reverse-agent/pull/42",
        "commit_sha": "abc123",
    }
    assert run["stage"] == "PUBLISH"
    assert model.run_detail(task.id)["events"][0]["stage"] == "PLAN"


def test_detail_includes_timeline_and_changed_files(read_model) -> None:
    model, store, control = read_model
    _, task = _seed_goal_with_task(control, store, "rm-detail")
    store.set_changed_files(
        task.id,
        [{"path": "a.py", "status": "modified", "additions": 3, "deletions": 1}],
    )
    detail = model.run_detail(task.id)
    assert detail["task_id"] == task.id
    assert detail["events"][0]["type"] == "DISCOVERED"
    assert detail["changed_files"][0]["path"] == "a.py"


def test_unlinked_task_renders_with_empty_goal_fields(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(title="orphan", executor_kind="deterministic_fixture")
    run = model.list_runs()["runs"][0]
    assert run["task_id"] == task.id
    assert run["goal_id"] == ""
    assert run["goal_title"] == ""


def test_unknown_run_detail_fails_closed(read_model) -> None:
    model, _, _ = read_model
    with pytest.raises(TaskStoreError):
        model.run_detail("task-missing")


def test_run_read_model_exposes_no_write_api(read_model) -> None:
    """Structural contract: the read model offers only derived reads."""
    model, _, _ = read_model
    public = {
        name
        for name in dir(model)
        if not name.startswith("_") and callable(getattr(model, name))
    }
    # goal_timeline is a derived read over the same projections (no writes).
    assert public == {"list_runs", "run_detail", "goal_timeline"}


def test_durable_observation_is_bounded_and_read_only(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(
        title="bounded durable observation",
        executor_kind="opencode",
        orchestration_mode="sequential_team",
    )
    lease = store._acquire_durable_lease(
        task_id=task.id,
        execution_id=task.execution_id,
        lease_owner="obs-test",
        expiry_ms=60_000,
    )
    before = store._conn.total_changes
    observation = store.get_latest_durable_run_observation(task.id)
    assert store._conn.total_changes == before
    assert observation is not None
    assert {field.name for field in fields(observation)} == {
        "run_id", "execution_id", "current_role", "role_attempt",
        "accepted_checkpoint", "heartbeat_at_ms", "lease_expiry_ms",
        "recovery_classification", "interrupted_at", "updated_at",
    }
    assert not hasattr(observation, "worktree_path")
    assert not hasattr(observation, "checkpoint_db_path")
    assert model.list_runs()["total"] == 1
    assert store._get_durable_run(lease.run_id).run_id == observation.run_id


@pytest.mark.parametrize("scenario, reason", [
    ("no_receipt", ""),
    ("other_role", ""),
    ("other_execution", ""),
    ("quota_suffix", ""),
    ("other_run_quota", ""),
    ("pending", "SINGLE_DISPATCH_RECEIPT_EXISTS"),
    ("success", "SINGLE_DISPATCH_RECEIPT_EXISTS"),
    ("reconciled", "SINGLE_DISPATCH_RECEIPT_EXISTS"),
    ("unknown", "SINGLE_DISPATCH_RECEIPT_EXISTS"),
    ("historical", "SINGLE_DISPATCH_RECEIPT_EXISTS"),
    ("duplicates", "SINGLE_DISPATCH_RECEIPT_EXISTS"),
    ("sequential", ""),
    ("post_planner", ""),
    ("stale_run", ""),
    ("completed", "STATUS_NOT_INTERRUPTED"),
    ("review", ""),
    ("review_receipt", ""),
    ("validation", ""),
    ("validation_receipt", ""),
    ("ordinary_contract", "SINGLE_DISPATCH_RECEIPT_EXISTS"),
    ("malformed", "RESUME_ARTIFACT_CONTRACT_INVALID"),
    ("malformed_receipt", "RESUME_ARTIFACT_CONTRACT_INVALID"),
    ("paused_invalid", "QUOTA_RESUME_REQUIRES_READMISSION"),
    ("resuming_invalid", "QUOTA_RESUME_ALREADY_STARTED"),
    ("both", "QUOTA_RESUME_REQUIRES_READMISSION"),
    ("quota_wait", "QUOTA_RESUME_REQUIRES_READMISSION"),
])
def test_single_resume_projection_after_reopen(tmp_path, scenario, reason):
    from types import SimpleNamespace
    from reverse_agent.platform_v1.artifact_handoff import freeze_handoff_contract

    path = tmp_path / "journal.sqlite3"
    store = TaskStore(path)
    task = store.create_task(
        title="Interrupted", executor_kind="opencode" if scenario == "sequential" else "deterministic_fixture",
        orchestration_mode="sequential_team" if scenario == "sequential" else "single",
    )
    kind = scenario.split("_")[0]
    if kind in {"review", "validation", "ordinary"}:
        plan = SimpleNamespace(id="T2", kind=kind, agent_role="reviewer" if kind == "review" else "worker",
                               artifact_input={"plan_task_id": "T1"},
                               capability="execute_task" if kind == "ordinary" else "validate_task")
        goal = SimpleNamespace(id="G", revision=1, artifact_digest="a" * 64, tasks=[])
        freeze_handoff_contract(store, task, goal=goal, plan_task=plan, base_commit="b" * 40)
    if kind == "malformed" or scenario.endswith("_invalid"):
        store._bind_artifact_evidence(task.id, category="ArtifactContract",
                                      label="approved_goal_artifact", document={"version": 99})
    lease = store._acquire_durable_lease(
        task_id=task.id, execution_id=task.execution_id, lease_owner="worker", expiry_ms=60_000,
    )
    store._accept_checkpoint(lease.run_id, "PRE_PLANNER", "", 1, lease.owner, lease.epoch)
    store.set_state(task.id, "RUNNING")
    if scenario not in {"no_receipt", "review", "validation", "malformed", "other_run_quota"}:
        # Independent wire value, deliberately different digest.
        key = f"single-exec-{task.id}-{task.execution_id}"
        if scenario == "other_role":
            key = f"role-{task.id}-{task.execution_id}"
        elif scenario == "other_execution":
            key = f"single-exec-{task.id}-old"
        elif scenario == "quota_suffix":
            key += "-quota-saved"
        op = store._record_external_operation(
            operation_key="prior", idempotency_key=key, request_digest="different",
            run_id=lease.run_id, task_id=task.id, owner=lease.owner, epoch=lease.epoch,
        )
        if scenario in {"success", "reconciled"}:
            store._reconcile_external_operation(
                operation_id=op.operation_id, external_operation_id="prior",
                result_state="success" if scenario == "success" else "failure",
                run_id=lease.run_id, owner=lease.owner, epoch=lease.epoch,
            )
        elif scenario == "unknown":
            store._conn.execute("UPDATE durable_external_operations SET state='OTHER'")
        elif scenario == "duplicates":
            store._conn.execute(
                "INSERT INTO durable_external_operations "
                "SELECT 'duplicate', run_id, task_id, operation_key, idempotency_key, 'another', "
                "state, external_operation_id, result_state, created_at, updated_at FROM durable_external_operations")
    if scenario == "post_planner":
        store._accept_checkpoint(lease.run_id, "POST_PLANNER", "saved", 1, lease.owner, lease.epoch)
    if scenario == "completed":
        store.set_state(task.id, "VALIDATING")
        store.set_state(task.id, "READY_FOR_REVIEW_FIXTURE")
    store._conn.commit()
    store._conn.close()

    store = TaskStore(path)
    try:
        if scenario != "completed":
            store._reconcile_expired_runs(now_ms=lease.expiry_ms + 1, max_age_ms=1000)
            assert store.get_task(task.id).status == "INTERRUPTED"
        if scenario in {"historical", "other_run_quota"}:
            other = store.create_task(title="Older run", executor_kind="deterministic_fixture")
            old = store._acquire_durable_lease(task_id=other.id, execution_id=other.execution_id, lease_owner="old")
            if scenario == "historical":
                store._conn.execute("UPDATE durable_external_operations SET run_id=?, task_id=?", (old.run_id, other.id))
            else:
                store._conn.execute("INSERT INTO quota_partial_checkpoints VALUES ('old', ?, 1, 'PAUSED', '{}')",
                                    (old.run_id,))
        if scenario == "stale_run":
            store._conn.execute("UPDATE durable_runs SET execution_id='stale'")
        if scenario == "quota_wait":
            store._conn.execute("UPDATE durable_runs SET recovery_classification='quota_wait'")
        for state in ("RESUMING", "PAUSED"):
            if scenario in {"both", state.lower() + "_invalid"}:
                store._conn.execute("INSERT INTO quota_partial_checkpoints VALUES (?, ?, ?, ?, '{}')",
                                    (state, lease.run_id, lease.epoch, state))
        store._conn.commit()
        model = RunReadModel(store=store, control_store=PlatformControlStore(store))
        store._conn.execute("PRAGMA query_only=ON")
        statements = []
        store._conn.set_trace_callback(statements.append)
        before = store._conn.total_changes
        detail = model.run_detail(task.id)
        assert store._conn.total_changes == before
        assert statements and all(stmt.lstrip().upper().startswith("SELECT ") for stmt in statements)
        assert detail["controls"]["resume"] == {
            "action": "RESUME", "scope": "DURABLE_RECOVERY",
            "availability": "UNAVAILABLE" if reason else "AVAILABLE",
            "reason_code": reason or "INTERRUPTED_DURABLE_READY",
        }
        if scenario == "pending":
            store._conn.set_trace_callback(None)
            for table, index in (
                ("durable_external_operations", "idx_external_operations_idempotency_key"),
                ("quota_partial_checkpoints", "idx_quota_partial_run_state"),
            ):
                sql = next(q for q in statements if q.startswith(f"SELECT 1 FROM {table} WHERE"))
                plan = store._conn.execute("EXPLAIN QUERY PLAN " + sql).fetchone()[3]
                assert "SEARCH" in plan and index in plan
                assert any(row[1] == index and not row[2] for row in store._conn.execute(f"PRAGMA index_list({table})"))
    finally:
        store._conn.close()


def test_structured_activity_allowlist_never_returns_raw_metadata_or_log(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(title="allowlisted activity")
    store.add_event(
        task.id,
        event_type="EXECUTOR_FINISHED",
        title="Read source",
        description="bounded event",
        raw_log="Authorization: bearer-secret",
        metadata={
            "activity_kind": "READ",
            "role": "coder",
            "agent_id": "worker-coder",
            "path": "src/service.py",
            "validation_command_id": "git_diff_check",
            "prompt": "private reasoning must not escape",
            "nested_secret": "token-value",
        },
    )
    detail = model.run_detail(task.id)
    event = detail["events"][-1]
    assert event["category"] == "READ"
    assert event["role"] == "coder"
    assert event["agent_id"].startswith("agent-")
    assert event["agent_id"] != "worker-coder"
    assert event["path"] == "src/service.py"
    assert event["command"]["summary"] == "git_diff_check"
    assert "raw_log" not in event
    assert "metadata" not in event
    assert "Authorization" not in json.dumps(detail)
    assert "private reasoning" not in json.dumps(detail)
    assert "token-value" not in json.dumps(detail)


def test_worker_fallback_identity_and_invalid_metadata_are_bounded(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(title="bounded worker fallback")

    discovered = model.run_detail(task.id)["events"][0]
    assert discovered["category"] == "PLAN"
    assert discovered["agent"] is None

    store.add_event(
        task.id,
        event_type="EXECUTOR_RUNNING",
        title="worker started",
        metadata={
            "activity_kind": "NOT_A_CATEGORY",
            "role": "untrusted-custom-role",
            "agent_id": "Authorization bearer-secret",
        },
    )
    projected = model.run_detail(task.id)["events"][-1]
    assert projected["category"] == "AGENT_STARTED"
    assert projected["agent_id"].startswith("agent-")
    assert projected["role"] == ""
    assert projected["agent"]["display_name"] == projected["agent_id"]
    assert "bearer-secret" not in json.dumps(projected)


def test_activity_and_detail_event_payloads_are_explicitly_bounded(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(title="bounded activity")
    event_ids = []
    for index in range(MAX_DETAIL_EVENTS + 3):
        created = store.add_event(
            task.id,
            event_type="EXECUTOR_RUNNING",
            title=f"worker event {index}",
            metadata={"role": "coder", "agent_id": "worker-coder"},
        )
        event_ids.append(created.id)

    detail = model.run_detail(task.id)
    assert len(detail["events"]) == MAX_DETAIL_EVENTS
    assert detail["event_count"] == MAX_DETAIL_EVENTS + 4
    assert detail["events_truncated"] is True
    assert len(detail["activity"]) == 5
    assert detail["activity_total"] == MAX_DETAIL_EVENTS + 4
    assert [event["id"] for event in detail["activity"]] == event_ids[-5:]
    assert {event["stage"] for event in detail["activity"]} == {"EXECUTE"}


def test_opaque_secrets_and_non_repository_paths_are_rejected(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(title="opaque secret filtering")
    store.add_event(
        task.id,
        event_type="EXECUTOR_FINISHED",
        title="qwertyuiopasdfghjklzxcvbnm",
        description="X-Key:qwertyuiopasdfghjklzxcvbnm",
        metadata={
            "activity_kind": "COMMAND",
            "command": "curl https://user:sk-test-opaque-123@example.invalid/path",
            "path": "F:\\private-worktree\\source.py",
            "evidence_ref": "sk-test-opaque-456",
        },
    )
    store.set_changed_files(
        task.id,
        [{
            "path": "F:\\private-worktree\\source.py",
            "status": "modified",
            "additions": 1,
            "deletions": 0,
        }],
    )

    detail = model.run_detail(task.id)
    event = detail["events"][-1]
    assert event["command"] is None
    assert event["path"] == ""
    assert event["evidence_ref"] == ""
    assert event["title"] == "Approved command"
    assert event["description"] == ""
    assert detail["changed_files"] == []
    assert detail["change_summary"]["file_count"] == 0
    serialized = json.dumps(detail)
    assert "sk-test-opaque" not in serialized
    assert "private-worktree" not in serialized


def test_liveness_uses_fixed_clock_and_no_lease_event_fallback(read_model) -> None:
    _, store, control = read_model
    now = datetime(2026, 1, 1, 0, 10, tzinfo=timezone.utc)
    model = RunReadModel(
        store=store, control_store=control, clock=lambda: now,
        stale_after_seconds=600,
    )
    task = store.create_task(title="fresh event fallback")
    store.set_state(task.id, "RUNNING")
    store.add_event(
        task.id,
        event_type="EXECUTOR_RUNNING",
        title="worker started",
        metadata={"role": "coder", "execution_id": "exec-fallback"},
    )
    store._conn.execute(
        "UPDATE task_events SET timestamp = ? WHERE task_id = ?",
        ("2026-01-01T00:09:59Z", task.id),
    )
    store._conn.execute(
        "UPDATE tasks SET updated_at = ? WHERE id = ?",
        ("2026-01-01T00:09:59Z", task.id),
    )
    fresh = model.list_runs()["runs"][0]
    assert fresh["liveness"] == "ACTIVE"
    assert fresh["liveness_detail"]["last_activity_source"] == "event"
    assert fresh["liveness_detail"]["seconds_since_activity"] == 1

    store._conn.execute(
        "UPDATE task_events SET timestamp = ? WHERE task_id = ?",
        ("2026-01-01T00:00:00Z", task.id),
    )
    store._conn.execute(
        "UPDATE tasks SET updated_at = ? WHERE id = ?",
        ("2026-01-01T00:00:00Z", task.id),
    )
    stale = model.list_runs()["runs"][0]
    assert stale["liveness"] == "STALE"
    assert stale["liveness_detail"]["stale_reason"] == "no_recent_activity"


def test_fresh_and_expired_durable_leases_are_distinguishable(read_model) -> None:
    _, store, control = read_model
    now = datetime(2026, 1, 1, 0, 10, tzinfo=timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    model = RunReadModel(store=store, control_store=control, clock=lambda: now)
    task = store.create_task(
        title="durable liveness",
        executor_kind="opencode",
        orchestration_mode="sequential_team",
    )
    lease = store._acquire_durable_lease(
        task_id=task.id,
        execution_id=task.execution_id,
        lease_owner="not-exposed",
        expiry_ms=60_000,
    )
    store.set_state(task.id, "RUNNING")
    store._conn.execute(
        "UPDATE task_events SET timestamp = ? WHERE task_id = ?",
        ("2026-01-01T00:09:00Z", task.id),
    )
    store._conn.execute(
        "UPDATE tasks SET updated_at = ? WHERE id = ?",
        ("2026-01-01T00:09:00Z", task.id),
    )
    store._conn.execute(
        "UPDATE durable_runs SET heartbeat_at_ms = ?, lease_expiry_ms = ?, "
        "updated_at = ? WHERE run_id = ?",
        (now_ms - 2_000, now_ms + 60_000, "2026-01-01T00:09:58Z", lease.run_id),
    )
    fresh = model.list_runs()["runs"][0]
    assert fresh["liveness"] == "ACTIVE"
    assert fresh["liveness_detail"]["last_activity_source"] == "heartbeat"
    assert "not-exposed" not in json.dumps(fresh)
    assert "worktree_path" not in json.dumps(fresh)
    assert "checkpoint_db_path" not in json.dumps(fresh)

    store._conn.execute(
        "UPDATE durable_runs SET heartbeat_at_ms = ?, lease_expiry_ms = ?, "
        "updated_at = ? WHERE run_id = ?",
        (now_ms - 601_000, now_ms - 1_000, "2026-01-01T00:00:00Z", lease.run_id),
    )
    stale = model.list_runs()["runs"][0]
    assert stale["liveness"] == "STALE"
    assert stale["liveness_detail"]["stale_reason"] == "lease_expired"


def test_durable_role_attribution_is_projected_without_lease_owner(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(
        title="durable attribution",
        executor_kind="opencode",
        orchestration_mode="sequential_team",
    )
    lease = store._acquire_durable_lease(
        task_id=task.id,
        execution_id=task.execution_id,
        lease_owner="private-lease-owner",
        expiry_ms=60_000,
    )
    store._set_role_attempt(lease.run_id, "coder", 2, lease.owner, lease.epoch)
    store.add_event(
        task.id,
        event_type="EXECUTOR_RUNNING",
        title="durable worker started",
    )

    run = model.list_runs()["runs"][0]
    assert run["current_agent"] == {
        "agent_id": f"{task.execution_id}:coder",
        "role": "coder",
        "display_name": "Coder",
    }
    assert any(
        agent["agent_id"] == f"{task.execution_id}:coder"
        and agent["role"] == "coder"
        and agent["attempt"] == 2
        for agent in run["agents"]
    )
    assert "private-lease-owner" not in json.dumps(run)


def test_historical_worker_events_are_not_relabelled_as_current_durable_role(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(
        title="historical attribution",
        executor_kind="opencode",
        orchestration_mode="sequential_team",
    )
    lease = store._acquire_durable_lease(
        task_id=task.id,
        execution_id=task.execution_id,
        lease_owner="attribution-owner",
        expiry_ms=60_000,
    )
    store._set_role_attempt(lease.run_id, "reviewer", 1, lease.owner, lease.epoch)
    store.add_event(
        task.id,
        event_type="EXECUTOR_RUNNING",
        title="planner event",
        metadata={"role": "planner"},
    )
    store.add_event(
        task.id,
        event_type="EXECUTOR_FINISHED",
        title="roleless historical event",
        metadata={},
    )

    run = model.list_runs()["runs"][0]
    planner, roleless = run["activity"][-2:]
    assert planner["role"] == "planner"
    assert planner["agent_id"] == f"{task.execution_id}:planner"
    assert roleless["role"] == ""
    assert roleless["agent_id"] == task.execution_id
    assert run["current_agent"]["role"] == "reviewer"
    assert run["current_agent"]["agent_id"] == f"{task.execution_id}:reviewer"
    assert [(agent["agent_id"], agent["role"]) for agent in run["agents"]] == [
        (f"{task.execution_id}:planner", "planner"),
        (f"{task.execution_id}:reviewer", "reviewer"),
    ]


@pytest.mark.parametrize("status", ["PREPARING_WORKSPACE", "VALIDATING"])
def test_expired_durable_lease_overrides_live_status(status: str, read_model) -> None:
    _, store, control = read_model
    now = datetime(2026, 1, 1, 0, 10, tzinfo=timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    task = store.create_task(title=f"expired-{status}")
    lease = store._acquire_durable_lease(
        task_id=task.id,
        execution_id=task.execution_id,
        lease_owner="expired-owner",
        expiry_ms=60_000,
    )
    store.set_state(task.id, status)
    store._conn.execute(
        "UPDATE durable_runs SET heartbeat_at_ms = ?, lease_expiry_ms = ? "
        "WHERE run_id = ?",
        (now_ms - 601_000, now_ms - 1_000, lease.run_id),
    )
    model = RunReadModel(store=store, control_store=control, clock=lambda: now)

    run = model.list_runs()["runs"][0]
    assert run["liveness"] == "STALE"
    assert run["liveness_detail"]["stale_reason"] == "lease_expired"


def test_post_validation_stage_remains_verify_without_publication(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(title="post-validation stage")
    lease = store._acquire_durable_lease(
        task_id=task.id,
        execution_id=task.execution_id,
        lease_owner="stage-owner",
        expiry_ms=60_000,
    )
    for checkpoint in (
        "PRE_PLANNER", "POST_PLANNER", "POST_CODER", "POST_REVIEWER", "POST_VALIDATION"
    ):
        store._accept_checkpoint(
            lease.run_id, checkpoint, f"digest-{checkpoint}", 1,
            lease.owner, lease.epoch,
        )

    assert model.list_runs()["runs"][0]["stage"] == "VERIFY"
    assert model.run_detail(task.id)["events"][0]["stage"] == "PLAN"


def test_running_without_any_parseable_persisted_activity_is_unknown(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(title="unknown activity")
    store.set_state(task.id, "RUNNING")
    store._conn.execute("DELETE FROM task_events WHERE task_id = ?", (task.id,))
    store._conn.execute(
        "UPDATE tasks SET updated_at = '' WHERE id = ?",
        (task.id,),
    )

    run = model.list_runs()["runs"][0]
    assert run["liveness"] == "UNKNOWN"
    assert run["liveness_detail"]["stale_reason"] == "no_persisted_activity"


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("QUEUED", "WAITING"),
        ("VALIDATING", "VALIDATING"),
        ("BLOCKED", "BLOCKED"),
        ("READY_FOR_REVIEW", "OWNER_ACTION_REQUIRED"),
        ("FAILED", "TERMINAL"),
        ("CANCELLED", "TERMINAL"),
        ("INTERRUPTED", "STALE"),
    ],
)
def test_liveness_statuses_are_deterministic(read_model, status: str, expected: str) -> None:
    _, store, control = read_model
    task = store.create_task(title=f"status-{status}")
    store.set_state(task.id, status)
    model = RunReadModel(
        store=store, control_store=control,
        clock=lambda: datetime(2026, 1, 1, 0, 10, tzinfo=timezone.utc),
    )
    assert model.list_runs()["runs"][0]["liveness"] == expected


def test_multi_role_agents_and_change_summary_are_distinct(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(title="multi-role activity")
    for role, worker in (("planner", "agent-plan"), ("coder", "agent-code"), ("reviewer", "agent-review")):
        store.add_event(
            task.id, event_type="EXECUTOR_RUNNING", title=f"{role} started",
            metadata={"role": role, "agent_id": worker, "execution_id": f"exec-{worker}"},
        )
    store.set_changed_files(
        task.id,
        [
            {"path": "a.py", "status": "added", "additions": 4, "deletions": 0},
            {"path": "b.py", "status": "modified", "additions": 2, "deletions": 1},
        ],
    )
    run = model.list_runs()["runs"][0]
    assert {agent["role"] for agent in run["agents"]} == {
        "planner", "coder", "reviewer",
    }
    assert len({agent["agent_id"] for agent in run["agents"]}) == 3
    assert run["change_summary"] == {
        "file_count": 2, "additions": 6, "deletions": 1,
        "status_counts": {"added": 1, "modified": 1, "deleted": 0, "renamed": 0},
    }


def test_run_view_exposes_numeric_usage_role_provenance_and_window_budget(read_model) -> None:
    model, store, control = read_model
    goal, task = _seed_goal_with_task(control, store, "rm-usage")
    control.save_goal_plan(
        goal.id,
        expected_revision=1,
        spec_markdown="# spec",
        plan_markdown="# plan",
        tasks=[{"id": "T001"}],
        acceptance_criteria=["usage visible"],
    )
    control.approve_goal(goal.id, expected_revision=1)
    now = datetime.now(timezone.utc)
    autonomy = AutonomyService(
        control_store=control, capabilities=CapabilityRegistry()
    )
    window = autonomy.activate({
        "policy_id": "read-model-usage", "policy_revision": 1,
        "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"],
        "capabilities": ["execute_task"],
        "max_concurrent_tasks": 1, "max_tasks": 2, "max_retries": 0,
        "max_token_units": 1000, "per_task_token_reservation": 400,
        "confirmation": "ACTIVATE",
    })
    control.mark_goal_running(goal.id, revision=1, window_id=window.id)
    control.claim_task(
        window_id=window.id, task_id=task.id, owner="read-model", lease_ms=60_000
    )
    store.append_usage_observation(
        task.id,
        observation_id="usage-read-model-coder",
        execution_id="exec-read-model",
        role="coder",
        model_id="provider/model",
        provider_id="provider",
        source_kind="assistant_message",
        source_id="msg-read-model",
        status="OBSERVED",
        input_units=100,
        output_units=20,
        reasoning_units=10,
        cache_read_units=30,
        cache_write_units=0,
        cost_micro_units=2500,
    )
    run = model.list_runs()["runs"][0]
    assert run["window_id"] == window.id
    assert run["usage"]["total_token_units"] == 160
    assert run["usage"]["cost_micro_units"] == 2500
    assert run["usage"]["per_role"][0]["role"] == "coder"
    assert run["usage"]["provenance_ids"] == ["usage-read-model-coder"]
    assert run["budget"]["enforcement_class"] == "HARD_ADMISSION_ENFORCED"
    assert run["budget"]["reserved_token_units"] == 400
    assert run["budget"]["remaining_token_units"] == 600


def test_queue_cancel_control_and_event_projection_are_bounded(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(title="queue cancel", executor_kind="deterministic_fixture")

    before = store._conn.total_changes
    detail = model.run_detail(task.id)
    assert store._conn.total_changes == before
    assert detail["controls"] == {
        "cancel": {
            "action": "CANCEL",
            "scope": "QUEUE_ONLY",
            "availability": "AVAILABLE",
            "reason_code": "QUEUED_UNCLAIMED",
        },
        "resume": {
            "action": "RESUME",
            "scope": "DURABLE_RECOVERY",
            "availability": "UNAVAILABLE",
            "reason_code": "STATUS_NOT_INTERRUPTED",
        },
    }

    store.cancel_queued_task(task.id)
    detail = model.run_detail(task.id)
    assert detail["status"] == "CANCELLED"
    assert detail["liveness"] == "TERMINAL"
    assert detail["controls"]["cancel"]["availability"] == "ALREADY_APPLIED"
    assert detail["controls"]["cancel"]["reason_code"] == "ALREADY_CANCELLED"
    activity = detail["activity"][-1]
    assert activity["type"] == "QUEUE_CANCELLED"
    assert activity["title"] == "Queued task cancelled"
    assert activity["category"] == "CHECKPOINT"
    assert activity["stage"] == "PLAN"
    assert activity["status"] == "COMPLETED"
    assert activity["agent"] is None
    assert activity["description"] == ""


def test_run_detail_and_queue_cancel_outcomes_never_load_unbounded_event_history(
    read_model,
) -> None:
    model, store, _ = read_model

    def seed_events(task_id: str) -> None:
        # Seed past the read-model detail cap without tracing the setup writes.
        with store._lock:
            for index in range(MAX_DETAIL_EVENTS + 5):
                store._append_event(
                    task_id=task_id,
                    event_type="DISCOVERED",
                    title=f"seed-{index}",
                    description="",
                    metadata={},
                )

    def traced(call):
        statements: list[str] = []
        store._conn.set_trace_callback(statements.append)
        try:
            result = call()
        finally:
            store._conn.set_trace_callback(None)
        return result, statements

    def event_selects(statements: list[str]) -> list[str]:
        return [
            statement.upper()
            for statement in statements
            if "FROM TASK_EVENTS" in statement.upper()
        ]

    def assert_bounded_event_reads(statements: list[str]) -> None:
        selects = event_selects(statements)
        assert not any("ORDER BY SEQ ASC" in statement for statement in selects)
        assert all(
            "COUNT(*)" in statement or "LIMIT" in statement
            for statement in selects
        )

    task = store.create_task(title="bounded detail", executor_kind="deterministic_fixture")
    seed_events(task.id)
    detail, detail_trace = traced(lambda: model.run_detail(task.id))
    assert detail["events_truncated"] is True
    assert len(detail["events"]) == MAX_DETAIL_EVENTS
    detail_event_selects = event_selects(detail_trace)
    assert detail_event_selects
    assert_bounded_event_reads(detail_trace)
    assert any("ORDER BY SEQ DESC" in statement and "LIMIT 100" in statement
               for statement in detail_event_selects)

    capability, capability_trace = traced(
        lambda: store.queue_cancel_capability(task.id)
    )
    assert capability["availability"] == "AVAILABLE"
    assert event_selects(capability_trace) == []

    applied, applied_trace = traced(lambda: store.cancel_queued_task(task.id))
    assert applied.status == "APPLIED"
    assert_bounded_event_reads(applied_trace)

    already, already_trace = traced(lambda: store.cancel_queued_task(task.id))
    assert already.status == "ALREADY_APPLIED"
    assert_bounded_event_reads(already_trace)

    blocked = store.create_task(title="bounded conflict", executor_kind="deterministic_fixture")
    seed_events(blocked.id)
    store.set_state(blocked.id, "RUNNING")
    unavailable, unavailable_trace = traced(
        lambda: store.cancel_queued_task(blocked.id)
    )
    assert unavailable.status == "UNAVAILABLE"
    assert unavailable.reason_code == "STATUS_NOT_CANCELLABLE"
    assert_bounded_event_reads(unavailable_trace)


@pytest.mark.parametrize(
    "status,expected_reason",
    [
        ("PREPARING_WORKSPACE", "STATUS_NOT_CANCELLABLE"),
        ("RUNNING", "STATUS_NOT_CANCELLABLE"),
        ("RUNNING_FIXTURE", "STATUS_NOT_CANCELLABLE"),
        ("VALIDATING", "STATUS_NOT_CANCELLABLE"),
        ("INTERRUPTED", "STATUS_NOT_CANCELLABLE"),
        ("READY_FOR_REVIEW", "STATUS_NOT_CANCELLABLE"),
        ("READY_FOR_REVIEW_FIXTURE", "STATUS_NOT_CANCELLABLE"),
        ("BLOCKED", "STATUS_NOT_CANCELLABLE"),
        ("FAILED", "STATUS_NOT_CANCELLABLE"),
    ],
)
def test_queue_cancel_control_is_disabled_for_every_non_queue_status(
    read_model, status: str, expected_reason: str
) -> None:
    model, store, _ = read_model
    task = store.create_task(title="not queue cancellable", executor_kind="deterministic_fixture")
    store.set_state(task.id, status)
    control = model.run_detail(task.id)["controls"]["cancel"]
    assert control["availability"] == "UNAVAILABLE"
    assert control["reason_code"] == expected_reason

def test_no_usage_receipt_does_not_claim_model_consumption(read_model) -> None:
    model, store, control = read_model
    _, task = _seed_goal_with_task(control, store, "no-usage-evidence")
    run = model.list_runs()["runs"][0]
    assert run["usage_evidence"]["state"] == "NO_USAGE_RECEIPT"
    assert run["usage_evidence"]["confirmed_numeric_records"] == 0
    assert run["usage_evidence"]["positive_token_units"] == 0
    assert run["usage_evidence"]["provider_request_receipt"] == "UNVERIFIED"
    assert run["usage_evidence"]["served_magpie_route"] == "UNKNOWN"
    assert run["usage_evidence"]["attribution_scope"] == "TASK_STORE_ONLY"


def test_unknown_receipt_or_zero_usage_is_not_called_positive_model_usage(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(title="unknown resource use", executor_kind="opencode")
    store.append_usage_observation(
        task.id, observation_id="unknown-receipt-1", execution_id="unknown-exec",
        role="coder", model_id="provider/model", provider_id="provider",
        source_kind="assistant_message", source_id="msg-unknown",
        status="UNKNOWN",
    )
    summary = model.run_detail(task.id)
    assert summary["usage_evidence"]["state"] == "USAGE_UNKNOWN"
    assert summary["usage_evidence"]["confirmed_numeric_records"] == 0
    store.append_usage_observation(
        task.id, observation_id="zero-receipt-2", execution_id="unknown-exec",
        role="coder", model_id="provider/model", provider_id="provider",
        source_kind="assistant_message", source_id="msg-zero",
        status="OBSERVED", input_units=0, output_units=0,
        reasoning_units=0, cache_read_units=0, cache_write_units=0,
        cost_micro_units=0,
    )
    mixed = model.run_detail(task.id)["usage_evidence"]
    assert mixed["state"] == "PARTIALLY_OBSERVED"
    assert mixed["confirmed_numeric_records"] == 1
    assert mixed["positive_token_units"] == 0


def test_proven_positive_task_usage_is_not_attributed_to_magpie_by_default(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(title="observed task", executor_kind="opencode")
    store.append_usage_observation(
        task.id, observation_id="observed-task-use", execution_id="exec1",
        role="coder", model_id="relay/model", provider_id="provider",
        source_kind="assistant_message", source_id="msg-observed",
        status="OBSERVED", input_units=120, output_units=20,
        reasoning_units=0, cache_read_units=0, cache_write_units=0,
        cost_micro_units=0,
    )
    data = model.run_detail(task.id)["usage_evidence"]
    assert data["state"] == "USAGE_OBSERVED"
    assert data["positive_token_units"] == 140
    assert data["task_usage_records"] == 1
    assert data["served_magpie_route"] == "UNKNOWN"
    assert data["provider_request_receipt"] == "UNVERIFIED"


def test_partial_native_summary_keeps_measured_counters_without_observed_claim(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(title="partial native summary", executor_kind="opencode")
    store.append_usage_observation(
        task.id, observation_id="partial-native-summary", execution_id="exec-partial",
        role="coder", model_id="relay/model", provider_id="provider",
        source_kind="native_summary", source_id="codex-turn-a1b2",
        status="PARTIAL", input_units=120, output_units=20, cache_read_units=30,
    )
    detail = model.run_detail(task.id)
    usage = detail["usage"]
    assert usage["status"] == "USAGE_UNKNOWN"
    assert usage["observation_count"] == 1
    assert usage["unknown_observation_count"] == 1
    assert (usage["input_units"], usage["output_units"], usage["cache_read_units"]) == (120, 20, 30)
    assert (usage["reasoning_units"], usage["cache_write_units"], usage["cost_micro_units"]) == (0, 0, 0)
    assert usage["total_token_units"] == 170
    assert usage["per_role"] == [{
        "role": "coder", "input_units": 120, "output_units": 20,
        "reasoning_units": 0, "cache_read_units": 30, "cache_write_units": 0,
        "cost_micro_units": 0, "observation_count": 1,
        "unknown_observation_count": 1, "provenance_ids": ["partial-native-summary"],
    }]
    evidence = detail["usage_evidence"]
    assert evidence["state"] == "USAGE_UNKNOWN"
    assert evidence["state"] != "USAGE_OBSERVED"
    assert evidence["confirmed_numeric_records"] == 0
    assert evidence["positive_token_units"] == 170
    assert store.list_usage_observations(task.id)[0].status == "PARTIAL"


def test_timeout_step_finish_partial_keeps_counters_and_stays_incomplete(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(title="timeout partial", executor_kind="opencode")
    store.append_usage_observation(
        task.id, observation_id="partial-step-finish", execution_id="exec-timeout",
        role="coder", model_id="provider/model", provider_id="provider",
        source_kind="step_finish", source_id="msg-timeout",
        status="PARTIAL", input_units=50, output_units=25, reasoning_units=5,
    )
    summary = store.usage_summary(task.id)
    assert summary["status"] == "USAGE_UNKNOWN"
    assert summary["observation_count"] == 1
    assert summary["unknown_observation_count"] == 1
    assert (summary["input_units"], summary["output_units"], summary["reasoning_units"]) == (50, 25, 5)
    assert summary["total_token_units"] == 80
    assert summary["per_role"][0]["unknown_observation_count"] == 1
    assert summary["per_role"][0]["input_units"] == 50
    assert summary["per_role"][0]["output_units"] == 25
    assert store.list_usage_observations(task.id)[0].status == "PARTIAL"
    assert model.run_detail(task.id)["usage_evidence"]["state"] == "USAGE_UNKNOWN"


def test_unknown_only_usage_keeps_zero_counters(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(title="unknown only", executor_kind="opencode")
    store.append_usage_observation(
        task.id, observation_id="unknown-only", execution_id="exec-unknown",
        role="coder", model_id="provider/model", provider_id="provider",
        source_kind="assistant_message", source_id="msg-unknown",
        status="UNKNOWN",
    )
    summary = store.usage_summary(task.id)
    assert summary["status"] == "USAGE_UNKNOWN"
    assert summary["observation_count"] == 1
    assert summary["unknown_observation_count"] == 1
    assert summary["total_token_units"] == 0
    assert summary["cost_micro_units"] == 0
    assert summary["per_role"][0]["input_units"] == 0
    assert summary["per_role"][0]["unknown_observation_count"] == 1
    assert model.run_detail(task.id)["usage_evidence"]["positive_token_units"] == 0


def test_mixed_observed_partial_unknown_sums_measured_rows_and_keeps_unknown(read_model) -> None:
    model, store, _ = read_model
    task = store.create_task(title="mixed usage", executor_kind="opencode")
    store.append_usage_observation(
        task.id, observation_id="mixed-1-observed", execution_id="exec-mixed",
        role="coder", model_id="provider/model", provider_id="provider",
        source_kind="assistant_message", source_id="msg-observed",
        status="OBSERVED", input_units=100, output_units=20, reasoning_units=0,
        cache_read_units=0, cache_write_units=0, cost_micro_units=2500,
    )
    store.append_usage_observation(
        task.id, observation_id="mixed-2-partial", execution_id="exec-mixed",
        role="coder", model_id="provider/model", provider_id="provider",
        source_kind="native_summary", source_id="turn-partial",
        status="PARTIAL", input_units=60, output_units=30,
    )
    store.append_usage_observation(
        task.id, observation_id="mixed-3-unknown", execution_id="exec-mixed",
        role="coder", model_id="provider/model", provider_id="provider",
        source_kind="timeout", source_id="owned-process",
        status="UNKNOWN",
    )
    summary = store.usage_summary(task.id)
    assert summary["status"] == "USAGE_UNKNOWN"
    assert summary["observation_count"] == 3
    assert summary["unknown_observation_count"] == 2
    assert summary["input_units"] == 160
    assert summary["output_units"] == 50
    assert summary["cost_micro_units"] == 2500
    assert summary["total_token_units"] == 210
    assert summary["provenance_ids"] == [
        "mixed-1-observed", "mixed-2-partial", "mixed-3-unknown",
    ]
    role = summary["per_role"][0]
    assert role["observation_count"] == 3
    assert role["unknown_observation_count"] == 2
    assert role["input_units"] == 160 and role["output_units"] == 50
    assert role["cost_micro_units"] == 2500
    assert role["provenance_ids"] == summary["provenance_ids"]
    evidence = model.run_detail(task.id)["usage_evidence"]
    assert evidence["state"] == "PARTIALLY_OBSERVED"
    assert evidence["task_usage_records"] == 3
    assert evidence["confirmed_numeric_records"] == 1
    assert evidence["positive_token_units"] == 210


@pytest.mark.parametrize(
    "token_fields,expected",
    [
        ({}, "UNKNOWN"),
        ({"total_token_units": None}, "UNKNOWN"),
        ({"total_token_units": "invalid"}, "UNKNOWN"),
        ({"total_token_units": -1}, "UNKNOWN"),
        ({"total_token_units": True}, "UNKNOWN"),
        ({"total_token_units": 0}, "ZERO_TOKEN_USAGE_OBSERVED"),
        ({"total_token_units": 42}, "USAGE_OBSERVED"),
    ],
)
def test_malformed_token_totals_never_claim_observed_model_usage(
    token_fields, expected
) -> None:
    evidence = _usage_evidence({
        "observation_count": 1,
        "unknown_observation_count": 0,
        **token_fields,
    })
    assert evidence["state"] == expected
    assert evidence["confirmed_numeric_records"] == 1
    assert evidence["positive_token_units"] == (
        42 if token_fields.get("total_token_units") == 42 else 0
    )
    assert evidence["provider_request_receipt"] == "UNVERIFIED"


def test_landing_progress_visible_without_github_state_replica(read_model):
    model, store, control = read_model
    goal, task = _seed_goal_with_task(control, store, "landing-progress")
    snapshot = {"id": goal.id, "status": "COMPLETED"}
    assert model.goal_timeline(snapshot)["landing"] is None
    state = control.ensure_landing(repository=goal.repository, goal_id=goal.id,
        pr_number=1266, head_sha="a" * 40, review_round=2)
    control.finish_landing_tick(state["identity"], "BLOCKED", "landing_denied_by_window", 0)
    changes = control._conn.total_changes
    timeline = model.goal_timeline(snapshot)
    assert timeline["goal"]["status"] == "COMPLETED"
    assert timeline["landing"] == model.run_detail(task.id)["landing"] == dict(
        phase="BLOCKED", review_round=2, pr_number=1266, head_sha="a" * 40,
        next_attempt_ms=0, parking_reason="landing_denied_by_window")
    assert control._conn.total_changes == changes


def test_timeline_awaits_landing_creation_only_for_recent_eligible_publication(read_model):
    model, _, control = read_model
    now = datetime.now(timezone.utc)
    window = AutonomyService(control_store=control, capabilities=CapabilityRegistry()).activate({
        "policy_id": "publication-gap", "policy_revision": 1, "owner_identity": "test",
        "starts_at": (now - timedelta(minutes=1)).isoformat(), "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["owner/repo"], "capabilities": ["execute_task", "open_draft_pr"],
        "max_tasks": 3, "max_concurrent_tasks": 1, "max_retries": 0, "confirmation": "ACTIVATE",
    })
    goal = {"id": "publishing", "status": "COMPLETED", "window_id": window.id, "updated_at": now.isoformat(),
            "tasks": [{"id": "T1"}, {"id": "T2", "artifact_input": {"plan_task_id": "T1"}}],
            "task_links": [{"plan_task_id": "T1", "status": "READY_FOR_REVIEW"}]}
    assert model.goal_timeline(goal)["awaiting_landing"] is True
    assert model.goal_timeline({**goal, "tasks": []})["awaiting_landing"] is False
    assert model.goal_timeline({**goal, "updated_at": (now - timedelta(hours=1)).isoformat()})["awaiting_landing"] is False
    control.stop_window(window.id)
    assert model.goal_timeline(goal)["awaiting_landing"] is False


@pytest.mark.parametrize(
    "costs,statuses,tokens,expected",
    [
        ([None] * 6, ["OBSERVED"] * 6, 140, "unknown"),
        ([0] * 6, ["OBSERVED"] * 6, 140, "unknown"),
        ([0], ["OBSERVED"], 0, "observed"),
        ([None], ["OBSERVED"], 0, "unknown"),
        ([2500, None], ["OBSERVED"] * 2, 140, "partial"),
        ([2500, 0], ["OBSERVED"] * 2, 140, "partial"),
        ([2500, 5000], ["OBSERVED"] * 2, 140, "observed"),
        ([0, None], ["OBSERVED", "UNKNOWN"], 0, "partial"),
        ([None], ["UNKNOWN"], 0, "unknown"),
        ([2500], ["PARTIAL"], 140, "partial"),
        ([0], ["PARTIAL"], 0, "unknown"),
        ([], [], 0, "unknown"),
    ],
)
def test_cost_coverage_is_independent_of_token_totals(
    read_model, costs, statuses, tokens, expected,
) -> None:
    model, store, _ = read_model
    task = store.create_task(title="cost coverage", executor_kind="opencode")
    for index, (cost, status) in enumerate(zip(costs, statuses)):
        metrics = {} if status == "UNKNOWN" else {
            "input_units": tokens, "output_units": 0, "reasoning_units": 0,
            "cache_read_units": 0, "cache_write_units": 0, "cost_micro_units": cost,
        }
        store.append_usage_observation(
            task.id, observation_id=f"cost-{index}", execution_id="exec-cost",
            role="coder", model_id="provider/model", provider_id="provider",
            source_kind="assistant_message", source_id=f"msg-{index}",
            status=status, **metrics,
        )
    summary = store.usage_summary(task.id)
    assert summary["cost_coverage"] == expected
    assert model.run_detail(task.id)["usage"]["cost_coverage"] == expected
    assert summary["observation_count"] == len(costs)
    assert summary["unknown_observation_count"] == sum(s != "OBSERVED" for s in statuses)
    assert summary["total_token_units"] == tokens * sum(s != "UNKNOWN" for s in statuses)
    assert summary["cost_micro_units"] == sum(c or 0 for c in costs)
    assert summary["status"] == (
        "OBSERVED" if statuses and all(s == "OBSERVED" for s in statuses) else "USAGE_UNKNOWN"
    )
    if costs:
        assert summary["per_role"][0]["input_units"] == summary["input_units"]
        assert summary["per_role"][0]["cost_micro_units"] == summary["cost_micro_units"]
    assert [o.cost_micro_units for o in store.list_usage_observations(task.id)] == costs


@pytest.mark.parametrize("field", [
    "input_units", "output_units", "reasoning_units", "cache_read_units", "cache_write_units",
])
def test_zero_cost_requires_every_counter_to_be_measured_zero(read_model, field) -> None:
    _, store, _ = read_model
    for value in (None, 1):
        task = store.create_task(title="zero cost counters", executor_kind="opencode")
        metrics = dict.fromkeys([
            "input_units", "output_units", "reasoning_units", "cache_read_units",
            "cache_write_units", "cost_micro_units",
        ], 0)
        metrics[field] = value
        store.append_usage_observation(
            task.id, observation_id=f"counter-{field}-{value}", execution_id="exec-cost",
            role="coder", model_id="provider/model", provider_id="provider",
            source_kind="assistant_message", source_id=f"msg-{field}-{value}",
            status="PARTIAL" if value is None else "OBSERVED", **metrics,
        )
        summary = store.usage_summary(task.id)
        assert summary["cost_coverage"] == "unknown"
        assert summary["total_token_units"] == (value or 0)
        assert getattr(store.list_usage_observations(task.id)[0], field) == value


@pytest.mark.parametrize(
    "priced,review_status", [(True, "OBSERVED"), (False, "OBSERVED"), (True, "PARTIAL")],
)
def test_run_keeps_reused_thread_source_records_separate(read_model, priced, review_status):
    from reverse_agent.platform_v1.real_settlement import reconcile_task_usage_from_magpie

    model, store, _ = read_model
    old = store.create_task(title="Earlier turn", executor_kind="codex", binding_ref="fixture")
    new = store.create_task(title="Resumed turn", executor_kind="codex", binding_ref="fixture")
    for task in (old, new):
        store.add_event(
            task.id, event_type="EXECUTOR_COMPLETED", title="done",
            metadata={
                "agent_session_id": "shared-native-thread",
                **({"prior_session_usage_deducted": True} if task == new else {}),
            },
        )
        store.append_usage_observation(
            task.id, observation_id=f"native-{task.id}", execution_id=task.execution_id,
            role="executor", model_id="fixture", provider_id="fixture", source_kind="native_summary",
            source_id=f"opaque-native-{task.id}", status="PARTIAL",
            input_units=100, output_units=20, cache_read_units=20,
        )
    # Only the prior turn reported a gateway request. Its counters happen to
    # match the new turn's native delta, and the upstream thread was reused.
    prior_gateway_row = {
        "rid": "earlier-request", "session": "shared-native-thread", "t_epoch": 1,
        "input": 100, "output": 20, "cache_read": 20, "cache_write": 0, "reasoning": 0,
        "priced": priced, "cost_usd": 0.005 if priced else None,
    }
    result = reconcile_task_usage_from_magpie(store, new, env={}, usage_rows=[prior_gateway_row])
    assert result["status"] == "incomplete"
    assert [o.source_kind for o in store.list_usage_observations(new.id)] == ["native_summary"]
    # A database written before the shared-session guard may already contain
    # this aggregate. Keep testing that exact read model without rebooking it.
    store.append_usage_observation(
        new.id, observation_id="legacy-overlap", execution_id=new.execution_id,
        role="executor", model_id="fixture", provider_id="magpie", source_kind="magpie_measured",
        source_id="legacy-request", status="OBSERVED", input_units=100, output_units=20,
        cache_read_units=20, cache_write_units=0, reasoning_units=0,
        cost_micro_units=5000 if priced else None,
    )
    # Preserve an actually separate paid reviewer on the same execution.
    store.append_usage_observation(
        new.id, observation_id="independent-review", execution_id=new.execution_id,
        role="reviewer", model_id="fixture", provider_id="fixture", source_kind="assistant_message",
        source_id="different-request", status=review_status, input_units=10, output_units=10,
        cache_read_units=0, cache_write_units=0,
        reasoning_units=0 if review_status == "OBSERVED" else None, cost_micro_units=2000,
    )
    raw = store.list_usage_observations(new.id)
    before = store._conn.total_changes
    detail = model.run_detail(new.id)
    usage = detail["usage"]
    listed = {row["task_id"]: row["usage"] for row in model.list_runs()["runs"]}
    assert listed[new.id] == usage
    assert usage["status"] == "USAGE_UNKNOWN"
    assert usage["cost_coverage"] == "unknown"
    assert usage["total_token_units"] is None and usage["cost_micro_units"] is None
    assert usage["input_units"] is None and usage["per_role"] == []
    assert usage["observation_count"] == usage["unknown_observation_count"] == len(raw) == 3
    assert set(usage["provenance_ids"]) == {obs.id for obs in raw}
    evidence = detail["usage_evidence"]
    assert evidence["state"] == "USAGE_UNRECONCILED" and evidence["positive_token_units"] is None
    assert evidence["task_usage_records"] == 3
    assert evidence["confirmed_numeric_records"] == (2 if review_status == "OBSERVED" else 1)
    sources = {item["source"]: item["usage"] for item in usage["unreconciled_sources"]}
    assert sources["native_summary"]["total_token_units"] == 140
    assert sources["native_summary"]["cost_coverage"] == "unknown"
    assert sources["magpie_measured"]["total_token_units"] == 140
    assert sources["magpie_measured"]["cost_coverage"] == ("observed" if priced else "unknown")
    assert sources["magpie_measured"]["cost_micro_units"] == (5000 if priced else 0)
    assert sources["other"]["total_token_units"] == 20
    assert sources["other"]["cost_micro_units"] == 2000
    assert sources["other"]["per_role"][0]["role"] == "reviewer"
    assert sources["other"]["cost_coverage"] == ("observed" if review_status == "OBSERVED" else "partial")
    for breakdown in sources.values():
        assert "provenance_ids" not in breakdown
        assert all("provenance_ids" not in role for role in breakdown["per_role"])
    assert "earlier-request" not in json.dumps(usage) and "shared-native-thread" not in json.dumps(usage)
    assert store.list_usage_observations(new.id) == raw and store._conn.total_changes == before
    assert store.usage_summary(new.id)["total_token_units"] == 300
    assert listed[old.id]["total_token_units"] == 140
    assert listed[old.id]["cost_coverage"] == "unknown"


@pytest.mark.parametrize("case,tokens", [("gateway-only", 140), ("different-execution", 160), ("reviewer", 160)])
def test_run_keeps_normal_totals_without_overlapping_executor_sources(read_model, case, tokens):
    model, store, _ = read_model
    task = store.create_task(title="separate observations", executor_kind="codex", binding_ref="fixture")
    store.append_usage_observation(
        task.id, observation_id="gateway", execution_id=task.execution_id, role="executor",
        model_id="fixture", provider_id="fixture", source_kind="magpie_measured", source_id="opaque-gateway",
        status="OBSERVED", input_units=100, output_units=20, cache_read_units=20,
        cache_write_units=0, reasoning_units=0, cost_micro_units=5000,
    )
    if case != "gateway-only":
        store.append_usage_observation(
            task.id, observation_id="different", execution_id=(
                task.execution_id if case == "reviewer" else "different-attempt"
            ), role="reviewer" if case == "reviewer" else "executor",
            model_id="fixture", provider_id="fixture", source_kind="native_summary", source_id="opaque-native",
            status="OBSERVED", input_units=10, output_units=10, cache_read_units=0,
            cache_write_units=0, reasoning_units=0, cost_micro_units=2000,
        )
    usage = model.run_detail(task.id)["usage"]
    assert "unreconciled_sources" not in usage
    assert usage["total_token_units"] == tokens
    assert usage["cost_micro_units"] == (5000 if case == "gateway-only" else 7000)
    assert usage["cost_coverage"] == "observed"


def test_generic_progress_stop_and_unknown_are_not_completion_in_runs_or_goal_timeline(read_model):
    """Reproduce real native/landing progress shapes and an older fenced extension."""
    model, store, control = read_model
    goal, task = _seed_goal_with_task(control, store, "event-truth")
    lease = store._acquire_durable_lease(
        task_id=task.id, execution_id=task.execution_id, lease_owner="legacy-fenced",
    )
    store.transition_to(task.id, "RUNNING")
    rows = [
        ("EXECUTOR_PROGRESS", "Codex", "Read source", {"executor_kind": "codex", "event": {"text": "Read source"}}, "DIAGNOSTIC", "UNKNOWN"),
        ("EXECUTOR_PROGRESS", "Claude Code", "Observe activity", {"executor_kind": "claude_code", "event": {"text": "Observe activity"}}, "DIAGNOSTIC", "UNKNOWN"),
        ("EXECUTOR_PROGRESS", "Landing review parked", "", {"reason": "review_denied_by_window"}, "DIAGNOSTIC", "UNKNOWN"),
        ("EXECUTOR_PROGRESS", "Contradictory progress", "", {"activity_kind": "AGENT_COMPLETED", "status": "COMPLETED"}, "DIAGNOSTIC", "UNKNOWN"),
        ("EXECUTOR_PROGRESS", "OpenCode", "Reading", {"activity_kind": "READ", "progress_kind": "tool"}, "READ", "UNKNOWN"),
        ("EXECUTOR_PROGRESS", "OpenCode Server", "Observed session-bound OpenCode stream progress", {"progress_kind": "stream"}, "DIAGNOSTIC", "UNKNOWN"),
        ("DESKTOP_STOP_REQUESTED", "Stop and retain changes", "", {}, "DIAGNOSTIC", "UNKNOWN"),
        ("EXECUTOR_FINISHED", "Historical explicit finish", "", {}, "AGENT_COMPLETED", "COMPLETED"),
        ("EXECUTOR_COMPLETED", "Native final response", "", {}, "AGENT_COMPLETED", "COMPLETED"),
        ("VALIDATED", "Validation", "", {"validation_exit_code": 0}, "VERIFY", "PASS"),
    ]
    observed = {}
    for code, title, description, metadata, category, status in rows:
        event = store.add_event(task.id, event_type=code, title=title, description=description, metadata=metadata)
        observed[event.id] = (code, category, status)
    # A prior durable writer could persist an arbitrary string as a type.
    for raw in ("FUTURE_EXTENSION", " EXECUTOR_FINISHED ", ""):
        event = store._fenced_add_event(
            lease.run_id, task.id, event_type=raw, title="Unknown historical event",
            metadata={"activity_kind": "AGENT_COMPLETED", "status": "COMPLETED"},
            owner=lease.owner, epoch=lease.epoch,
        )
        observed[event.id] = ("UNKNOWN", "DIAGNOSTIC", "UNKNOWN")
    before = store._conn.total_changes
    snapshot = {"id": goal.id, "status": "RUNNING", "task_links": [
        {"plan_task_id": "T001", "task_id": task.id, "status": "RUNNING"},
    ]}
    detail = model.run_detail(task.id)
    attempt = model.goal_timeline(snapshot)["steps"][0]["attempts"][0]
    for projected in (detail["events"], attempt["events"]):
        by_id = {row["id"]: row for row in projected}
        assert {event_id: (by_id[event_id]["type"], by_id[event_id]["category"], by_id[event_id]["status"])
                for event_id in observed} == observed
        assert any(row["title"] == "Landing review parked" for row in projected)
        assert any(row["title"] == "Codex" and row["description"] == "Read source" for row in projected)
        assert any(row["title"] == "Desktop stop requested" for row in projected)
    assert detail["status"] == attempt["status"] == "RUNNING"
    assert store._conn.total_changes == before  # read models do not rewrite historical data
    assert [event.type for event in store.get_events(task.id)][-3:] == [
        "FUTURE_EXTENSION", " EXECUTOR_FINISHED ", "",
    ]
