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


def test_accepted_delivery_costs_aggregate_failures_rework_review_and_unknown_coverage(tmp_path):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = _budget_window(autonomy, policy_id="lifecycle-cost", max_tokens=0, reservation=0)

    store.create_task(title="impl-fail", repository="dddd2024/Nerelan")
    failed = store.create_task(title="impl-fail-1", repository="dddd2024/Nerelan")
    rework = store.create_task(title="impl-rework", repository="dddd2024/Nerelan")
    review = store.create_task(title="review-1", repository="dddd2024/Nerelan")
    store._conn.execute("UPDATE tasks SET status='FAILED', failure_classification='check_failed' WHERE id=?", (failed.id,))
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (rework.id,))
    store._conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id=?", (review.id,))

    g1 = control.create_goal(title="Accepted delivery", objective="Finish", repository="dddd2024/Nerelan", idempotency_key="g1", window_id=window.id)
    store._conn.execute("UPDATE platform_goals SET status='COMPLETED', revision=2 WHERE id=?", (g1.id,))
    # Revision 1 failed attempt + revision 2 rework + review + conflict-repair task.
    links = [
        (g1.id, 1, "implement", failed.id, 1),
        (g1.id, 2, "repair-implement", rework.id, 1),
        (g1.id, 2, "review", review.id, 2),
    ]
    for gid, rev, pid, tid, seq in links:
        store._conn.execute(
            "INSERT INTO platform_goal_task_links (goal_id, goal_revision, plan_task_id, task_id, dependencies_json, seq) "
            "VALUES (?, ?, ?, ?, '[]', ?)",
            (gid, rev, pid, tid, seq),
        )
    store.add_event(review.id, event_type="MODEL_SELECTED", title="sel", description="rev", metadata={"kind": "review", "difficulty": 4})
    store.append_usage_observation(
        failed.id, observation_id="u-fail", execution_id=failed.execution_id, role="executor",
        model_id="m", provider_id="p", source_kind="opencode", source_id="1", status="OBSERVED",
        input_units=500, cache_read_units=100, cache_write_units=0, output_units=80, reasoning_units=20, cost_micro_units=120,
    )
    store.append_usage_observation(
        rework.id, observation_id="u-rework", execution_id=rework.execution_id, role="executor",
        model_id="m", provider_id="p", source_kind="native_summary", source_id="2", status="PARTIAL",
        input_units=300, cache_read_units=200, cache_write_units=None, output_units=50, reasoning_units=10, cost_micro_units=None,
    )
    store.append_usage_observation(
        review.id, observation_id="u-rev", execution_id=review.execution_id, role="reviewer",
        model_id="r", provider_id="p", source_kind="opencode", source_id="3", status="OBSERVED",
        input_units=200, cache_read_units=0, cache_write_units=0, output_units=40, reasoning_units=0, cost_micro_units=60,
    )

    # Goal 2: accepted but zero usage rows -> must stay unknown (None), never coerced to 0.
    unknown_task = store.create_task(title="unk", repository="dddd2024/Nerelan")
    store._conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id=?", (unknown_task.id,))
    g2 = control.create_goal(title="Unknown cost delivery", objective="Done", repository="dddd2024/Nerelan", idempotency_key="g2", window_id=window.id)
    store._conn.execute("UPDATE platform_goals SET status='COMPLETED' WHERE id=?", (g2.id,))
    store._conn.execute(
        "INSERT INTO platform_goal_task_links (goal_id, goal_revision, plan_task_id, task_id, dependencies_json, seq) "
        "VALUES (?, 1, 'implement', ?, '[]', 1)",
        (g2.id, unknown_task.id),
    )
    store._conn.commit()

    report = build_report(control, store, window.id)
    by_id = {row["goal_id"]: row for row in report["accepted_delivery_costs"]}
    d1 = by_id[g1.id]
    assert d1["attempt_count"] == 3
    assert d1["failed_attempts"] == 1
    assert d1["rework_attempts"] == 1
    assert d1["review_attempts"] == 1
    assert d1["total_tokens"] == 700 + 550 + 240  # reasoning=0 for PARTIAL native_summary
    assert d1["cache_read_tokens"] == 300
    assert d1["usage_coverage"] == "observed"
    assert d1["cost_coverage"] == "partial"
    assert d1["cost_micro_units"] == 180

    d2 = by_id[g2.id]
    assert d2["usage_coverage"] == "unknown"
    assert d2["cost_coverage"] == "unknown"
    assert d2["total_tokens"] is None
    assert d2["cost_micro_units"] is None

    summary = report["cost_per_accepted_delivery"]
    assert summary["accepted_goal_count"] == 2
    assert summary["total_attempts"] == 4
    assert summary["total_failed_attempts"] == 1
    assert summary["usage_coverage"] == "partial"
    assert summary["cost_coverage"] == "partial"
    assert summary["avg_tokens_per_delivery"] == 1490.0
    assert summary["avg_cost_micro_units_per_delivery"] == 180.0
    assert "## Accepted delivery unit costs" in render_markdown(report)
