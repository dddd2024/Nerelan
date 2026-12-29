from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1.autonomy import AutonomyService
from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.goal_service import GoalService
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.task_runtime import ExecutorRouter
from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator
from reverse_agent.platform_v1.window_report import build_report, render_markdown

from tests.platform_v1.test_unattended_coordinator import (
    _budget_window,
    _parallel_goal,
    _ready_fixture,
)


def _completed_task_window(tmp_path, key="report-completed"):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    window = _budget_window(autonomy, policy_id=key, max_tokens=0, reservation=0)
    goal = _parallel_goal(goals, window.id, key=key, count=1)
    task_id = control.list_goal_tasks(goal.id)[0]["task_id"]

    def execute(task_id):
        return _ready_fixture(store, task_id)

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
        workspace_root=tmp_path, task_executor=execute,
    )
    assert coordinator.tick() == 1
    assert store.get_task(task_id).status == "READY_FOR_REVIEW_FIXTURE"
    return store, control, window, goal, task_id


def _failed_task_window(tmp_path, key="report-failed"):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    window = _budget_window(autonomy, policy_id=key, max_tokens=0, reservation=0)
    goal = _parallel_goal(goals, window.id, key=key, count=1)
    task_id = control.list_goal_tasks(goal.id)[0]["task_id"]

    def execute(task_id):
        store.transition_to(task_id, "PREPARING_WORKSPACE")
        store.transition_to(task_id, "RUNNING_FIXTURE")
        store.transition_to(task_id, "FAILED")
        store._conn.execute(
            "UPDATE tasks SET failure_classification=? WHERE id=?",
            ("execution_failed", task_id),
        )
        return SimpleNamespace(success=False)

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
        workspace_root=tmp_path, task_executor=execute,
    )
    assert coordinator.tick() == 1
    assert store.get_task(task_id).status == "FAILED"
    return store, control, window, goal, task_id


def _blocked_usage_window(tmp_path, key="report-blocked"):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    window = _budget_window(autonomy, policy_id=key, max_tokens=0, reservation=0)
    goal = _parallel_goal(goals, window.id, key=key, count=1)
    task_id = control.list_goal_tasks(goal.id)[0]["task_id"]

    def execute(task_id):
        store.transition_to(task_id, "PREPARING_WORKSPACE")
        store.transition_to(task_id, "RUNNING_FIXTURE")
        store.transition_to(task_id, "FAILED")
        return SimpleNamespace(success=False)

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
        workspace_root=tmp_path, task_executor=execute,
    )
    assert coordinator.tick() == 1
    store._conn.execute(
        "UPDATE platform_autonomous_windows SET status='BLOCKED', "
        "stop_reason='usage_unknown', unknown_observation_count=3 WHERE id=?",
        (window.id,),
    )
    return store, control, window, goal, task_id


def test_report_completed_task_includes_goal_task_and_binding(tmp_path):
    store, control, window, goal, task_id = _completed_task_window(tmp_path)
    report = build_report(control, store, window.id)
    assert report["window_id"] == window.id
    assert report["window"]["status"] in {"ACTIVE", "COMPLETED"}
    assert report["window"]["stop_reason"] == ""
    assert report["window"]["unknown_observation_count"] == 0

    assert len(report["goals"]) == 1
    goal_block = report["goals"][0]
    assert goal_block["id"] == goal.id
    assert goal_block["status"] == "COMPLETED"
    assert len(goal_block["tasks"]) == 1
    task_block = goal_block["tasks"][0]
    assert task_block["id"] == task_id
    assert task_block["status"] == "READY_FOR_REVIEW_FIXTURE"
    assert task_block["failure_classification"] == ""
    assert task_block["executor_kind"] == "deterministic_fixture"
    assert task_block["binding_ref"] == ""

    bindings = report["bindings"]
    assert "" in bindings
    assert bindings[""]["task_count"] == 1
    assert bindings[""]["success_count"] == 1

    markdown = render_markdown(report)
    assert f"# Window report: {window.id}" in markdown
    assert "## Goals" in markdown
    assert goal.title in markdown
    assert "READY_FOR_REVIEW_FIXTURE" in markdown


def test_report_failed_task_counts_failure_classification(tmp_path):
    store, control, window, goal, task_id = _failed_task_window(tmp_path)
    report = build_report(control, store, window.id)

    task_block = report["goals"][0]["tasks"][0]
    assert task_block["status"] == "FAILED"
    assert task_block["failure_classification"] == "execution_failed"

    assert report["failures_by_class"] == {"execution_failed": 1}
    assert report["bindings"][""]["success_count"] == 0

    markdown = render_markdown(report)
    assert "## Failures by class" in markdown
    assert "execution_failed" in markdown


def test_report_blocked_window_shows_stop_reason_and_unknown_observations(tmp_path):
    store, control, window, goal, task_id = _blocked_usage_window(tmp_path)
    report = build_report(control, store, window.id)

    assert report["window"]["status"] == "BLOCKED"
    assert report["window"]["stop_reason"] == "usage_unknown"
    assert report["window"]["unknown_observation_count"] == 3

    markdown = render_markdown(report)
    assert "status: BLOCKED" in markdown
    assert "stop_reason: usage_unknown" in markdown
    assert "unknown_observation_count: 3" in markdown


def test_report_includes_draft_pr_url_when_present(tmp_path):
    store, control, window, goal, task_id = _completed_task_window(tmp_path)
    control.upsert_publication(
        task_id=task_id,
        repository="dddd2024/reverse-agent",
        base_branch="main",
        branch="agent/report",
        status="PENDING",
        request_digest="digest-report",
        pr_number=7,
        pr_url="https://github.com/dddd2024/reverse-agent/pull/7",
    )
    report = build_report(control, store, window.id)
    task_block = report["goals"][0]["tasks"][0]
    assert task_block["draft_pr_url"] == "https://github.com/dddd2024/reverse-agent/pull/7"
    assert report["draft_prs"] == [
        {"task_id": task_id, "pr_url": "https://github.com/dddd2024/reverse-agent/pull/7"}
    ]
    markdown = render_markdown(report)
    assert "https://github.com/dddd2024/reverse-agent/pull/7" in markdown


def test_report_aggregates_tokens_per_binding(tmp_path):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    window = _budget_window(autonomy, policy_id="report-tokens", max_tokens=0, reservation=0)
    goal = _parallel_goal(goals, window.id, key="report-tokens", count=1)
    task_id = control.list_goal_tasks(goal.id)[0]["task_id"]

    def execute(task_id):
        store.transition_to(task_id, "PREPARING_WORKSPACE")
        store.transition_to(task_id, "RUNNING_FIXTURE")
        task = store.get_task(task_id)
        store.append_usage_observation(
            task_id,
            observation_id="report-tokens-1",
            execution_id=task.execution_id,
            role="executor",
            model_id="fixture",
            provider_id="",
            source_kind="fixture",
            source_id="run",
            status="OBSERVED",
            input_units=100,
            output_units=50,
            reasoning_units=10,
            cache_read_units=5,
            cache_write_units=3,
            cost_micro_units=200,
        )
        store.transition_to(task_id, "VALIDATING")
        store.transition_to(task_id, "READY_FOR_REVIEW_FIXTURE")
        return SimpleNamespace(success=True)

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
        workspace_root=tmp_path, task_executor=execute,
    )
    assert coordinator.tick() == 1
    report = build_report(control, store, window.id)
    assert report["bindings"][""]["total_tokens"] == 168
    markdown = render_markdown(report)
    assert "168" in markdown


def test_build_report_unknown_window_raises(tmp_path):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    with pytest.raises(Exception):
        build_report(control, store, "missing-window")


def test_accepted_delivery_costs_aggregate_escalations_durable_acceptance_and_partial_usage(tmp_path):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = _budget_window(autonomy, policy_id="lifecycle-cost", max_tokens=0, reservation=0)

    # Goal 1: real control.escalate_goal_task retry chain + partial usage on retry + AcceptedArtifact + ModelReview ACCEPT.
    failed = store.create_task(title="impl-fail-1", repository="dddd2024/Nerelan")
    rework = store.create_task(title="impl-rework", repository="dddd2024/Nerelan")
    review = store.create_task(title="review-1", repository="dddd2024/Nerelan")
    store._conn.execute("UPDATE tasks SET status='FAILED', failure_classification='check_failed' WHERE id=?", (failed.id,))
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (rework.id,))
    store._conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id=?", (review.id,))

    g1 = control.create_goal(title="Accepted delivery", objective="Finish", repository="dddd2024/Nerelan", idempotency_key="g1", window_id=window.id)
    store._conn.execute("UPDATE platform_goals SET status='COMPLETED', revision=1 WHERE id=?", (g1.id,))
    control.link_goal_task(g1.id, goal_revision=1, plan_task_id="implement", task_id=failed.id, dependencies=(), seq=1)
    control.link_goal_task(g1.id, goal_revision=1, plan_task_id="review", task_id=review.id, dependencies=("implement",), seq=2)
    control.escalate_goal_task(
        g1.id, goal_revision=1, plan_task_id="implement", from_task_id=failed.id, to_task_id=rework.id,
        from_role="coder", to_role="coder", reason="model_review_repair:check:head:baseline",
    )
    store.add_event(review.id, event_type="MODEL_SELECTED", title="sel", description="rev", metadata={"kind": "review", "difficulty": 4})
    store._bind_artifact_evidence(rework.id, category="AcceptedArtifact", label=rework.execution_id, document={"task_id": rework.id, "commit": "a" * 40, "tree": "b" * 40})
    import json
    store._conn.execute(
        "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) "
        "VALUES (?, ?, 'ModelReview', ?, 'accept', 'BOUND', ?, 'mr-digest-1')",
        ("ev-mr-g1", review.id, review.execution_id, json.dumps({"verdict": "ACCEPT", "head": "a" * 40})),
    )

    store.append_usage_observation(
        failed.id, observation_id="u-fail", execution_id=failed.execution_id, role="executor",
        model_id="m", provider_id="p", source_kind="opencode", source_id="1", status="OBSERVED",
        input_units=800, cache_read_units=100, cache_write_units=0, output_units=80, reasoning_units=20, cost_micro_units=120,
    )
    store.append_usage_observation(
        rework.id, observation_id="u-rework", execution_id=rework.execution_id, role="executor",
        model_id="m", provider_id="p", source_kind="opencode", source_id="2", status="PARTIAL",
        input_units=100, cache_read_units=None, cache_write_units=None, output_units=None, reasoning_units=None, cost_micro_units=None,
    )
    store.append_usage_observation(
        review.id, observation_id="u-rev", execution_id=review.execution_id, role="reviewer",
        model_id="r", provider_id="p", source_kind="opencode", source_id="3", status="OBSERVED",
        input_units=200, cache_read_units=0, cache_write_units=0, output_units=40, reasoning_units=0, cost_micro_units=60,
    )

    # Goal 2: landed in platform_landing_state COMPLETE with complete OBSERVED usage -> total_tokens reported cleanly.
    impl2 = store.create_task(title="impl-2", repository="dddd2024/Nerelan")
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (impl2.id,))
    g2 = control.create_goal(title="Merged delivery", objective="Merged", repository="dddd2024/Nerelan", idempotency_key="g2", window_id=window.id)
    control.link_goal_task(g2.id, goal_revision=1, plan_task_id="implement", task_id=impl2.id, dependencies=(), seq=1)
    store._conn.execute(
        "INSERT INTO platform_landing_state (identity, repository, goal_id, pr_number, head_sha, review_round, phase, next_attempt_ms) "
        "VALUES ('land-g2', 'dddd2024/Nerelan', ?, 99, ?, 1, 'COMPLETE', 0)",
        (g2.id, "c" * 40),
    )
    store.append_usage_observation(
        impl2.id, observation_id="u-g2", execution_id=impl2.execution_id, role="executor",
        model_id="m", provider_id="p", source_kind="opencode", source_id="4", status="OBSERVED",
        input_units=300, cache_read_units=50, cache_write_units=0, output_units=40, reasoning_units=10, cost_micro_units=90,
    )

    # Goal 3: EXECUTION_ONLY fixture completion (no durable acceptance) must NOT be counted as accepted delivery.
    fx_task = store.create_task(title="fx", repository="dddd2024/Nerelan")
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW_FIXTURE' WHERE id=?", (fx_task.id,))
    g3 = control.create_goal(title="Fixture-only goal", objective="Fake", repository="dddd2024/Nerelan", idempotency_key="g3", window_id=window.id)
    store._conn.execute("UPDATE platform_goals SET status='COMPLETED' WHERE id=?", (g3.id,))
    control.link_goal_task(g3.id, goal_revision=1, plan_task_id="implement", task_id=fx_task.id, dependencies=(), seq=1)
    store._conn.commit()

    report = build_report(control, store, window.id)
    by_id = {row["goal_id"]: row for row in report["accepted_delivery_costs"]}
    assert g3.id not in by_id
    assert set(by_id) == {g1.id, g2.id}

    d1 = by_id[g1.id]
    assert d1["acceptance_basis"] == "independent_model_review"
    assert d1["attempt_count"] == 3
    assert d1["failed_attempts"] == 1
    assert d1["rework_attempts"] == 1
    assert d1["review_attempts"] == 1
    assert d1["observed_usage_tasks"] == 2
    assert d1["partial_usage_tasks"] == 1
    assert d1["usage_coverage"] == "partial"
    assert d1["total_tokens"] is None
    assert d1["measured_tokens"] == 1000 + 100 + 240
    assert d1["cache_read_tokens"] == 100
    assert d1["cost_coverage"] == "partial"
    assert d1["cost_micro_units"] is None
    assert d1["measured_cost_micro_units"] == 180

    d2 = by_id[g2.id]
    assert d2["acceptance_basis"] == "landing_merged"
    assert d2["usage_coverage"] == "observed"
    assert d2["total_tokens"] == 400
    assert d2["measured_tokens"] == 400
    assert d2["cost_coverage"] == "observed"
    assert d2["cost_micro_units"] == 90
    summary = report["cost_per_accepted_delivery"]
    assert summary["accepted_goal_count"] == 2
    assert summary["observed_usage_deliveries"] == 1
    assert summary["partial_usage_deliveries"] == 1
    assert summary["avg_tokens_per_delivery"] == 400.0
    assert summary["avg_measured_tokens_per_delivery"] == (1340 + 400) / 2
    assert summary["total_attempts"] == 4
    assert summary["total_failed_attempts"] == 1
    assert summary["usage_coverage"] == "partial"
    assert summary["cost_coverage"] == "partial"
    assert summary["avg_cost_micro_units_per_delivery"] == 90.0
    assert "## Accepted delivery unit costs" in render_markdown(report)


def test_amended_goal_revision_cannot_borrow_prior_revision_acceptance():
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = _budget_window(autonomy, policy_id="amend-cost", max_tokens=0, reservation=0)

    g = control.create_goal(title="Amendable", objective="V1", repository="dddd2024/Nerelan", idempotency_key="gamend", window_id=window.id)
    v1_impl = store.create_task(title="v1-impl", repository="dddd2024/Nerelan")
    v1_rev = store.create_task(title="v1-rev", repository="dddd2024/Nerelan")
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (v1_impl.id,))
    store._conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id=?", (v1_rev.id,))
    control.link_goal_task(g.id, goal_revision=1, plan_task_id="implement", task_id=v1_impl.id, dependencies=(), seq=1)
    control.link_goal_task(g.id, goal_revision=1, plan_task_id="review", task_id=v1_rev.id, dependencies=("implement",), seq=2)
    store._bind_artifact_evidence(
        v1_impl.id, category="AcceptedArtifact", label=v1_impl.execution_id,
        document={"task_id": v1_impl.id, "goal_revision": 1, "commit": "a" * 40, "tree": "b" * 40},
    )
    import json
    store._conn.execute(
        "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) "
        "VALUES ('ev-mr-v1', ?, 'ModelReview', ?, 'accept', 'BOUND', ?, 'mr-v1')",
        (v1_rev.id, v1_rev.execution_id, json.dumps({"verdict": "ACCEPT", "head": "a" * 40})),
    )

    # Goal moves to revision 2 with a new unreviewed task in READY_FOR_REVIEW.
    v2_impl = store.create_task(title="v2-impl", repository="dddd2024/Nerelan")
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (v2_impl.id,))
    store._conn.execute("UPDATE platform_goals SET status='COMPLETED', revision=2 WHERE id=?", (g.id,))
    control.link_goal_task(g.id, goal_revision=2, plan_task_id="implement", task_id=v2_impl.id, dependencies=(), seq=1)
    store._conn.commit()

    report = build_report(control, store, window.id)
    assert report["accepted_delivery_costs"] == []
    assert report["cost_per_accepted_delivery"]["accepted_goal_count"] == 0


def test_amended_landed_goal_without_new_tasks_does_not_inherit_prior_landing():
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = _budget_window(autonomy, policy_id="amend-landed", max_tokens=0, reservation=0)

    g = control.create_goal(title="Landed", objective="V1", repository="dddd2024/Nerelan", idempotency_key="g-amend-land", window_id=window.id)
    t1 = store.create_task(title="v1-impl", repository="dddd2024/Nerelan")
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (t1.id,))
    control.link_goal_task(g.id, goal_revision=1, plan_task_id="implement", task_id=t1.id, dependencies=(), seq=1)
    store._conn.execute(
        "INSERT INTO platform_landing_state (identity, repository, goal_id, pr_number, head_sha, review_round, phase, next_attempt_ms) "
        "VALUES ('land-amend', 'dddd2024/Nerelan', ?, 123, ?, 1, 'COMPLETE', 0)",
        (g.id, "a" * 40),
    )
    store._conn.commit()
    control.amend_goal(g.id, expected_revision=1, objective="V2")

    report = build_report(control, store, window.id)
    assert report["accepted_delivery_costs"] == []
    assert report["cost_per_accepted_delivery"]["accepted_goal_count"] == 0


def test_local_delivery_and_advisory_review_findings_count_as_accepted_deliveries():
    import json

    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = _budget_window(autonomy, policy_id="local-and-gate", max_tokens=0, reservation=0)

    # 1. LocalDelivery / DELIVERED goal counts cleanly.
    g_local = control.create_goal(title="Local proj", objective="Deliver locally", repository="local/quota-report", idempotency_key="g-loc", window_id=window.id)
    t_loc = store.create_task(title="local-impl", repository="local/quota-report")
    store._conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id=?", (t_loc.id,))
    store._conn.execute("UPDATE platform_goals SET status='COMPLETED' WHERE id=?", (g_local.id,))
    control.link_goal_task(g_local.id, goal_revision=1, plan_task_id="implement", task_id=t_loc.id, dependencies=(), seq=1)
    _legacy_delivery(store,
        t_loc.id, label=f"nerelan/{g_local.id}", value="a" * 40,
        status="DELIVERED", detail=json.dumps({"goal_id": g_local.id, "task_id": t_loc.id, "commit_sha": "a" * 40}),
    )

    # 2. ModelReview raw REJECT with only low/medium findings passes gate_decision -> accepted.
    g_adv = control.create_goal(title="Advisory review", objective="Fix", repository="dddd2024/Nerelan", idempotency_key="g-adv", window_id=window.id)
    t_impl = store.create_task(title="adv-impl", repository="dddd2024/Nerelan")
    t_rev = store.create_task(title="adv-rev", repository="dddd2024/Nerelan")
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (t_impl.id,))
    store._conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id=?", (t_rev.id,))
    store._conn.execute("UPDATE platform_goals SET status='COMPLETED' WHERE id=?", (g_adv.id,))
    control.link_goal_task(g_adv.id, goal_revision=1, plan_task_id="implement", task_id=t_impl.id, dependencies=(), seq=1)
    control.link_goal_task(g_adv.id, goal_revision=1, plan_task_id="review", task_id=t_rev.id, dependencies=("implement",), seq=2)
    store._bind_artifact_evidence(t_impl.id, category="AcceptedArtifact", label=t_impl.execution_id, document={"task_id": t_impl.id, "goal_revision": 1, "commit": "b" * 40, "tree": "c" * 40})
    store._conn.execute(
        "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) "
        "VALUES ('ev-mr-adv', ?, 'ModelReview', ?, 'reject', 'BOUND', ?, 'mr-adv')",
        (t_rev.id, t_rev.execution_id, json.dumps({"verdict": "REJECT", "findings": [{"severity": "low", "title": "nit"}]})),
    )

    # 3. ModelReview with high severity finding stays rejected and excluded.
    g_blk = control.create_goal(title="Blocking review", objective="Fix", repository="dddd2024/Nerelan", idempotency_key="g-blk", window_id=window.id)
    b_impl = store.create_task(title="blk-impl", repository="dddd2024/Nerelan")
    b_rev = store.create_task(title="blk-rev", repository="dddd2024/Nerelan")
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (b_impl.id,))
    store._conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id=?", (b_rev.id,))
    store._conn.execute("UPDATE platform_goals SET status='COMPLETED' WHERE id=?", (g_blk.id,))
    control.link_goal_task(g_blk.id, goal_revision=1, plan_task_id="implement", task_id=b_impl.id, dependencies=(), seq=1)
    control.link_goal_task(g_blk.id, goal_revision=1, plan_task_id="review", task_id=b_rev.id, dependencies=("implement",), seq=2)
    store._bind_artifact_evidence(b_impl.id, category="AcceptedArtifact", label=b_impl.execution_id, document={"task_id": b_impl.id, "goal_revision": 1, "commit": "d" * 40, "tree": "e" * 40})
    store._conn.execute(
        "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) "
        "VALUES ('ev-mr-blk', ?, 'ModelReview', ?, 'reject', 'BOUND', ?, 'mr-blk')",
        (b_rev.id, b_rev.execution_id, json.dumps({"verdict": "REJECT", "findings": [{"severity": "high", "title": "bug"}]})),
    )
    store._conn.commit()

    report = build_report(control, store, window.id)
    by_id = {row["goal_id"]: row for row in report["accepted_delivery_costs"]}
    assert set(by_id) == {g_local.id, g_adv.id}
    assert by_id[g_local.id]["acceptance_basis"] == "local_delivery"
    assert by_id[g_adv.id]["acceptance_basis"] == "independent_model_review"
    assert g_blk.id not in by_id


def test_agent_planner_usage_is_persisted_and_included_in_accepted_delivery_costs(tmp_path):
    import json
    import subprocess
    from reverse_agent.platform_v1.agent_planner import AgentPlanner, PlannerOutput
    from reverse_agent.platform_v1.goal_service import GoalService

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, capture_output=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

    store = TaskStore(tmp_path / "tasks.sqlite3")
    control = PlatformControlStore(store)
    goals = GoalService(store=store, control_store=control)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = _budget_window(autonomy, policy_id="planner-cost", max_tokens=0, reservation=0)

    def _finish_local_delivery(goal_id: str, title: str, tok_in: int, cost: int):
        task = store.create_task(title=title, repository="dddd2024/Nerelan")
        store._conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id=?", (task.id,))
        store._conn.execute("UPDATE platform_goals SET status='COMPLETED' WHERE id=?", (goal_id,))
        control.link_goal_task(goal_id, goal_revision=1, plan_task_id="T001", task_id=task.id, dependencies=(), seq=1)
        _legacy_delivery(store,
            task.id, label=f"nerelan/{goal_id}", value="a" * 40,
            status="DELIVERED", detail=json.dumps({"goal_id": goal_id, "task_id": task.id, "commit_sha": "a" * 40}),
        )
        store.append_usage_observation(
            task.id, observation_id=f"u-{goal_id}", execution_id=task.execution_id, role="executor",
            model_id="m", provider_id="p", source_kind="opencode", source_id="1", status="OBSERVED",
            input_units=tok_in, cache_read_units=0, cache_write_units=0, output_units=50, reasoning_units=0, cost_micro_units=cost,
        )

    plan_json = json.dumps({"tasks": [{"id": "T001", "title": "impl", "instruction": "do", "difficulty": 2, "kind": "code", "dependencies": []}], "acceptance_criteria": ["ok"]})

    # 1. Codex planner with full counters + micro-cost -> complete observed coverage including planner.
    g_full = control.create_goal(title="Full planner telemetry", objective="Obj1", repository="dddd2024/Nerelan",
                                 orchestration_mode="agent_team", idempotency_key="g-full", window_id=window.id)
    p_full = AgentPlanner(
        goal_service=goals,
        roster_resolver=lambda _role: ("codex", "codex/gpt"),
        binding_model=lambda _ref: "gpt-test",
        repo_dir_for=lambda _repo: str(repo),
        workspace_root=tmp_path / "wt",
        runner=lambda **_: PlannerOutput(
            plan_json, {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 30, "cost_micro_units": 50}
        ),
    )
    assert p_full.start(g_full.id, expected_revision=1, background=False)["status"] == "PLANNED"
    _finish_local_delivery(g_full.id, "t-full", 200, 90)

    # 2. Failed attempt with unknown usage + retry with OpenCode partial counters (no micro-cost).
    g_part = control.create_goal(title="Retry partial planner", objective="Obj2", repository="dddd2024/Nerelan",
                                 orchestration_mode="agent_team", idempotency_key="g-part", window_id=window.id)
    calls = {"n": 0}

    def retry_runner(**_):
        calls["n"] += 1
        if calls["n"] == 1:
            return PlannerOutput("not json", None)
        return PlannerOutput(plan_json, {"input_tokens": 120, "output_tokens": 45})

    p_part = AgentPlanner(
        goal_service=goals,
        roster_resolver=lambda _role: ("opencode", "opencode/cheap"),
        binding_model=lambda _ref: "cheap",
        repo_dir_for=lambda _repo: str(repo),
        workspace_root=tmp_path / "wt",
        runner=retry_runner,
    )
    assert p_part.start(g_part.id, expected_revision=1, background=False)["status"] == "FAILED"
    assert p_part.start(g_part.id, expected_revision=1, background=False)["status"] == "PLANNED"
    _finish_local_delivery(g_part.id, "t-part", 100, 40)

    # 3. Deterministic fast-path adds planning_attempts=1 with confirmed_zero (no penalty).
    g_fast = control.create_goal(title="Fast path", objective="Obj3", repository="dddd2024/Nerelan",
                                 orchestration_mode="agent_team", idempotency_key="g-fast", window_id=window.id)
    p_fast = AgentPlanner(
        goal_service=goals,
        roster_resolver=lambda _role: ("codex", "codex/gpt"),
        binding_model=lambda _ref: "gpt-test",
        repo_dir_for=lambda _repo: str(repo),
        workspace_root=tmp_path / "wt",
        runner=lambda **_: pytest.fail("fast path must not invoke runner"),
    )
    assert p_fast.start(
        g_fast.id, expected_revision=1, background=False,
        fast_path_spec={"difficulty": 2, "allowed_paths": ["README.md"], "validation_checks": [{"profile_id": "python_pytest", "working_directory": "."}]},
    )["status"] == "PLANNED"
    _finish_local_delivery(g_fast.id, "t-fast", 150, 75)
    store._conn.commit()

    report = build_report(control, store, window.id)
    by_id = {row["goal_id"]: row for row in report["accepted_delivery_costs"]}
    assert set(by_id) == {g_full.id, g_part.id, g_fast.id}

    df = by_id[g_full.id]
    assert df["attempt_count"] == 2
    assert df["planning_attempts"] == 1
    assert df["usage_coverage"] == "observed"
    assert df["total_tokens"] == 130 + 250
    assert df["cost_coverage"] == "observed"
    assert df["cost_micro_units"] == 50 + 90

    dp = by_id[g_part.id]
    assert dp["attempt_count"] == 3
    assert dp["planning_attempts"] == 2
    assert dp["failed_attempts"] == 1
    assert dp["usage_coverage"] == "partial"
    assert dp["total_tokens"] is None
    assert dp["measured_tokens"] == 165 + 150
    assert dp["cost_coverage"] == "partial"
    assert dp["cost_micro_units"] is None

    dz = by_id[g_fast.id]
    assert dz["attempt_count"] == 2
    assert dz["planning_attempts"] == 1
    assert dz["usage_coverage"] == "observed"
    assert dz["total_tokens"] == 200
    assert dz["cost_coverage"] == "observed"
    assert dz["cost_micro_units"] == 75
    assert report["cost_per_accepted_delivery"]["total_planning_attempts"] == 4


def test_agent_planner_unsettled_attempt_and_error_redaction_hold_lifecycle_invariants(tmp_path, monkeypatch):
    import json
    import sqlite3
    import subprocess
    from reverse_agent.platform_v1.agent_planner import AgentPlanner, PlannerOutput
    from reverse_agent.platform_v1.goal_service import GoalService

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, capture_output=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

    store = TaskStore(tmp_path / "tasks.sqlite3")
    control = PlatformControlStore(store)
    goals = GoalService(store=store, control_store=control)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = _budget_window(autonomy, policy_id="planner-safety", max_tokens=0, reservation=0)

    # 1. Pre-call persistence failure prevents invoking the paid planner runner.
    g_block = control.create_goal(title="Block before call", objective="Obj", repository="dddd2024/Nerelan",
                                  orchestration_mode="agent_team", idempotency_key="g-blk-pre", window_id=window.id)
    invoked = {"count": 0}
    orig_record = control.record_planning_usage
    monkeypatch.setattr(control, "record_planning_usage", lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("disk full")))
    p_block = AgentPlanner(
        goal_service=goals,
        roster_resolver=lambda _role: ("codex", "codex/gpt"),
        binding_model=lambda _ref: "gpt-test",
        repo_dir_for=lambda _repo: str(repo),
        workspace_root=tmp_path / "wt",
        runner=lambda **_: (invoked.__setitem__("count", invoked["count"] + 1) or PlannerOutput("{}", None)),
    )
    res_block = p_block.start(g_block.id, expected_revision=1, background=False)
    assert res_block["status"] == "FAILED" and res_block["error"] == "planning_usage_persist_failed"
    assert invoked["count"] == 0
    monkeypatch.setattr(control, "record_planning_usage", orig_record)

    # 2. Failed settlement leaves RUNNING/unknown attempt + untrusted secret-bearing role is stripped,
    #    keeping subsequent delivery coverage incomplete ("partial") rather than silently understating cost.
    g_repro = control.create_goal(title="Settle failure + redaction", objective="Obj", repository="dddd2024/Nerelan",
                                  orchestration_mode="agent_team", idempotency_key="g-repro", window_id=window.id)
    bad_plan = json.dumps({"tasks": [{"id": "T001", "title": "x", "instruction": "y", "agent_role": "sk-secret1234567890", "kind": "code", "difficulty": 2}]})
    good_plan = json.dumps({"tasks": [{"id": "T001", "title": "x", "instruction": "y", "kind": "code", "difficulty": 2, "dependencies": []}], "acceptance_criteria": ["ok"]})

    # First attempt: bad role + settlement fails -> pre-recorded RUNNING/unknown row stays.
    orig_settle = control.settle_planning_usage
    monkeypatch.setattr(control, "settle_planning_usage", lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    p1 = AgentPlanner(
        goal_service=goals,
        roster_resolver=lambda _role: ("codex", "codex/gpt"),
        binding_model=lambda _ref: "gpt-test",
        repo_dir_for=lambda _repo: str(repo),
        workspace_root=tmp_path / "wt",
        runner=lambda **_: PlannerOutput(bad_plan, {"input_tokens": 50, "cached_input_tokens": 0, "output_tokens": 10, "cost_micro_units": 50}),
    )
    assert p1.start(g_repro.id, expected_revision=1, background=False)["status"] == "FAILED"

    # Second attempt: settlement succeeds with bad role -> error payload stripped and unknown usage keys allowlisted.
    monkeypatch.setattr(control, "settle_planning_usage", orig_settle)
    p2 = AgentPlanner(
        goal_service=goals,
        roster_resolver=lambda _role: ("codex", "codex/gpt"),
        binding_model=lambda _ref: "gpt-test",
        repo_dir_for=lambda _repo: str(repo),
        workspace_root=tmp_path / "wt",
        runner=lambda **_: PlannerOutput(bad_plan, {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5, "cost_micro_units": 5, "secret_note": 99}),
    )
    assert p2.start(g_repro.id, expected_revision=1, background=False)["status"] == "FAILED"

    # Third attempt succeeds cleanly with complete counters + micro-cost.
    p3 = AgentPlanner(
        goal_service=goals,
        roster_resolver=lambda _role: ("codex", "codex/gpt"),
        binding_model=lambda _ref: "gpt-test",
        repo_dir_for=lambda _repo: str(repo),
        workspace_root=tmp_path / "wt",
        runner=lambda **_: PlannerOutput(good_plan, {"input_tokens": 20, "cached_input_tokens": 0, "output_tokens": 10, "cost_micro_units": 20}),
    )
    assert p3.start(g_repro.id, expected_revision=1, background=False)["status"] == "PLANNED"

    rows = control.list_goal_planning_usage(g_repro.id)
    assert len(rows) == 3
    assert rows[0]["status"] == "RUNNING" and rows[0]["usage_status"] == "unknown"
    assert rows[1]["error"] == "unsupported_agent_role"
    assert "sk-secret" not in rows[1]["error"]
    assert "secret_note" not in json.loads(rows[1]["usage_json"])

    task = store.create_task(title="impl-repro", repository="dddd2024/Nerelan")
    store._conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id=?", (task.id,))
    store._conn.execute("UPDATE platform_goals SET status='COMPLETED' WHERE id=?", (g_repro.id,))
    control.link_goal_task(g_repro.id, goal_revision=1, plan_task_id="T001", task_id=task.id, dependencies=(), seq=1)
    _legacy_delivery(store,
        task.id, label=f"nerelan/{g_repro.id}", value="a" * 40,
        status="DELIVERED", detail=json.dumps({"goal_id": g_repro.id, "task_id": task.id, "commit_sha": "a" * 40}),
    )
    store.append_usage_observation(
        task.id, observation_id="u-repro", execution_id=task.execution_id, role="executor",
        model_id="m", provider_id="p", source_kind="opencode", source_id="1", status="OBSERVED",
        input_units=100, cache_read_units=0, cache_write_units=0, output_units=20, reasoning_units=0, cost_micro_units=90,
    )
    store._conn.commit()

    report = build_report(control, store, window.id)
    row = report["accepted_delivery_costs"][0]
    assert row["planning_attempts"] == 3
    assert row["usage_coverage"] == "partial"
    assert row["total_tokens"] is None
    assert row["cost_coverage"] == "partial"
    assert row["cost_micro_units"] is None

    # 3. Planning-usage table discovery or per-goal read errors must NOT restore complete coverage.
    class _LockedConn:
        def __init__(self, inner, fail_substr: str):
            self._inner = inner
            self._fail_substr = fail_substr

        def execute(self, sql, params=()):
            if self._fail_substr in sql:
                raise sqlite3.OperationalError("database is locked")
            return self._inner.execute(sql, params)

    real_conn = store._conn
    try:
        for fail_sql in ("FROM platform_goal_planning_usage", "name = 'platform_goal_planning_usage'"):
            store._conn = _LockedConn(real_conn, fail_sql)
            locked_report = build_report(control, store, window.id)
            locked_row = locked_report["accepted_delivery_costs"][0]
            assert locked_row["usage_coverage"] == "partial"
            assert locked_row["total_tokens"] is None
            assert locked_row["cost_coverage"] == "partial"
            assert locked_row["cost_micro_units"] is None
            assert locked_row["cost_equivalent_tokens"] is None
    finally:
        store._conn = real_conn


@pytest.mark.parametrize(
    "source_kind,status,input_units,price,expected_coverage,expected_cash",
    [
        ("assistant_message", "OBSERVED", 168, 0, "unknown", None),
        ("step_finish", "OBSERVED", 168, 0, "unknown", None),
        ("assistant_message", "OBSERVED", 168, None, "unknown", None),
        ("assistant_message", "PARTIAL", None, 0, "unknown", None),
        ("assistant_message", "OBSERVED", 0, 0, "observed", 0),
        ("assistant_message", "OBSERVED", 168, 90, "observed", 90),
        ("assistant_message", "PARTIAL", 168, 90, "partial", None),
    ],
)
def test_accepted_delivery_cash_coverage_does_not_treat_unpriced_local_zero_as_exact(
    tmp_path, source_kind, status, input_units, price, expected_coverage, expected_cash
):
    store, control, window, goal, task_id = _completed_task_window(tmp_path)
    task = store.get_task(task_id)
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task_id,))
    store._conn.execute(
        "INSERT INTO platform_landing_state (identity, repository, goal_id, pr_number, head_sha, "
        "review_round, phase, next_attempt_ms) VALUES ('cash-fixture', ?, ?, 99, ?, 1, 'COMPLETE', 0)",
        (goal.repository, goal.id, "c" * 40),
    )
    store.append_usage_observation(
        task_id, observation_id="legacy-or-priced", execution_id=task.execution_id, role="executor",
        model_id="fixture", provider_id="fixture", source_kind=source_kind,
        source_id="fixed-receipt", status=status, input_units=input_units,
        output_units=0, reasoning_units=0, cache_read_units=0, cache_write_units=0,
        cost_micro_units=price,
    )
    report = build_report(control, store, window.id)
    delivery, = report["accepted_delivery_costs"]
    assert (delivery["cost_coverage"], delivery["cost_micro_units"]) == (expected_coverage, expected_cash)
    assert delivery["measured_cost_micro_units"] == (90 if price == 90 else expected_cash)
    assert report["cost_per_accepted_delivery"]["avg_cost_micro_units_per_delivery"] == expected_cash
    assert store.list_usage_observations(task_id)[0].cost_micro_units == price
    assert delivery["measured_tokens"] == (input_units or 0)


def test_accepted_delivery_cash_keeps_explicit_priced_gateway_zero(tmp_path):
    from reverse_agent.model_access.magpie_usage import parse_usage_request
    from reverse_agent.platform_v1.real_settlement import reconcile_task_usage_from_magpie

    store, control, window, goal, task_id = _completed_task_window(tmp_path)
    task = store.get_task(task_id)
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task_id,))
    store._conn.execute(
        "INSERT INTO platform_landing_state (identity, repository, goal_id, pr_number, head_sha, "
        "review_round, phase, next_attempt_ms) VALUES ('cash-fixture', ?, ?, 99, ?, 1, 'COMPLETE', 0)",
        (goal.repository, goal.id, "c" * 40),
    )
    store.add_event(task_id, event_type="EXECUTOR_COMPLETED", title="Synthetic request",
                    metadata={"request_id": "same-exact-request"})
    receipt = parse_usage_request({
        "rid": "same-exact-request", "providerAccount": "fixture-account", "model": "fixture",
        "t": "2026-12-14T00:00:00Z", "priced": True, "cost": 0,
        "in": 20, "out": 40, "reasoning": 8, "cache_read": 100, "cache_write": 0, "cache_write_1h": 0,
    })
    settlement = reconcile_task_usage_from_magpie(store, task, usage_rows=[receipt])
    assert settlement["status"] == "reconciled"
    assert settlement["requests"] == 1
    assert settlement["cost_micro_units"] == 0
    report = build_report(control, store, window.id)
    delivery, = report["accepted_delivery_costs"]
    assert (delivery["usage_coverage"], delivery["total_tokens"]) == ("observed", 168)
    assert (delivery["cost_coverage"], delivery["cost_micro_units"]) == ("observed", 0)
    assert report["cost_per_accepted_delivery"]["avg_cost_micro_units_per_delivery"] == 0


@pytest.mark.parametrize("case", ["partial", "observed", "only-overlap", "late", "separate", "mixed"])
def test_window_uses_only_attributable_observations(tmp_path, case):
    store, control, window, goal, tid = _completed_task_window(tmp_path)
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (tid,))
    store._conn.execute(
        "INSERT INTO platform_landing_state (identity, repository, goal_id, pr_number, head_sha, "
        "review_round, phase, next_attempt_ms) VALUES ('overlap', ?, ?, 99, ?, 1, 'COMPLETE', 0)",
        (goal.repository, goal.id, "c" * 40),
    )

    def add(source, role, execution, units, price, status="OBSERVED"):
        store.append_usage_observation(
            tid, observation_id=source + execution, execution_id=execution, role=role,
            model_id="fixture", provider_id="fixture", source_kind=source, source_id=source + execution,
            status=status, input_units=units, output_units=20 if units == 100 else 10,
            cache_read_units=20 if units == 100 else 0, cache_write_units=0 if status == "OBSERVED" else None,
            reasoning_units=0 if status == "OBSERVED" else None, cost_micro_units=price,
        )

    add("native_summary", "executor", "first", 100, None if case == "partial" else 4000,
        "PARTIAL" if case == "partial" else "OBSERVED")
    add("magpie_measured", "executor", "second" if case == "separate" else "first", 100, 5000)
    if case != "only-overlap":
        add("assistant_message", "reviewer", "first", 10, 2000)
    if case == "mixed":
        add("native_summary", "executor", "third", 100, 4000)
    # In the late case the gateway row was appended after the window claim ended.
    store._conn.execute(
        "UPDATE task_usage_observations SET window_id=? WHERE task_id=? AND (? OR source_kind!='magpie_measured')",
        (window.id, tid, case != "late"),
    )
    original = store.list_usage_observations(tid)
    settled = control.get_window(window.id)
    changes = store._conn.total_changes
    report = build_report(control, store, window.id)
    assert store.list_usage_observations(tid) == original and store._conn.total_changes == changes
    assert report["window"]["observed_token_units"] == settled.observed_token_units
    assert report["window"]["observed_cost_micro_units"] == settled.observed_cost_micro_units
    delivery, = report["accepted_delivery_costs"]
    summary = report["cost_per_accepted_delivery"]
    binding = report["bindings"][""]
    if case == "separate":
        assert delivery["total_tokens"] == report["window"]["raw_token_units"] == binding["total_tokens"] == 300
        assert delivery["cost_equivalent_tokens"] == binding["cost_equivalent_tokens"] == 264
        assert summary["avg_cost_micro_units_per_delivery"] == 11000
        return

    expected, cash, cache = {"only-overlap": (None, None, None), "mixed": (160, 6000, 20)}.get(case, (20, 2000, 0))
    assert delivery["measured_tokens"] == summary["avg_measured_tokens_per_delivery"] == expected
    assert delivery["measured_cost_micro_units"] == cash
    assert delivery["cache_read_tokens"] == cache
    assert delivery["usage_coverage"] == delivery["cost_coverage"] == ("unknown" if expected is None else "partial")
    assert delivery["total_tokens"] is delivery["cost_equivalent_tokens"] is delivery["cost_micro_units"] is None
    assert summary["avg_tokens_per_delivery"] is summary["avg_cost_micro_units_per_delivery"] is None
    assert summary["avg_cost_equivalent_per_delivery"] is None
    assert binding["total_tokens"] is binding["cost_equivalent_tokens"] is report["window"]["raw_token_units"] is None
    assert report["window"]["measured_raw_token_units"] == binding["measured_tokens"] == expected
    assert report["window"]["unreconciled_observation_count"] == (1 if case == "late" else 2)
    assert all(value is None for value in report["window"]["raw_token_counters"].values())
    assert "UNRECONCILED" in render_markdown(report)


def _opencode_delivery_window(tmp_path, single):
    store, control, window, goal, tid = _completed_task_window(tmp_path)
    store._conn.execute(
        "UPDATE tasks SET status='READY_FOR_REVIEW', executor_kind='opencode', orchestration_mode=? WHERE id=?",
        ("single" if single else "sequential_team", tid))
    store._conn.execute(
        "INSERT INTO platform_landing_state (identity,repository,goal_id,pr_number,head_sha,review_round,phase,next_attempt_ms)"
        " VALUES ('sample',?,?,99,?,1,'COMPLETE',0)", (goal.repository, goal.id, "c" * 40))
    return store, control, window, store.get_task(tid)


@pytest.mark.parametrize("case", ["team", "single", "independent", "steps", "unmarked", "partial", "mismatch",
                                  "late", "another_epoch", "matching_price", "conflicting_price",
                                  "late_local", "late_message", "late_both", "legacy_proxy_zero", "partial_prices"])
def test_opencode_and_gateway_are_not_additive_in_runs_or_delivery_reports(tmp_path, case):
    from reverse_agent.model_access.magpie_usage import parse_usage_request
    from reverse_agent.platform_v1.real_settlement import reconcile_task_usage_from_magpie
    from reverse_agent.platform_v1.run_read_model import RunReadModel
    from tests.platform_v1.test_magpie_reported_credit_receipts import _wire

    single = case in {"single", "independent", "steps", "late_message", "late_both"}
    store, control, window, task = _opencode_delivery_window(tmp_path, single)
    tid = task.id

    def add(role, amount, source="assistant_message", suffix="", price=None):
        key = f"msg-{role}{suffix}"
        store.append_usage_observation(
            tid, observation_id=key, execution_id=task.execution_id, role=role, model_id="gpt-5", provider_id="fixture",
            source_kind=source, source_id=key, status="OBSERVED", input_units=amount, output_units=0,
            cache_read_units=0, cache_write_units=0, reasoning_units=0, cost_micro_units=price)

    roles = [("executor", 100_000)] if single else [("planner", 10_000), ("coder", 30_000), ("reviewer", 20_000)]
    gateway = []
    for role, amount in roles:
        rid, session = f"rid-{role}", f"session-{role}"
        meta = {"agent_session_id": session, "request_ids": [rid]}
        store.add_event(tid, event_type="EXECUTOR_COMPLETED", title="receipt", metadata=meta)
        if case != "unmarked":
            store.add_event(tid, event_type="EXECUTOR_FINISHED", title="role",
                            metadata=dict(meta, role=role, execution_id=task.execution_id))
        if case not in {"matching_price", "conflicting_price", "late_local", "late_message", "late_both",
                        "legacy_proxy_zero"}:
            add(role, amount, price=10_000 if case == "partial_prices" and role == "planner" else None)
        if case != "partial" or role != "reviewer":
            wire = _wire(rid, 1, session=session, model="gpt-5", **{"in": amount, "out": int(case == "mismatch")})
            gateway.append(parse_usage_request(wire))
    if case == "independent":
        add("reviewer", 20_000, suffix="-external", price=900)
    if case in {"steps", "late_message", "late_both"}:
        add("executor", 100_000, "step_finish", ":part")
    if case not in {"steps", "late_message"}:
        assert reconcile_task_usage_from_magpie(store, task, usage_rows=gateway)["status"] == "reconciled"
    if case in {"matching_price", "conflicting_price", "legacy_proxy_zero"}:
        # Local observations can arrive after gateway reconciliation.
        for role, amount in roles:
            add(role, amount, price={"matching_price": 10_000, "conflicting_price": 1000, "legacy_proxy_zero": 0}[case])
    store._conn.execute(
        "UPDATE task_usage_observations SET window_id=? WHERE task_id=? AND (? OR source_kind!='magpie_measured')",
        (window.id, tid, case != "late"))
    if case in {"late_local", "late_message", "late_both"}:
        # The claim is already closed, so a late observation has no window.
        for role, amount in roles:
            add(role, amount)
    if case == "another_epoch":
        store._conn.execute(
            "UPDATE task_usage_observations SET claim_epoch=2 WHERE task_id=? AND source_kind='magpie_measured'", (tid,))
    raw = store.list_usage_observations(tid)
    before = store._conn.total_changes
    model = RunReadModel(store=store, control_store=control)
    detail = model.run_detail(tid)
    usage = detail["usage"]
    assert usage == model.list_runs()["runs"][0]["usage"]
    report = build_report(control, store, window.id)
    delivery, = report["accepted_delivery_costs"]
    assert store.list_usage_observations(tid) == raw and store._conn.total_changes == before
    assert store.usage_summary(tid)["total_token_units"] == sum(r.input_units + r.output_units for r in raw)
    expected = 120_000 if case == "independent" else 100_000 if single else 60_000
    assert delivery["measured_tokens"] == expected
    if case in {"unmarked", "partial", "mismatch", "another_epoch", "conflicting_price"}:
        assert usage["total_token_units"] is usage["cost_micro_units"] is None
        assert detail["usage_evidence"]["state"] == "USAGE_UNRECONCILED"
        sources = {item["source"]: item["usage"] for item in usage["unreconciled_sources"]}
        assert sources["other"]["total_token_units"] == expected
        assert sources["magpie_measured"]["total_token_units"] == sum(
            r.input_units + r.output_units for r in raw) - expected
        assert report["window"]["raw_token_units"] is delivery["total_tokens"] is delivery["cost_micro_units"] is None
        assert report["window"]["measured_raw_token_units"] == expected
        assert delivery["usage_coverage"] == "partial"
    else:
        assert usage["total_token_units"] == report["window"]["raw_token_units"] == delivery["total_tokens"] == expected
        assert report["cost_per_accepted_delivery"]["avg_tokens_per_delivery"] == expected
        assert {r["role"] for r in usage["per_role"]} == {r.role for r in raw if r.source_kind != "magpie_measured"}
        if case == "matching_price":
            assert usage["cost_micro_units"] == delivery["measured_cost_micro_units"] == 30_000
            assert usage["cost_coverage"] == delivery["cost_coverage"] == "observed"
        elif case not in {"steps", "late_message"}:
            # Keep the positive gateway amount once without pricing missing roles as zero.
            subtotal = len(gateway) * 10_000 + (900 if case == "independent" else 0)
            assert usage["cost_micro_units"] == delivery["measured_cost_micro_units"] == subtotal
            assert usage["cost_coverage"] == delivery["cost_coverage"] == "partial"
            assert delivery["cost_micro_units"] is None
            assert report["cost_per_accepted_delivery"]["avg_cost_micro_units_per_delivery"] is None


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("case", ["missing", "steps", "priced", "unbound", "extra_session", "cross_epoch",
                                  "other_role", "same_count", "conflict", "gateway_missing", "complete",
                                  "whole_role", "partial", "mixed_windows", "other_execution", "repeated_id",
                                  "missing_execution", "missing_identity", "changed_execution", "session_only"])
def test_missing_message_in_an_observed_role_keeps_only_a_proven_gateway_subtotal(tmp_path, case, reverse):
    from reverse_agent.model_access.magpie_usage import parse_usage_request
    from reverse_agent.platform_v1.magpie_usage_ingest import reconcile_task_settlements
    from reverse_agent.platform_v1.real_settlement import reconcile_task_usage_from_magpie
    from reverse_agent.platform_v1.run_read_model import RunReadModel
    from reverse_agent.platform_v1.usage_ledger import binding_token_totals, task_feedback_metrics, task_token_records
    from tests.platform_v1.test_magpie_reported_credit_receipts import _wire

    store, control, window, task = _opencode_delivery_window(tmp_path, False)
    tid = task.id
    store._conn.execute("UPDATE tasks SET binding_ref='gpt-5' WHERE id=?", (tid,))
    task = store.get_task(tid)
    gateway = []
    for i, (role, units) in enumerate([("planner", 10_000), ("coder", 10_000), ("coder", 20_000), ("reviewer", 20_000)]):
        rid = f"request-{i}"
        session = "other" if i == 2 and case == "extra_session" else role
        if not (case in {"same_count", "repeated_id"} and i == 2):
            ids = [rid, rid] if case == "repeated_id" and i == 1 else [rid]
            meta = {"agent_session_id": session, "request_ids": ids, "execution_id": task.execution_id}
            if case != "unbound":
                meta["role"] = role
            if case == "missing_execution" and i == 2:
                meta.pop("execution_id")
            if case == "changed_execution" and i == 2:
                meta["execution_id"] = "earlier"
            if case == "session_only" and i == 2:
                meta.pop("request_ids")
            store.add_event(tid, event_type="EXECUTOR_FINISHED", title="recorded", metadata=meta)
        if ((i != 2 or case in {"complete", "gateway_missing", "other_role", "whole_role", "partial"})
                and not (case == "whole_role" and i == 3)):
            local_role = "reviewer" if i == 2 and case == "other_role" else role
            store.append_usage_observation(
                tid, observation_id=f"local-{i}", execution_id=task.execution_id, role=local_role,
                model_id="gpt-5", provider_id="fixture", source_kind="step_finish" if case == "steps" else "assistant_message",
                source_id=f"msg-{i}:p" if case == "steps" else f"msg-{i}",
                status="PARTIAL" if case == "partial" and i == 2 else "OBSERVED",
                input_units=units if case != "other_role" or i != 2 else 0, output_units=2,
                cache_read_units=99 if case == "conflict" and i == 0 else 3, cache_write_units=4, reasoning_units=1,
                cost_micro_units=5000 if i == 0 and case == "priced" else None)
        if i == 2 and case in {"gateway_missing", "same_count", "repeated_id"}:
            continue
        count = 30_000 if i == 1 and case in {"same_count", "repeated_id"} else units
        wire = _wire(rid, 1, session=session, model="gpt-5",
                     **{"in": count, "out": 2, "cache_read": 3, "cache_write": 4, "reasoning": 1})
        if case == "missing_identity" and i == 2:
            wire.pop("providerAccount")
        gateway.append(parse_usage_request(wire))
    result = reconcile_task_usage_from_magpie(store, task, usage_rows=gateway[::-1] if reverse else gateway)
    assert result["requests"] == len(gateway)
    epoch = store._conn.execute("SELECT epoch FROM platform_coordinator_claims WHERE task_id=?", (tid,)).fetchone()[0]
    store._conn.execute("UPDATE task_usage_observations SET window_id=?, claim_epoch=? WHERE task_id=?",
                        (window.id, epoch, tid))
    if case == "cross_epoch":
        store._conn.execute("UPDATE task_usage_observations SET claim_epoch=0 WHERE id='local-1'")
    if case == "mixed_windows":
        store._conn.execute("UPDATE task_usage_observations SET window_id='' WHERE id='local-1'")
    if case == "other_execution":
        store.append_usage_observation(
            tid, observation_id="another", execution_id="earlier", role="reviewer",
            model_id="gpt-5", provider_id="fixture", source_kind="assistant_message", source_id="unrelated",
            status="OBSERVED", input_units=7, output_units=0, cache_read_units=0, cache_write_units=0, reasoning_units=0)
    original = store.list_usage_observations(tid)
    evidence = store.get_task(tid).evidence_refs
    assert all(r.status == "OBSERVED" for r in original) == (case != "partial")
    before = store._conn.total_changes
    entry, = task_token_records(store)
    report = build_report(control, store, window.id)
    delivery, = report["accepted_delivery_costs"]
    runs = RunReadModel(store=store, control_store=control).run_detail(tid)["usage"]
    settled = reconcile_task_settlements(store, [])["tasks"][tid]
    price = task_feedback_metrics(store, tid)["cost_units"]
    assert not settled["confirmed_zero"] and settled["credit_debit"] is None and not settled["attribution_complete"]
    assert store.list_usage_observations(tid) == original and store.get_task(tid).evidence_refs == evidence
    assert store._conn.total_changes == before
    if case == "complete":
        assert entry["tokens"]["input"] == 60_000 and not entry["cache_read_partial"]
        assert price == settled["list_price_estimate_usd"] and price > 0
        assert runs["total_token_units"] == report["window"]["raw_token_units"] == delivery["total_tokens"] == 60_040
        return
    proven = case in {"missing", "steps", "priced", "whole_role", "partial", "other_execution"}
    extra = 7 if case == "other_execution" else 0
    expected = 60_000 + extra if proven or case == "gateway_missing" else 40_000
    assert entry["tokens"]["input"] == binding_token_totals([entry])["gpt-5"]["input"] == expected
    assert entry["cache_read_partial"] and price is settled["list_price_estimate_usd"] is None
    assert runs["total_token_units"] is report["window"]["raw_token_units"] is delivery["total_tokens"] is None
    assert len(runs["unreconciled_sources"]) == 2
    if proven:
        assert entry["tokens"] == {"input": expected, "output": 12, "reasoning": 4, "cache_read": 12, "cache_write": 16}
        if case in {"missing", "steps", "priced"}:
            assert sorted(r["usage"]["total_token_units"] for r in runs["unreconciled_sources"]) == [40_030, 60_040]
        assert report["window"]["measured_raw_token_units"] == 60_040
        assert delivery["measured_tokens"] == 60_040 + extra
        assert report["bindings"]["gpt-5"]["measured_tokens"] == 60_040
        assert delivery["usage_coverage"] == "partial" and delivery["cost_micro_units"] is None
        assert delivery["measured_cost_micro_units"] == (5000 if case == "priced" else None)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("case,ledger,window_units,delivery_units", [
    ("extra_planner", 20_000, 20_003, 20_003), ("missing_execution", 20_000, 20_002, 20_002),
    ("cleanup_only", 40_000, 40_004, 40_004), ("partial_over", 40_000, 40_003, 70_004),
    ("two_partial_over", 30_000, 30_002, 70_004), ("partial_cache_over", 40_000, 40_003, 60_005),
    ("partial_no_execution", 40_000, 40_003, 50_004), ("partial_compatible", 60_000, 60_004, 60_004),
    ("cleanup_and_gap", 60_000, 60_004, 60_004),
])
def test_role_subtotal_never_masks_conflicting_or_unbound_readings(
    tmp_path, case, ledger, window_units, delivery_units, reverse,
):
    from reverse_agent.model_access.magpie_usage import parse_usage_request
    from reverse_agent.platform_v1.real_settlement import reconcile_task_usage_from_magpie
    from reverse_agent.platform_v1.usage_ledger import task_token_records
    from tests.platform_v1.test_magpie_reported_credit_receipts import _wire

    store, control, window, task = _opencode_delivery_window(tmp_path, False)
    tid = task.id
    store._conn.execute("UPDATE tasks SET binding_ref='gpt-5' WHERE id=?", (tid,))
    task = store.get_task(tid)
    gateway = []
    for i, (role, units) in enumerate([("planner", 10), ("coder", 10), ("coder", 20), ("reviewer", 20)]):
        rid = f"req-{i}"
        meta = dict(role=role, agent_session_id=role, request_ids=[rid], execution_id=task.execution_id)
        if i == 2 and case in {"missing_execution", "partial_no_execution"}:
            meta.pop("execution_id")
        store.add_event(tid, event_type="EXECUTOR_FINISHED", title="done", metadata=meta)
        wire = _wire(rid, 1, session=role, model="gpt-5", **{"in": units * 1000, "out": 0, "cache_read": 1})
        gateway.append(parse_usage_request(wire))

    local = [("planner", 10), ("coder", 10)]
    if case == "extra_planner":
        local = [("planner", 5), ("planner", 5), ("coder", 10)]
    elif case != "missing_execution":
        if case != "cleanup_and_gap":
            second = {"partial_over": 30, "two_partial_over": 30, "partial_cache_over": 20, "cleanup_only": 0}
            local.append(("coder", second.get(case, 10)))
        local.append(("reviewer", 20))
    for i, (role, units) in enumerate(local):
        partial = (case.startswith("partial_") and i == 2) or (case == "two_partial_over" and role == "coder")
        store.append_usage_observation(
            tid, observation_id=f"msg-{i}", execution_id=task.execution_id, role=role, model_id="gpt-5",
            provider_id="fixture", source_kind="assistant_message", source_id=f"msg-{i}",
            status="PARTIAL" if partial else "OBSERVED", input_units=units * 1000, output_units=0,
            cache_read_units=2 if case == "partial_cache_over" and partial else 1, cache_write_units=0, reasoning_units=0)
    if case.startswith("cleanup_"):
        store.append_usage_observation(
            tid, observation_id="cleanup", execution_id=task.execution_id, role="coder", model_id="gpt-5",
            provider_id="fixture", source_kind="cleanup_unconfirmed", source_id="tree", status="UNKNOWN")
    assert reconcile_task_usage_from_magpie(store, task, usage_rows=gateway[::-1] if reverse else gateway)["requests"] == 4
    store._conn.execute("UPDATE task_usage_observations SET window_id=?, claim_epoch=1 WHERE task_id=?", (window.id, tid))
    before = store._conn.total_changes
    record, = task_token_records(store)
    report = build_report(control, store, window.id)
    delivery, = report["accepted_delivery_costs"]
    assert store._conn.total_changes == before
    # Window counters require OBSERVED. A delivery also retains the known
    # components of PARTIAL messages even when a receipt contradicts them.
    assert record["tokens"]["input"] == ledger
    assert report["window"]["measured_raw_token_units"] == report["bindings"]["gpt-5"]["measured_tokens"] == window_units
    assert delivery["measured_tokens"] == delivery_units
    assert record["cache_read_partial"] and delivery["usage_coverage"] == "partial"
    assert report["window"]["raw_token_units"] is delivery["total_tokens"] is delivery["cost_micro_units"] is None


@pytest.mark.parametrize("parts", [[(120, .007)], [(50, .004), (70, .003)]])
@pytest.mark.parametrize("message_price,gateway_price,epoch,expected", [
    (0, None, None, "partial"), (.003, None, None, "unknown"), (.007, None, None, "observed"),
    (.003, .003, None, "split"), (0, .007, None, "partial"), (0, .003, None, "split"),
    (.007, .007, None, "observed"), (.007, .007, 0, "split"), (.007, .007, 2, "split"),
])
def test_late_message_keeps_step_price_and_claim_evidence(tmp_path, parts, message_price, gateway_price, epoch, expected):
    import json
    from reverse_agent.model_access.magpie_usage import parse_usage_request
    from reverse_agent.platform_v1.opencode_evidence import _extract_usage_observations, _persist_usage_observations
    from reverse_agent.platform_v1.real_settlement import reconcile_task_usage_from_magpie
    from reverse_agent.platform_v1.run_read_model import RunReadModel
    from tests.platform_v1.test_magpie_reported_credit_receipts import _wire

    store, control, window, task = _opencode_delivery_window(tmp_path, True)
    tid = task.id

    def write(units, **fields):
        fields["tokens"] = {"input": units, "output": 0, "cache": {"read": 0, "write": 0}, "reasoning": 0}
        observations = _extract_usage_observations(json.dumps(fields), task_id=tid, execution_id=task.execution_id,
                                                   role="executor", fallback_model_id="gpt-5")
        _persist_usage_observations(store, tid, observations)

    if gateway_price is not None:
        store.add_event(tid, event_type="EXECUTOR_FINISHED", title="finished",
                        metadata=dict(agent_session_id="s", request_ids=["r"], role="executor",
                                      execution_id=task.execution_id))
        wire = _wire("r", 1, session="s", model="gpt-5", cost=gateway_price, **{"in": 120, "out": 0})
        assert reconcile_task_usage_from_magpie(store, task, usage_rows=[parse_usage_request(wire)])["requests"] == 1
    for i, (tokens, fee) in enumerate(parts):
        write(tokens, type="step-finish", id=f"p{i}", messageID="m1", cost=fee)
    store._conn.execute("UPDATE task_usage_observations SET window_id=?, claim_epoch=1 WHERE task_id=?", (window.id, tid))
    if epoch is not None:
        store._conn.execute("UPDATE task_usage_observations SET claim_epoch=2 WHERE source_kind='magpie_measured'")
    write(120, role="assistant", id="m1", cost=message_price)
    if epoch:
        store._conn.execute("UPDATE task_usage_observations SET window_id=?, claim_epoch=? "
                            "WHERE source_kind='assistant_message'", (window.id, epoch))
    raw = store.list_usage_observations(tid)
    before = store._conn.total_changes
    usage = RunReadModel(store=store, control_store=control).run_detail(tid)["usage"]
    report = build_report(control, store, window.id)
    delivery, = report["accepted_delivery_costs"]
    assert store.list_usage_observations(tid) == raw and store._conn.total_changes == before
    assert delivery["measured_tokens"] == 120
    if expected == "split":
        assert usage["total_token_units"] is delivery["total_tokens"] is report["window"]["raw_token_units"] is None
        assert delivery["cost_micro_units"] is usage["cost_micro_units"] is None
        assert report["window"]["measured_raw_token_units"] == 120
    else:
        assert usage["total_token_units"] == delivery["total_tokens"] == report["window"]["raw_token_units"] == 120
        assert usage["cost_coverage"] == delivery["cost_coverage"] == expected
        assert delivery["measured_cost_micro_units"] == (None if expected == "unknown" else 7000)
        assert delivery["cost_micro_units"] == (7000 if expected == "observed" else None)
        if expected != "unknown":
            assert usage["cost_micro_units"] == 7000


@pytest.mark.parametrize("status,units", [("PARTIAL", 12), ("OBSERVED", 0)])
def test_unfinished_or_contradictory_message_cannot_complete_a_known_step(tmp_path, status, units):
    from reverse_agent.platform_v1.run_read_model import RunReadModel

    store, control, window, _, tid = _completed_task_window(tmp_path)
    for kind, key, state, amount in [("step_finish", "m:part", "OBSERVED", 12),
                                      ("assistant_message", "m", status, units)]:
        store.append_usage_observation(
            tid, observation_id=key, execution_id="exec", role="executor", model_id="gpt-5", provider_id="openai",
            source_kind=kind, source_id=key, status=state, input_units=amount, output_units=0,
            reasoning_units=0, cache_read_units=0, cache_write_units=0)
    store._conn.execute("UPDATE task_usage_observations SET window_id=? WHERE task_id=?", (window.id, tid))
    usage = RunReadModel(store=store, control_store=control).run_detail(tid)["usage"]
    assert usage["total_token_units"] == 12 and usage["status"] == "USAGE_UNKNOWN"
    assert usage["unknown_observation_count"] == 1
    assert store.usage_summary(tid)["total_token_units"] == 12 + units
    report = build_report(control, store, window.id)
    assert report["window"]["raw_token_units"] is None
    assert report["window"]["measured_raw_token_units"] == 12


def _legacy_delivery(store, task_id, *, label, value, status, detail):
    """Load a pre-intent receipt without using the generic writer."""
    # These positive report fixtures represent full historical receipts.
    import json
    manifest = json.loads(detail)
    manifest.update(repository=store.get_task(task_id).repository, base_sha="b" * 40, branch=label)
    detail = json.dumps(manifest)
    store._conn.execute(
        "INSERT INTO task_evidence (id,task_id,category,label,value,status,detail,raw_json_digest) "
        "VALUES (?,?,'LocalDelivery',?,?,?,?,'')", ("legacy-" + task_id, task_id, label, value, status, detail))
