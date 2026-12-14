from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1.autonomy import AutonomyService
from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.goal_service import GoalService
from reverse_agent.platform_v1.publication_controller import PublicationController
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError
from reverse_agent.platform_v1.task_runtime import ExecutorResult, ExecutorRouter
from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator

from test_owner_window import admit, setup  # noqa: F401 - shared fixture (rootdir import mode)


def test_publication_scan_skips_local_delivery_and_continues_to_github(tmp_path, monkeypatch):
    from reverse_agent.platform_v1 import artifact_handoff as artifacts

    repositories = {
        "local": "example/local-repo",
        "directory": "example/plain-directory",
        "github": "example/github-repo",
    }
    registry = tmp_path / "project_workspaces.json"
    registry.write_text(json.dumps({
        repository: {"repo_dir": str(tmp_path / mode), "mode": mode}
        for mode, repository in repositories.items()
    }), encoding="utf-8")
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(registry))
    artifact = {"commit": "a" * 40}
    digest = artifacts._digest(artifact)
    evidence = {"category": artifacts.ACCEPTED_CATEGORY, "label": "execution",
                "status": "BOUND", "value": digest, "raw_json_digest": digest,
                "detail": json.dumps(artifact)}
    tasks = {
        mode: SimpleNamespace(id=mode, repository=repository, status="READY_FOR_REVIEW",
                              execution_id="execution", evidence_refs=[evidence])
        for mode, repository in repositories.items()
    }
    goal_repositories = dict(repositories)
    window = SimpleNamespace(id="window")
    attempted = []

    def publish_and_review(task_id, **kwargs):
        attempted.append(task_id)
        if tasks[task_id].repository != goal_repositories[task_id]:
            raise TaskStoreError("publication_goal_repository_mismatch")
        PublicationController._require_github_project(tasks[task_id].repository)

    coordinator = UnattendedCoordinator(
        store=SimpleNamespace(get_task=tasks.__getitem__),
        control_store=SimpleNamespace(
            ready_window_tasks=lambda _window_id: tuple(tasks),
            goal_id_for_task=lambda task_id: task_id,
            get_goal=lambda goal_id: SimpleNamespace(
                id=goal_id, repository=goal_repositories[goal_id], window_id=window.id, revision=1,
                tasks=[{"id": "review", "kind": "review", "artifact_input": {"plan_task_id": "implement"}}],
            ),
            list_goal_tasks=lambda goal_id: [
                {"goal_revision": 1, "plan_task_id": "implement", "task_id": goal_id},
                {"goal_revision": 1, "plan_task_id": "review", "task_id": f"{goal_id}-review"},
            ],
            landing_progress=lambda _goal_id: None,
        ),
        autonomy=None, router=ExecutorRouter(), workspace_root=tmp_path,
        landing_loop=SimpleNamespace(publish_and_review=publish_and_review),
        publication=object(), goals=object(),
    )
    assert coordinator._publish_ready(window) is True
    assert attempted == ["github"]
    assert coordinator._last_error == ""

    del tasks["github"]
    assert coordinator._publish_ready(window) is False
    assert attempted == ["github"]
    for task in tasks.values():
        assert task.status == "READY_FOR_REVIEW"
        assert task.evidence_refs == [evidence]

    goal_repositories["local"] = repositories["github"]
    assert coordinator._publish_ready(window) is False
    assert attempted == ["github", "local"]
    assert coordinator._last_error == "publication_goal_repository_mismatch"
    goal_repositories["local"] = repositories["local"]

    registry.write_text("{invalid", encoding="utf-8")
    assert coordinator._publish_ready(window) is False
    assert attempted == ["github", "local"]
    assert coordinator._last_error == "publication_project_registry_invalid"


def test_publication_scan_holds_bound_tasks_without_one_linked_planned_review(tmp_path, monkeypatch):
    from reverse_agent.platform_v1 import artifact_handoff as artifacts
    from reverse_agent.platform_v1.landing_loop import LandingLoopController

    monkeypatch.delenv("REVERSE_AGENT_PROJECT_REGISTRY", raising=False)
    repository = "example/github-repo"
    window = SimpleNamespace(id="window")
    artifact = {"commit": "a" * 40}
    digest = artifacts._digest(artifact)
    evidence = {"category": artifacts.ACCEPTED_CATEGORY, "label": "execution",
                "status": "BOUND", "value": digest, "raw_json_digest": digest,
                "detail": json.dumps(artifact)}
    tasks = {
        task_id: SimpleNamespace(id=task_id, repository=repository, status="READY_FOR_REVIEW",
                                 execution_id="execution", evidence_refs=[evidence])
        for task_id in ("missing", "duplicate", "unlinked", "historical", "valid")
    }

    def reviewer(slot):
        return {"id": slot, "kind": "review", "artifact_input": {"plan_task_id": "source"}}

    planned = {
        "missing": [{"id": "consumer", "kind": "analysis", "artifact_input": {"plan_task_id": "source"}}],
        "duplicate": [reviewer("one"), reviewer("two")],
        "unlinked": [reviewer("review")],
        "historical": [],
        "valid": [reviewer("review")],
    }
    links = {
        task_id: [{"goal_revision": 1, "plan_task_id": "source", "task_id": task_id}]
        for task_id in tasks
    }
    links["valid"].append({"goal_revision": 1, "plan_task_id": "review", "task_id": "valid-review"})
    store = SimpleNamespace(get_task=tasks.__getitem__)
    control = SimpleNamespace(
        task_store=store,
        ready_window_tasks=lambda _window_id: tuple(tasks),
        goal_id_for_task=lambda task_id: task_id,
        get_goal=lambda goal_id: SimpleNamespace(id=goal_id, repository=repository, window_id=window.id,
                                                  revision=1, tasks=planned[goal_id]),
        list_goal_tasks=links.__getitem__,
        require_github_goal=lambda _goal_id: None,
        landing_progress=lambda goal_id: (
            {"head_sha": artifact["commit"], "phase": "BLOCKED", "parking_reason": "historical"}
            if goal_id == "historical" else None
        ),
    )
    landing = LandingLoopController(control_store=control, autonomy=None, github=None)
    real_publish = landing.publish_and_review
    attempted = []

    def publish(task_id, **kwargs):
        attempted.append(task_id)
        if task_id in {"missing", "duplicate"} or (task_id == "unlinked" and len(links[task_id]) == 1):
            return real_publish(task_id, **kwargs)

    monkeypatch.setattr(landing, "publish_and_review", publish)
    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=None, router=ExecutorRouter(),
        workspace_root=tmp_path, landing_loop=landing, publication=object(), goals=object(),
    )
    assert coordinator._publish_ready(window) is True
    assert coordinator._publish_ready(window) is True
    assert attempted == ["valid", "valid"]
    assert {entry["task_id"]: entry["reason"] for entry in coordinator._held_view()} == {
        "missing": "landing_requires_one_planned_review",
        "duplicate": "landing_requires_one_planned_review",
        "unlinked": "landing_review_task_unlinked",
    }
    assert coordinator._last_error == ""
    links["unlinked"].append({"goal_revision": 1, "plan_task_id": "review", "task_id": "new-review"})
    assert coordinator._publish_ready(window) is True
    assert attempted[-1] == "unlinked"
    assert "unlinked" not in {row["task_id"] for row in coordinator._held_view()}
    assert all(task.status == "READY_FOR_REVIEW" and task.evidence_refs == [evidence] for task in tasks.values())


@pytest.mark.parametrize("change", ["repair", "replan", "revision_race", "unlink_race", "unexpected"])
def test_publication_holds_follow_current_review_scope(tmp_path, monkeypatch, request, change):
    from reverse_agent.platform_v1.artifact_handoff import ACCEPTED_CATEGORY
    from reverse_agent.platform_v1.landing_loop import LandingLoopController, planned_review_binding

    monkeypatch.delenv("REVERSE_AGENT_PROJECT_REGISTRY", raising=False)
    store = TaskStore(str(tmp_path / "tasks.sqlite3"))
    request.addfinalizer(store._conn.close)
    control = PlatformControlStore(store)
    authority = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    now = datetime.now(timezone.utc)
    repository = "example/github-repo"
    window = authority.activate({
        "policy_id": "test-publication-hold", "policy_revision": 1, "owner_identity": "test",
        "starts_at": (now - timedelta(seconds=1)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": [repository], "capabilities": ["execute_task"],
        "max_concurrent_tasks": 1, "max_tasks": 1, "max_retries": 0, "confirmation": "ACTIVATE",
    })
    goal = control.create_goal(
        title="Review fixture", objective="Check saved evidence", repository=repository,
        idempotency_key="test-publication-hold", executor_kind="codex", binding_ref="fixture",
        orchestration_mode="agent_team",
    )

    def save_plan(revision, version):
        return control.save_goal_plan(
            goal.id, expected_revision=revision, spec_markdown="Review spec",
            plan_markdown=f"Plan {version}", acceptance_criteria=["Check evidence"],
            tasks=[{"id": "source", "kind": "code"},
                   {"id": "review", "kind": "review", "artifact_input": {"plan_task_id": "source"}}],
        )

    def link(task_id, revision, slot):
        control.link_goal_task(goal.id, goal_revision=revision, plan_task_id=slot, task_id=task_id,
                               dependencies=("source",) if slot == "review" else (), seq=0 if slot == "source" else 1)

    save_plan(1, 1)
    old_review = store.create_task(title="Old reviewer", repository=repository)
    link(old_review.id, 1, "review")
    revision = save_plan(1, 2).revision
    store._conn.execute("UPDATE platform_goals SET window_id = ? WHERE id = ?", (window.id, goal.id))
    source = store.create_task(title="Source", repository=repository, executor_kind="codex", binding_ref="fixture")
    for status in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
        store.transition_to(source.id, status)
    link(source.id, revision, "source")
    store._bind_artifact_evidence(source.id, category=ACCEPTED_CATEGORY, label=source.execution_id,
                                  document={"commit": "a" * 40})

    def must_not_publish(*args, **kwargs):
        pytest.fail("a blocked publication candidate reached the publisher")

    landing = LandingLoopController(control_store=control, autonomy=authority, github=None)
    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=authority, router=ExecutorRouter(),
        workspace_root=tmp_path, landing_loop=landing, goals=object(),
        publication=SimpleNamespace(publish_artifact=must_not_publish),
    )

    def holds():
        return {row["task_id"]: row["reason"] for row in coordinator.status()["held"]}

    assert coordinator._publish_ready(window) is False
    assert holds() == {source.id: "landing_review_task_unlinked"}
    if change == "replan":
        save_plan(revision, 3)
    else:
        current_review = store.create_task(title="Current reviewer", repository=repository)
        link(current_review.id, revision, "review")
        assert planned_review_binding(control, control.get_goal(goal.id), source.id) == ("source", current_review.id)
        if change == "repair":
            control.ensure_landing(repository=repository, goal_id=goal.id, pr_number=1, head_sha="a" * 40,
                                   review_round=1)
        else:
            real_publish = landing.publish_and_review

            def changed_before_publish(task_id, **kwargs):
                if change == "revision_race":
                    save_plan(revision, 3)
                if change == "unlink_race":
                    store._conn.execute("DELETE FROM platform_goal_task_links WHERE task_id = ?", (current_review.id,))
                if change == "unexpected":
                    raise TaskStoreError("unexpected_publication_error")
                return real_publish(task_id, **kwargs)

            monkeypatch.setattr(landing, "publish_and_review", changed_before_publish)

    if change in {"repair", "replan"}:
        assert holds() == {}
    assert coordinator._publish_ready(window) is False
    assert holds() == ({source.id: "landing_review_task_unlinked"} if change == "unlink_race" else {})
    assert coordinator.status()["last_error"] == ("unexpected_publication_error" if change == "unexpected" else "")
    assert store.get_task(source.id).status == "READY_FOR_REVIEW"


def _ready_fixture(store: TaskStore, task_id: str):
    store.transition_to(task_id, "PREPARING_WORKSPACE")
    store.transition_to(task_id, "RUNNING_FIXTURE")
    store.transition_to(task_id, "VALIDATING")
    store.transition_to(task_id, "READY_FOR_REVIEW_FIXTURE")
    return SimpleNamespace(success=True)


def test_coordinator_respects_dependencies_and_restart_does_not_duplicate(tmp_path):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "unattended-1", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"], "capabilities": ["execute_task"],
        "max_concurrent_tasks": 2, "max_tasks": 10, "max_retries": 1,
        "confirmation": "ACTIVATE",
    })
    goal = goals.create({
        "objective": "Run two dependent tasks", "idempotency_key": "coord-goal-1",
        "executor_kind": "deterministic_fixture", "orchestration_mode": "single",
    })
    goals.plan(goal.id, expected_revision=1, tasks=[
        {"id": "T001", "title": "first", "instruction": "do first"},
        {"id": "T002", "title": "second", "instruction": "do second", "dependencies": ["T001"]},
    ])
    goals.approve(goal.id, expected_revision=1)
    goals.launch(goal.id, expected_revision=1, window_id=window.id)
    calls = []

    def execute(task_id):
        calls.append(task_id)
        return _ready_fixture(store, task_id)

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
        workspace_root=tmp_path, task_executor=execute,
    )
    assert coordinator.tick() == 1
    assert len(calls) == 1
    assert coordinator.tick() == 1
    assert len(calls) == 2
    assert control.get_goal(goal.id).status == "COMPLETED"

    restarted = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
        workspace_root=tmp_path, task_executor=execute,
    )
    assert restarted.tick() == 0
    assert len(calls) == 2
    summary = autonomy.summary(window.id)
    assert summary["window"]["tasks_started"] == 2
    assert summary["window"]["tasks_completed"] == 2


def _parallel_goal(goals, window_id, *, key, count=2):
    goal = goals.create({
        "objective": f"Run {count} independent tasks concurrently",
        "idempotency_key": key,
        "executor_kind": "deterministic_fixture",
        "orchestration_mode": "single",
    })
    goals.plan(goal.id, expected_revision=1, tasks=[
        {
            "id": f"T{index:03d}",
            "title": f"worker {index}",
            "instruction": f"run worker {index}",
        }
        for index in range(1, count + 1)
    ])
    goals.approve(goal.id, expected_revision=1)
    goals.launch(goal.id, expected_revision=1, window_id=window_id)
    return goal


@pytest.mark.parametrize("wip", [1, 2])
def test_coordinator_executes_reversed_dependency_chain_and_restart_once(tmp_path, wip):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "reversed-dag", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"], "capabilities": ["execute_task"],
        "max_concurrent_tasks": wip, "max_tasks": 10, "max_retries": 1,
        "confirmation": "ACTIVATE",
    })
    goal = goals.create({
        "objective": "Execute a reversed dependency chain", "idempotency_key": "reversed-dag",
        "executor_kind": "deterministic_fixture", "orchestration_mode": "single",
    })
    goals.plan(goal.id, expected_revision=1, tasks=[
        {"id": "C", "title": "third", "instruction": "third", "dependencies": ["B"]},
        {"id": "B", "title": "second", "instruction": "second", "dependencies": ["A"]},
        {"id": "A", "title": "first", "instruction": "first"},
    ])
    goals.approve(goal.id, expected_revision=1)
    goals.launch(goal.id, expected_revision=1, window_id=window.id)
    tasks = {link["plan_task_id"]: link["task_id"] for link in control.list_goal_tasks(goal.id)}
    calls = []

    def execute(task_id):
        calls.append(task_id)
        return _ready_fixture(store, task_id)

    def coordinator():
        return UnattendedCoordinator(
            store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
            workspace_root=tmp_path, task_executor=execute,
        )

    assert coordinator().tick() == 1
    restarted = coordinator()
    assert restarted.tick() == 1
    assert restarted.tick() == 1
    assert restarted.tick() == 0
    assert calls == [tasks["A"], tasks["B"], tasks["C"]]
    assert control.get_goal(goal.id).status == "COMPLETED"
    budget = control.get_window(window.id)
    assert (budget.tasks_started, budget.tasks_completed) == (3, 3)


def test_runnable_limit_does_not_hide_later_goal_behind_waiting_rows(tmp_path):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "later-goal", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"], "capabilities": ["execute_task"],
        "max_concurrent_tasks": 2, "max_tasks": 10, "max_retries": 1,
        "confirmation": "ACTIVATE",
    })
    older = goals.create({
        "objective": "Older blocked goal", "idempotency_key": "older-blocked",
        "executor_kind": "deterministic_fixture", "orchestration_mode": "single",
    })
    goals.plan(older.id, expected_revision=1, tasks=[
        {"id": "A", "title": "first", "instruction": "first"},
        *[{"id": f"B{i}", "title": "waiting", "instruction": "wait", "dependencies": ["A"]}
          for i in range(5)],
    ])
    goals.approve(older.id, expected_revision=1)
    goals.launch(older.id, expected_revision=1, window_id=window.id)
    store.set_state(control.list_goal_tasks(older.id)[0]["task_id"], "RUNNING")
    later = _parallel_goal(goals, window.id, key="later-ready", count=3)
    control._conn.execute(
        "UPDATE platform_goals SET created_at = ? WHERE id = ?", ("2000-01-01T00:00:00Z", older.id)
    )
    later_tasks = [link["task_id"] for link in control.list_goal_tasks(later.id)]
    assert control.runnable_tasks(window.id, limit=2) == tuple(later_tasks[:2])
    calls = []

    def execute(task_id):
        calls.append(task_id)
        return _ready_fixture(store, task_id)

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
        workspace_root=tmp_path, task_executor=execute,
    )
    assert coordinator.tick() == 2
    assert set(calls) == set(later_tasks[:2])
    assert coordinator.tick() == 1
    assert set(calls) == set(later_tasks)


def test_coordinator_uses_langgraph_send_for_real_parallel_batch(tmp_path):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "parallel-batch", "policy_revision": 1,
        "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"],
        "capabilities": ["execute_task"],
        "max_concurrent_tasks": 2, "max_tasks": 10, "max_retries": 1,
        "confirmation": "ACTIVATE",
    })
    goal = _parallel_goal(goals, window.id, key="parallel-goal")
    barrier = threading.Barrier(2)
    worker_threads: set[int] = set()
    worker_lock = threading.Lock()

    def execute(task_id):
        with worker_lock:
            worker_threads.add(threading.get_ident())
        barrier.wait(timeout=5)
        return _ready_fixture(store, task_id)

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy,
        router=ExecutorRouter(), workspace_root=tmp_path, task_executor=execute,
    )
    assert coordinator.tick() == 2
    assert len(worker_threads) == 2
    assert control.get_goal(goal.id).status == "COMPLETED"
    status = coordinator.status()
    assert status["last_batch"]["accepted"] is True
    assert status["last_batch"]["size"] == 2
    assert status["last_batch"]["task_ids"] == sorted(
        link["task_id"] for link in control.list_goal_tasks(goal.id)
    )


def test_parallel_batch_admission_shrinks_before_dispatch_on_budget_limit(tmp_path):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = _budget_window(
        autonomy, policy_id="parallel-admission-budget",
        max_tokens=100, reservation=60,
    )
    goals = GoalService(store=store, control_store=control)
    _parallel_goal(goals, window.id, key="parallel-budget-goal")
    calls: list[str] = []

    def execute(task_id):
        calls.append(task_id)
        return _ready_fixture(store, task_id)

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy,
        router=ExecutorRouter(), workspace_root=tmp_path, task_executor=execute,
    )
    assert coordinator.tick() == 1
    assert len(calls) == 1
    assert coordinator.status()["last_batch"]["size"] == 1
    assert control.window_budget_summary(window.id)["active_reservation_count"] == 0
    assert coordinator.tick() == 1
    assert len(calls) == 2


def test_parallel_batch_never_exceeds_window_wip_one(tmp_path):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "parallel-wip-one", "policy_revision": 1,
        "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"],
        "capabilities": ["execute_task"],
        "max_concurrent_tasks": 1, "max_tasks": 2, "max_retries": 0,
        "confirmation": "ACTIVATE",
    })
    _parallel_goal(goals, window.id, key="parallel-wip-one-goal")
    calls: list[str] = []

    def execute(task_id):
        calls.append(task_id)
        return _ready_fixture(store, task_id)

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy,
        router=ExecutorRouter(), workspace_root=tmp_path, task_executor=execute,
    )
    assert coordinator.tick() == 1
    assert coordinator.status()["last_batch"]["size"] == 1
    assert len(calls) == 1
    assert coordinator.tick() == 1
    assert len(calls) == 2


def test_parallel_batch_isolates_worker_exception_and_claim_finalization(tmp_path):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "parallel-mixed", "policy_revision": 1,
        "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"],
        "capabilities": ["execute_task"],
        "max_concurrent_tasks": 2, "max_tasks": 10, "max_retries": 1,
        "confirmation": "ACTIVATE",
    })
    goal = _parallel_goal(goals, window.id, key="parallel-mixed-goal")
    good_id, bad_id = [
        link["task_id"] for link in control.list_goal_tasks(goal.id)
    ]
    barrier = threading.Barrier(2)

    def execute(task_id):
        barrier.wait(timeout=5)
        if task_id == bad_id:
            raise RuntimeError("bounded-worker-failure")
        return _ready_fixture(store, task_id)

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy,
        router=ExecutorRouter(), workspace_root=tmp_path, task_executor=execute,
    )
    assert coordinator.tick() == 1
    assert store.get_task(good_id).status == "READY_FOR_REVIEW_FIXTURE"
    assert store.get_task(bad_id).status == "QUEUED"
    claims = {
        row["task_id"]: row["status"]
        for row in control._conn.execute(
            "SELECT task_id, status FROM platform_coordinator_claims"
        ).fetchall()
    }
    assert claims == {good_id: "COMPLETE", bad_id: "FAILED"}
    assert control.window_budget_summary(window.id)["active_reservation_count"] == 0
    assert coordinator.status()["last_batch"]["accepted"] is False


def test_parallel_restart_reclaims_interrupted_task_once_with_retained_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED", "1")
    monkeypatch.setenv("REVERSE_AGENT_MULTI_ACCOUNT_STORE", str(tmp_path / "multi_account_break_even.json"))
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "parallel-restart", "policy_revision": 1,
        "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"],
        "capabilities": ["execute_task", "resume_task"],
        "max_concurrent_tasks": 2, "max_tasks": 1, "max_retries": 1,
        "max_token_units": 100, "per_task_token_reservation": 60,
        "provider_quota_state": "OBSERVED", "confirmation": "ACTIVATE",
    })
    goals = GoalService(store=store, control_store=control)
    goal = _parallel_goal(goals, window.id, key="parallel-restart-goal", count=1)
    task_id = control.list_goal_tasks(goal.id)[0]["task_id"]
    epoch_one, _ = control.claim_task(
        window_id=window.id, task_id=task_id, owner="old-owner", lease_ms=60_000
    )
    control._conn.execute(
        "UPDATE platform_coordinator_claims SET expires_at_ms = 0 WHERE task_id = ?",
        (task_id,),
    )
    store.set_state(task_id, "INTERRUPTED")
    assert control.reconcile_expired_budget_reservations() == (
        f"budget_reservation_retained:{task_id}",
    )
    calls: list[str] = []

    def resume(task_id):
        calls.append(task_id)
        assert store.get_task(task_id).status == "INTERRUPTED"
        store.transition_to(task_id, "RUNNING_FIXTURE")
        store.transition_to(task_id, "VALIDATING")
        store.transition_to(task_id, "READY_FOR_REVIEW_FIXTURE")
        return SimpleNamespace(success=True)

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy,
        router=ExecutorRouter(), workspace_root=tmp_path,
        task_executor=resume, owner="new-owner",
    )
    coordinator._attempt_clock = lambda: pytest.fail("resume sampled fresh-attempt timing")
    assert coordinator.tick() == 1
    assert calls == [task_id]
    claim = control._conn.execute(
        "SELECT owner, epoch, status FROM platform_coordinator_claims WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    assert dict(claim) == {
        "owner": "new-owner", "epoch": epoch_one + 1, "status": "COMPLETE"
    }
    summary = control.get_window(window.id)
    assert summary.tasks_started == 1
    assert summary.retries_used == 1
    assert summary.tasks_completed == 1
    assert control.window_budget_summary(window.id)["active_reservation_count"] == 0


def test_parallel_batch_reuses_shared_connection_durable_fixture_runs_repeatedly(tmp_path):
    store = TaskStore(str(tmp_path / "parallel-durable.sqlite3"))
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "parallel-durable", "policy_revision": 1,
        "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"],
        "capabilities": ["execute_task"],
        "max_concurrent_tasks": 2, "max_tasks": 20, "max_retries": 1,
        "confirmation": "ACTIVATE",
    })
    executor_barrier = threading.Barrier(2, timeout=5)

    class BarrierFixtureExecutor:
        def execute(
            self, task_id, task_store, *, workspace_root="", event_callback=None
        ):
            executor_barrier.wait()
            return ExecutorResult(
                success=True,
                validation_exit_code=0,
                validation_command_id="git_diff_check",
                validation_output_digest="barrier-fixture",
                validation_output_summary="provider-free barrier completed",
                changed_files=[],
                execution_id=f"exec-{task_id}",
            )

    router = ExecutorRouter()
    router.replace("deterministic_fixture", lambda **_: BarrierFixtureExecutor())
    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy,
        router=router, workspace_root=tmp_path / "workspaces",
        execution_authority_sha="a" * 64, planning_sha="b" * 64,
    )
    all_task_ids: list[str] = []
    for iteration in range(10):
        goal = _parallel_goal(
            goals, window.id, key=f"parallel-durable-goal-{iteration}"
        )
        all_task_ids.extend(
            link["task_id"] for link in control.list_goal_tasks(goal.id)
        )
        assert coordinator.tick() == 2
        assert control.get_goal(goal.id).status == "COMPLETED"
    runs = store._conn.execute(
        "SELECT task_id, accepted_checkpoint FROM durable_runs ORDER BY task_id"
    ).fetchall()
    assert len(runs) == 20
    assert {row["task_id"] for row in runs} == set(all_task_ids)
    assert {row["accepted_checkpoint"] for row in runs} == {"POST_VALIDATION"}
    assert store._conn.execute(
        "SELECT COUNT(*) AS c FROM durable_checkpoint_history"
    ).fetchone()["c"] == 100


def test_coordinator_is_inert_without_active_window(tmp_path):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
        workspace_root=tmp_path, task_executor=lambda task_id: None,
    )
    assert coordinator.tick() == 0
    assert coordinator.status()["active_window_id"] == ""


def _budget_window(
    service: AutonomyService,
    *,
    policy_id: str,
    max_tokens: int,
    reservation: int,
    max_tasks: int = 10,
    max_retries: int = 2,
):
    now = datetime.now(timezone.utc)
    return service.activate({
        "policy_id": policy_id, "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"], "capabilities": ["execute_task"],
        "max_concurrent_tasks": 2,
        "max_tasks": max_tasks,
        "max_retries": max_retries,
        "max_token_units": max_tokens,
        "per_task_token_reservation": reservation,
        "provider_quota_state": "OBSERVED",
        "confirmation": "ACTIVATE",
    })


@pytest.mark.parametrize("exhausted", ["retries", "fresh_tasks"])
def test_exhausted_attempt_budget_does_not_starve_other_work(tmp_path, exhausted):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "mixed-attempt-budgets", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"], "capabilities": ["execute_task", "resume_task"],
        "max_concurrent_tasks": 1, "max_tasks": 2 if exhausted == "retries" else 1,
        "max_retries": 0 if exhausted == "retries" else 1, "confirmation": "ACTIVATE",
    })
    goal = _parallel_goal(goals, window.id, key="mixed-attempt-budgets")
    held_id, eligible_id = (link["task_id"] for link in control.list_goal_tasks(goal.id))
    interrupted_id = held_id if exhausted == "retries" else eligible_id
    control.claim_task(window_id=window.id, task_id=interrupted_id, owner="old", lease_ms=60000)
    store._conn.execute("UPDATE platform_coordinator_claims SET expires_at_ms=0 WHERE task_id=?",
                        (interrupted_id,))
    store.set_state(interrupted_id, "INTERRUPTED")
    assert control.reconcile_expired_budget_reservations() == (
        f"budget_reservation_retained:{interrupted_id}",
    )
    dispatched = []

    def execute(task_id):
        dispatched.append(task_id)
        if store.get_task(task_id).status == "INTERRUPTED":
            store.transition_to(task_id, "RUNNING_FIXTURE")
            store.transition_to(task_id, "VALIDATING")
            store.transition_to(task_id, "READY_FOR_REVIEW_FIXTURE")
            return SimpleNamespace(success=True)
        return _ready_fixture(store, task_id)

    coordinator = UnattendedCoordinator(store=store, control_store=control, autonomy=autonomy,
        router=ExecutorRouter(), workspace_root=tmp_path, task_executor=execute)
    before = store.get_task(held_id).status
    assert control.runnable_tasks(window.id, limit=1) == (held_id,)
    assert control.runnable_tasks(window.id, limit=1, respect_attempt_limits=True) == (eligible_id,)
    assert coordinator.tick() == 1
    assert dispatched == [eligible_id]
    assert store.get_task(held_id).status == before
    assert control.get_window(window.id).retries_used == (1 if exhausted == "fresh_tasks" else 0)
    assert coordinator.tick() == 0


@pytest.mark.parametrize("budget_field,reservation_field", [
    ("max_token_units", "per_task_token_reservation"),
    ("max_cost_micro_units", "per_task_cost_reservation"),
])
@pytest.mark.parametrize("capacity,read_fails", [(100, False), (120, False), (120, True)])
def test_budget_pressure_does_not_starve_retained_reservation(
    tmp_path, monkeypatch, budget_field, reservation_field, capacity, read_fails,
):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "retained-capacity", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"], "capabilities": ["execute_task", "resume_task"],
        "max_concurrent_tasks": 2, "max_tasks": 4, "max_retries": 1,
        budget_field: capacity, reservation_field: 60,
        "provider_quota_state": "OBSERVED", "confirmation": "ACTIVATE",
    })
    goal = _parallel_goal(goals, window.id, key="retained-capacity", count=4)
    first, second, third, resumed = (link["task_id"] for link in control.list_goal_tasks(goal.id))
    original_epoch, _ = control.claim_task(
        window_id=window.id, task_id=resumed, owner="old", lease_ms=60_000,
    )
    store._conn.execute("UPDATE platform_coordinator_claims SET expires_at_ms=0 WHERE task_id=?",
                        (resumed,))
    store.set_state(resumed, "INTERRUPTED")
    assert control.reconcile_expired_budget_reservations() == (f"budget_reservation_retained:{resumed}",)
    dispatched = []
    prepared = []

    def execute(task_id):
        dispatched.append(task_id)
        if task_id == resumed:
            store.transition_to(task_id, "RUNNING_FIXTURE")
            store.transition_to(task_id, "VALIDATING")
            store.transition_to(task_id, "READY_FOR_REVIEW_FIXTURE")
            return SimpleNamespace(success=True)
        return _ready_fixture(store, task_id)

    coordinator = UnattendedCoordinator(store=store, control_store=control, autonomy=autonomy,
        router=ExecutorRouter(), workspace_root=tmp_path, task_executor=execute,
        quota_preparer=lambda task: prepared.append(task.id))
    assert control.runnable_tasks(window.id, limit=1) == (first,)
    assert control.runnable_tasks(window.id, limit=1, respect_reservation_limits=True) == (
        (resumed,) if capacity == 100 else (first,)
    )
    expected = {resumed} if capacity == 100 else {first, resumed}
    with monkeypatch.context() as faults:
        if read_fails:
            import sqlite3

            def fail_read(window_id):
                raise sqlite3.OperationalError("fixture reservation lookup failure")

            faults.setattr(control, "active_reservation_task_ids", fail_read)
            expected = {first}
        assert coordinator.tick() == len(expected)
    assert set(dispatched) == expected
    assert prepared == ([resumed] if capacity == 100 else
                        [first, second] if read_fails else [first, second, resumed])
    assert store.get_task(second).status == "QUEUED"
    if read_fails:
        assert coordinator.status()["last_error"] == "reservation_candidates_unavailable"
        assert control.get_window(window.id).tasks_completed == 1
        assert store.get_task(resumed).status == "INTERRUPTED"
    for _ in range(3):
        coordinator.tick()
    rows = store._conn.execute(
        "SELECT claim_epoch,state FROM platform_budget_reservations WHERE task_id=?", (resumed,),
    ).fetchall()
    assert [tuple(row) for row in rows] == [(original_epoch + 1, "RECONCILED")]
    assert control.get_window(window.id).retries_used == 1
    assert sorted(dispatched) == sorted([first, second, third, resumed])
    assert control.get_window(window.id).tasks_completed == 4
    assert coordinator.tick() == 0


def test_concurrent_claims_cannot_reserve_past_token_budget(tmp_path):
    db_path = str(tmp_path / "concurrent-budget.sqlite3")
    store_a = TaskStore(db_path)
    control_a = PlatformControlStore(store_a)
    service = AutonomyService(control_store=control_a, capabilities=CapabilityRegistry())
    window = _budget_window(service, policy_id="concurrent-budget", max_tokens=100, reservation=60)
    first = store_a.create_task(title="first", executor_kind="opencode")
    second = store_a.create_task(title="second", executor_kind="opencode")
    store_b = TaskStore(db_path)
    control_b = PlatformControlStore(store_b)
    barrier = threading.Barrier(2)

    def claim(control, task_id, owner):
        barrier.wait(timeout=5)
        try:
            return control.claim_task(
                window_id=window.id, task_id=task_id, owner=owner, lease_ms=60_000
            )[0]
        except TaskStoreError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(
            lambda args: claim(*args),
            ((control_a, first.id, "owner-a"), (control_b, second.id, "owner-b")),
        ))
    assert sum(isinstance(value, int) for value in outcomes) == 1
    assert outcomes.count("window_token_budget_exhausted") == 1
    budget = control_a.window_budget_summary(window.id)
    assert budget["reserved_token_units"] == 60
    assert budget["remaining_token_units"] == 40
    assert budget["active_reservation_count"] == 1


def test_crash_reuses_reservation_and_completion_is_exactly_once():
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    service = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = _budget_window(
        service,
        policy_id="crash-budget",
        max_tokens=100,
        reservation=60,
        max_tasks=1,
        max_retries=1,
    )
    task = store.create_task(title="crash", executor_kind="opencode")
    epoch_one, _ = control.claim_task(
        window_id=window.id, task_id=task.id, owner="owner-one", lease_ms=60_000
    )
    first_claim_window = control.get_window(window.id)
    assert first_claim_window.tasks_started == 1
    assert first_claim_window.retries_used == 0
    control._conn.execute(
        "UPDATE platform_coordinator_claims SET expires_at_ms = 0 WHERE task_id = ?",
        (task.id,),
    )
    store.set_state(task.id, "INTERRUPTED")
    assert control.reconcile_expired_budget_reservations() == (
        f"budget_reservation_retained:{task.id}",
    )
    epoch_two, _ = control.claim_task(
        window_id=window.id, task_id=task.id, owner="owner-two", lease_ms=60_000
    )
    assert epoch_two == epoch_one + 1
    retry_window = control.get_window(window.id)
    assert retry_window.tasks_started == 1
    assert retry_window.retries_used == 1
    budget = control.window_budget_summary(window.id)
    assert budget["reserved_token_units"] == 60
    assert budget["active_reservation_count"] == 1
    store.append_usage_observation(
        task.id,
        observation_id="usage-crash-exact-once",
        execution_id="exec-crash",
        role="coder",
        model_id="provider/model",
        provider_id="provider",
        source_kind="step_finish",
        source_id="msg-crash:part-crash",
        status="OBSERVED",
        input_units=30,
        output_units=10,
        reasoning_units=5,
        cache_read_units=5,
        cache_write_units=0,
        cost_micro_units=1000,
    )
    control.complete_task_claim(
        window_id=window.id, task_id=task.id, owner="owner-two",
        epoch=epoch_two, result="success",
    )
    with pytest.raises(TaskStoreError, match="coordinator_claim_fenced"):
        control.complete_task_claim(
            window_id=window.id, task_id=task.id, owner="owner-two",
            epoch=epoch_two, result="replay",
        )
    budget = control.window_budget_summary(window.id)
    # #1504 cost-equivalent units: 30 + 10 + 5 + 5 * 0.1 = 45.5, rounded to 46.
    assert budget["observed_token_units"] == 46
    assert budget["observed_cost_micro_units"] == 1000
    assert budget["reserved_token_units"] == 0
    assert budget["remaining_token_units"] == 54
    assert control._conn.execute(
        "SELECT COUNT(*) AS c FROM platform_usage_charges"
    ).fetchone()["c"] == 1
    with pytest.raises(TaskStoreError, match="window_retry_budget_exhausted"):
        control.claim_task(
            window_id=window.id,
            task_id=task.id,
            owner="owner-three",
            lease_ms=60_000,
        )
    fresh_task = store.create_task(title="fresh after retry", executor_kind="opencode")
    with pytest.raises(TaskStoreError, match="window_task_budget_exhausted"):
        control.claim_task(
            window_id=window.id,
            task_id=fresh_task.id,
            owner="owner-three",
            lease_ms=60_000,
        )


def test_admission_denial_performs_zero_executor_dispatches(tmp_path):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = _budget_window(
        autonomy, policy_id="deny-before-dispatch", max_tokens=60, reservation=60
    )
    blocker = store.create_task(title="budget holder", executor_kind="opencode")
    control.claim_task(
        window_id=window.id, task_id=blocker.id, owner="budget-holder", lease_ms=60_000
    )
    goals = GoalService(store=store, control_store=control)
    goal = goals.create({
        "objective": "must not dispatch", "idempotency_key": "no-dispatch-goal",
        "executor_kind": "deterministic_fixture", "orchestration_mode": "single",
    })
    goals.plan(goal.id, expected_revision=1, tasks=[
        {"id": "T001", "title": "denied", "instruction": "never called"},
    ])
    goals.approve(goal.id, expected_revision=1)
    goals.launch(goal.id, expected_revision=1, window_id=window.id)
    calls: list[str] = []
    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
        workspace_root=tmp_path, task_executor=lambda task_id: calls.append(task_id),
    )
    assert coordinator.tick() == 0
    assert calls == []
    assert control.window_budget_summary(window.id)["reserved_token_units"] == 60


@pytest.mark.parametrize("unknown,observed_tokens,stop_reason", [
    (True, 0, "usage_unknown"),
    (False, 61, "usage_reservation_overrun"),
])
def test_unknown_or_overrun_usage_blocks_future_dispatch(
    unknown, observed_tokens, stop_reason
):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = _budget_window(
        autonomy,
        policy_id=f"stop-{stop_reason}",
        max_tokens=100,
        reservation=60,
    )
    task = store.create_task(title="usage stop", executor_kind="opencode")
    epoch, _ = control.claim_task(
        window_id=window.id, task_id=task.id, owner="owner", lease_ms=60_000
    )
    kwargs = dict(
        observation_id=f"usage-{stop_reason}",
        execution_id="exec-stop",
        role="executor",
        model_id="provider/model",
        provider_id="provider",
        source_kind="step_finish",
        source_id=f"msg-stop:part-{stop_reason}",
        status="UNKNOWN" if unknown else "OBSERVED",
    )
    if not unknown:
        kwargs.update(
            input_units=observed_tokens,
            output_units=0,
            reasoning_units=0,
            cache_read_units=0,
            cache_write_units=0,
            cost_micro_units=0,
        )
    store.append_usage_observation(task.id, **kwargs)
    control.complete_task_claim(
        window_id=window.id, task_id=task.id, owner="owner",
        epoch=epoch, result="terminal",
    )
    stopped = control.get_window(window.id)
    assert stopped.status == "BLOCKED"
    assert stopped.stop_reason == stop_reason
    if unknown:
        assert stopped.enforcement_class == "USAGE_UNKNOWN"
        assert stopped.unknown_observation_count == 1
    assert control.active_window() is None


def test_unknown_usage_in_an_unbudgeted_window_is_counted_but_does_not_stop_it():
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "post-run-observed", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(), "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"], "capabilities": ["execute_task"],
        "max_concurrent_tasks": 1, "max_tasks": 3, "max_retries": 0, "confirmation": "ACTIVATE",
    })
    assert window.enforcement_class == "POST_RUN_OBSERVED"
    first, second = (store.create_task(title=f"native {i}", executor_kind="codex", binding_ref="chatgpt-gpt")
                     for i in range(2))
    epoch, _ = control.claim_task(window_id=window.id, task_id=first.id, owner="owner", lease_ms=60_000)
    store.append_usage_observation(first.id, observation_id="usage-native", execution_id="exec-native",
                                   role="executor", model_id="gpt", provider_id="codex",
                                   source_kind="assistant_message", source_id="codex-turn-1", status="UNKNOWN")
    control.complete_task_claim(window_id=window.id, task_id=first.id, owner="owner", epoch=epoch, result="terminal")
    current = control.get_window(window.id)
    assert (current.status, current.stop_reason, current.unknown_observation_count) == ("ACTIVE", "", 1)
    assert current.enforcement_class == "POST_RUN_OBSERVED"
    control.claim_task(window_id=window.id, task_id=second.id, owner="owner", lease_ms=60_000)  # still dispatches


def test_unknown_usage_still_stops_a_zero_budget_hard_admission_window():
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "zero-budget-hard", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(), "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"], "capabilities": ["execute_task"],
        "max_concurrent_tasks": 1, "max_tasks": 3, "max_retries": 0, "confirmation": "ACTIVATE",
    })
    # Delegated windows are HARD_ADMISSION_ENFORCED with zero token/cost limits.
    control._conn.execute("UPDATE platform_autonomous_windows SET enforcement_class='HARD_ADMISSION_ENFORCED' WHERE id=?",
                          (window.id,))
    control._conn.commit()
    task = store.create_task(title="unexpected model work", executor_kind="codex", binding_ref="chatgpt-gpt")
    epoch, _ = control.claim_task(window_id=window.id, task_id=task.id, owner="owner", lease_ms=60_000)
    store.append_usage_observation(task.id, observation_id="usage-hard", execution_id="exec-hard",
                                   role="executor", model_id="gpt", provider_id="codex",
                                   source_kind="assistant_message", source_id="codex-turn-hard", status="UNKNOWN")
    control.complete_task_claim(window_id=window.id, task_id=task.id, owner="owner", epoch=epoch, result="terminal")
    stopped = control.get_window(window.id)
    assert (stopped.status, stopped.stop_reason, stopped.enforcement_class) == ("BLOCKED", "usage_unknown", "USAGE_UNKNOWN")


def _owner_window_with_unknown_attempt(max_tokens, reservation, partial_units, *, already=0):
    """An Owner window whose one attempt ended with partial (unknown) usage, e.g. a timeout."""
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = _budget_window(autonomy, policy_id="owner-unknown", max_tokens=max_tokens, reservation=reservation)
    task = store.create_task(title="timed out", executor_kind="opencode", binding_ref="coding-glm")
    epoch, _ = control.claim_task(window_id=window.id, task_id=task.id, owner="owner", lease_ms=60_000)
    # Marked after the claim: Owner-window claim admission (receipts) is tested in test_owner_window;
    # this exercises only the settlement of an unknown-usage attempt.
    control._conn.execute("UPDATE platform_autonomous_windows SET confirmation_mode='OWNER_WINDOW', "
                          "enforcement_class='HARD_ADMISSION_ENFORCED', observed_token_units=? WHERE id=?",
                          (already, window.id))
    control._conn.commit()
    store.append_usage_observation(task.id, observation_id="usage-partial", execution_id="exec-partial",
                                   role="executor", model_id="glm", provider_id="relay", source_kind="step_finish",
                                   source_id="part-1", status="PARTIAL", input_units=partial_units, output_units=0,
                                   reasoning_units=0, cache_read_units=0, cache_write_units=0, cost_micro_units=0)
    control.complete_task_claim(window_id=window.id, task_id=task.id, owner="owner", epoch=epoch, result="terminal")
    reservation_row = control._conn.execute(
        "SELECT state, observed_token_units FROM platform_budget_reservations WHERE task_id=?", (task.id,)).fetchone()
    return control, window, reservation_row


def test_unknown_usage_in_an_owner_window_charges_the_reservation_and_continues():
    # Owner decision 2026-11-08: a timed-out attempt no longer stops the whole Owner window.
    control, window, reservation = _owner_window_with_unknown_attempt(2_000_000, 200_000, 70_000)
    after = control.get_window(window.id)
    assert after.status == "ACTIVE" and after.stop_reason in ("", None)
    assert after.observed_token_units == 200_000  # the whole reservation, not the 70k partial reading
    assert after.unknown_observation_count == 1
    assert (reservation["state"], reservation["observed_token_units"]) == ("UNKNOWN", None)  # not released
    summary = control.window_budget_summary(window.id)
    assert summary["remaining_token_units"] == 1_800_000  # charged once, not twice


def test_partial_usage_above_the_reservation_is_charged_in_full():
    control, window, _ = _owner_window_with_unknown_attempt(2_000_000, 200_000, 350_000)
    assert control.get_window(window.id).observed_token_units == 350_000


def test_a_charge_that_reaches_the_cap_stops_the_owner_window():
    control, window, _ = _owner_window_with_unknown_attempt(1_000_000, 200_000, 10, already=850_000)
    stopped = control.get_window(window.id)
    assert (stopped.status, stopped.stop_reason) == ("BLOCKED", "usage_unknown_budget_reached")
    assert stopped.observed_token_units == 1_050_000


def _owner_window_attempt(max_tokens, reservation, units, *, status="OBSERVED", cost_class=None, already=0):
    """An Owner window whose one attempt reported ``units`` tokens; optionally routed with a cost class."""
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = _budget_window(autonomy, policy_id="owner-attempt", max_tokens=max_tokens, reservation=reservation)
    task = store.create_task(title="attempt", executor_kind="opencode", binding_ref="coding-glm")
    if cost_class is not None:
        store.add_event(task.id, event_type="MODEL_SELECTED", title="Model selected", description="routed",
                        metadata={"binding_ref": "coding-glm", "reason": "cheapest_qualifying",
                                  "candidates": [{"binding_id": "coding-glm", "cost_class": cost_class},
                                                 {"binding_id": "other", "cost_class": "subscription"}]})
    epoch, _ = control.claim_task(window_id=window.id, task_id=task.id, owner="owner", lease_ms=60_000)
    control._conn.execute("UPDATE platform_autonomous_windows SET confirmation_mode='OWNER_WINDOW', "
                          "enforcement_class='HARD_ADMISSION_ENFORCED', observed_token_units=? WHERE id=?",
                          (already, window.id))
    control._conn.commit()
    store.append_usage_observation(task.id, observation_id="usage-1", execution_id="exec-1",
                                   role="executor", model_id="glm", provider_id="relay", source_kind="step_finish",
                                   source_id="part-1", status=status, input_units=units, output_units=0,
                                   reasoning_units=0, cache_read_units=0, cache_write_units=0, cost_micro_units=0)
    control.complete_task_claim(window_id=window.id, task_id=task.id, owner="owner", epoch=epoch, result="terminal")
    row = control._conn.execute(
        "SELECT state, observed_token_units FROM platform_budget_reservations WHERE task_id=?", (task.id,)).fetchone()
    return control, window, row


def test_an_owner_window_overrun_is_charged_in_full_and_the_window_continues():
    # Owner decision 2026-11-09: 936k tokens against a 0 reservation stopped batch 1.
    control, window, reservation = _owner_window_attempt(20_000_000, 100_000, 936_532)
    after = control.get_window(window.id)
    assert (after.status, after.stop_reason or "") == ("ACTIVE", "")
    assert after.observed_token_units == 936_532
    assert reservation["state"] == "OVERRUN"  # recorded truthfully


def test_an_owner_window_overrun_that_reaches_the_cap_stops_it():
    control, window, _ = _owner_window_attempt(1_000_000, 100_000, 300_000, already=800_000)
    stopped = control.get_window(window.id)
    assert (stopped.status, stopped.stop_reason) == ("BLOCKED", "usage_budget_reached")


def test_other_windows_still_stop_on_an_overrun():
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = _budget_window(autonomy, policy_id="plain", max_tokens=20_000_000, reservation=100_000)
    task = store.create_task(title="attempt", executor_kind="opencode", binding_ref="coding-glm")
    epoch, _ = control.claim_task(window_id=window.id, task_id=task.id, owner="owner", lease_ms=60_000)
    store.append_usage_observation(task.id, observation_id="usage-1", execution_id="exec-1",
                                   role="executor", model_id="glm", provider_id="relay", source_kind="step_finish",
                                   source_id="part-1", status="OBSERVED", input_units=936_532, output_units=0,
                                   reasoning_units=0, cache_read_units=0, cache_write_units=0, cost_micro_units=0)
    control.complete_task_claim(window_id=window.id, task_id=task.id, owner="owner", epoch=epoch, result="terminal")
    stopped = control.get_window(window.id)
    assert (stopped.status, stopped.stop_reason) == ("BLOCKED", "usage_reservation_overrun")


@pytest.mark.parametrize("status", ["OBSERVED", "PARTIAL"])
def test_a_free_model_does_not_count_toward_the_owner_window_cap(status):
    # Owner decision 2026-11-09: only Claude and Codex are paid; free usage is not charged.
    control, window, reservation = _owner_window_attempt(1_000_000, 100_000, 5_000_000, status=status,
                                                         cost_class="free", already=900_000)
    after = control.get_window(window.id)
    assert (after.status, after.stop_reason or "") == ("ACTIVE", "")
    assert after.observed_token_units == 900_000
    assert reservation["state"] in ("OVERRUN", "UNKNOWN")  # the observation itself is kept


@pytest.mark.parametrize("cost_class", [None, "subscription", "paid_api"])
def test_a_route_not_recorded_as_free_is_charged(cost_class):
    control, window, _ = _owner_window_attempt(20_000_000, 100_000, 300_000, cost_class=cost_class)
    assert control.get_window(window.id).observed_token_units == 300_000


@pytest.mark.parametrize("mutation", ["owner", "epoch", "window", "status", "expired", "gone"])
def test_renew_claim_is_fenced(monkeypatch, mutation):
    from reverse_agent.platform_v1 import control_store as cs

    store = TaskStore(":memory:")
    try:
        control = PlatformControlStore(store)
        autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
        window = _budget_window(autonomy, policy_id="renew", max_tokens=0, reservation=0)
        task = store.create_task(title="renew", executor_kind="deterministic_fixture")
        epoch, _ = control.claim_task(window_id=window.id, task_id=task.id, owner="worker", lease_ms=300)
        original = store._conn.execute("SELECT expires_at_ms FROM platform_coordinator_claims").fetchone()[0]
        monkeypatch.setattr(cs, "_utc_now_ms", lambda: original - 200)
        kwargs = dict(window_id=window.id, task_id=task.id, owner="worker", epoch=epoch, lease_ms=600)
        assert control.renew_claim(**kwargs)
        extended = store._conn.execute("SELECT expires_at_ms FROM platform_coordinator_claims").fetchone()[0]
        assert extended == original + 400
        if mutation == "owner":
            kwargs["owner"] = "other"
        elif mutation == "epoch":
            kwargs["epoch"] += 1
        elif mutation == "window":
            kwargs["window_id"] = "other"
        elif mutation == "status":
            store._conn.execute("UPDATE platform_coordinator_claims SET status='COMPLETED'")
        elif mutation == "expired":
            monkeypatch.setattr(cs, "_utc_now_ms", lambda: extended)
        else:
            store._conn.execute("DELETE FROM platform_coordinator_claims")
        assert not control.renew_claim(**{**kwargs, "lease_ms": 1000})
        row = store._conn.execute("SELECT expires_at_ms FROM platform_coordinator_claims").fetchone()
        assert row is None or row[0] == extended
    finally:
        store._conn.close()


def test_coordinator_renews_claim_through_long_execution(tmp_path, monkeypatch):
    import time

    store = TaskStore(":memory:")
    try:
        control = PlatformControlStore(store)
        autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
        window = _budget_window(autonomy, policy_id="long-turn", max_tokens=0, reservation=0)
        goals = GoalService(store=store, control_store=control)
        goal = _parallel_goal(goals, window.id, key="long-turn", count=1)
        task_id = control.list_goal_tasks(goal.id)[0]["task_id"]
        renewed = []
        original = control.renew_claim

        def renew(**kwargs):
            result = original(**kwargs)
            renewed.append(result)
            return result

        monkeypatch.setattr(control, "renew_claim", renew)

        def execute(task_id):
            initial = store._conn.execute("SELECT expires_at_ms FROM platform_coordinator_claims").fetchone()[0]
            time.sleep(0.9)  # Three times the injected lease.
            with store._lock:
                claim = store._conn.execute("SELECT * FROM platform_coordinator_claims").fetchone()
            assert claim["status"] == "ACTIVE"
            assert claim["expires_at_ms"] > initial
            assert claim["expires_at_ms"] > int(time.time() * 1000)
            return _ready_fixture(store, task_id)

        coordinator = UnattendedCoordinator(store=store, control_store=control, autonomy=autonomy,
            router=ExecutorRouter(), workspace_root=tmp_path, task_executor=execute, claim_lease_ms=300)
        assert coordinator.tick() == 1
        assert renewed and all(renewed)
        count = len(renewed)
        time.sleep(0.15)
        assert len(renewed) == count
        assert store.get_task(task_id).status == "READY_FOR_REVIEW_FIXTURE"
    finally:
        store._conn.close()


@pytest.mark.parametrize("raises", [False, True])
def test_failed_claim_renewal_is_logged_and_stops(tmp_path, monkeypatch, caplog, raises):
    import time

    calls = []
    def renew(**kwargs):
        calls.append(kwargs)
        if raises:
            raise TaskStoreError("fixture_fenced")
        return False

    coordinator = UnattendedCoordinator(store=None, control_store=SimpleNamespace(renew_claim=renew),
        autonomy=None, router=ExecutorRouter(), workspace_root=tmp_path, claim_lease_ms=30)
    def execute(task_id):
        time.sleep(0.12)
        return "finished"
    monkeypatch.setattr(coordinator, "_execute_task", execute)
    assert coordinator._execute_with_claim_renewal("window", "task", 1) == "finished"
    assert len(calls) == 1
    assert "claim renewal" in caplog.text


def test_parallel_batch_execution_intervals_overlap_in_recorded_evidence(tmp_path):
    """#1267 evidence basis: prove interval overlap from platform timestamps.

    The barrier proves the two executors were genuinely running at the same
    wall-clock moment; the interval markers are written through the store's own
    event log (its created_at is host-owned, not test-supplied), so the
    overlap holds in recorded evidence, not just in the test's own clocks.
    """
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "parallel-intervals", "policy_revision": 1,
        "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"],
        "capabilities": ["execute_task"],
        "max_concurrent_tasks": 2, "max_tasks": 10, "max_retries": 1,
        "confirmation": "ACTIVATE",
    })
    goal = _parallel_goal(goals, window.id, key="parallel-interval-evidence")
    barrier = threading.Barrier(2)

    def execute(task_id):
        store.add_event(task_id, event_type="EXECUTOR_RUNNING",
                        title="fixture interval start", metadata={"executor_kind": "deterministic_fixture"})
        barrier.wait(timeout=10)
        # Hold the overlap across a second boundary: store timestamps have
        # one-second resolution, so the proof needs the earlier task's
        # recorded finish to land in a strictly later second.
        time.sleep(1.2)
        result = _ready_fixture(store, task_id)
        store.add_event(task_id, event_type="EXECUTOR_FINISHED",
                        title="fixture interval end", metadata={"executor_kind": "deterministic_fixture"})
        return result

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy,
        router=ExecutorRouter(), workspace_root=tmp_path, task_executor=execute,
    )
    assert coordinator.tick() == 2
    assert control.get_goal(goal.id).status == "COMPLETED"
    intervals = {}
    for link in control.list_goal_tasks(goal.id):
        task_id = link["task_id"]
        events = store.get_events(task_id)
        starts = [e.timestamp for e in events if e.type == "EXECUTOR_RUNNING"]
        ends = [e.timestamp for e in events if e.type == "EXECUTOR_FINISHED"]
        assert len(starts) == 1 and len(ends) == 1, events
        intervals[task_id] = (starts[0], ends[0])
    (first_start, first_end), (second_start, second_end) = sorted(intervals.values())
    # Recorded overlap: the later task started strictly before the earlier
    # task's recorded finish — impossible under serial dispatch.
    assert second_start < first_end, intervals




def _redeploy_stranded(tmp_path, *, old_sha="old-authority-sha", old_planning="old-planning-sha",
                       new_sha="new-authority-sha", new_planning="new-planning-sha"):
    """An INTERRUPTED task whose durable run started under the pre-redeploy code (#1515)."""
    store = TaskStore(str(tmp_path / "redeploy.sqlite3"))
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "redeploy", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"],
        "capabilities": ["execute_task", "resume_task"],
        "max_concurrent_tasks": 1, "max_tasks": 10, "max_retries": 1,
        "confirmation": "ACTIVATE",
    })
    goal = goals.create({
        "objective": "Survive a redeploy", "idempotency_key": "redeploy-goal",
        "executor_kind": "deterministic_fixture", "orchestration_mode": "single",
    })
    goals.plan(goal.id, expected_revision=1, tasks=[{"id": "T001", "title": "Work", "instruction": "Run"}])
    goals.approve(goal.id, expected_revision=1)
    goals.launch(goal.id, expected_revision=1, window_id=window.id)
    task_id = control.list_goal_tasks(goal.id)[0]["task_id"]
    task = store.get_task(task_id)
    store._acquire_durable_lease(
        task_id=task_id, execution_id=task.execution_id, lease_owner="old-host",
        execution_authority_sha=old_sha, planning_sha=old_planning, task_status="QUEUED",
    )
    # The host restarted (redeployed); the lease expired and the task is INTERRUPTED.
    store._conn.execute("UPDATE durable_runs SET lease_expiry_ms = 1 WHERE task_id = ?", (task_id,))
    store.set_state(task_id, "INTERRUPTED")
    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy,
        router=ExecutorRouter(), workspace_root=tmp_path / "workspaces",
        execution_authority_sha=new_sha, planning_sha=new_planning, owner="new-host",
    )
    return store, control, coordinator, task_id


def _claim_status(store, task_id):
    row = store._conn.execute(
        "SELECT status FROM platform_coordinator_claims WHERE task_id = ?", (task_id,)).fetchone()
    return None if row is None else row["status"]


def test_redeploy_authority_mismatch_closes_the_attempt_as_host_version_changed(tmp_path):
    """#1515: the resume keeps refusing on the old authority SHA, but the attempt is
    closed as FAILED host_version_changed (a host fault) instead of being stranded."""
    store, _control, coordinator, task_id = _redeploy_stranded(tmp_path)
    assert coordinator.tick() == 1
    final = store.get_task(task_id)
    assert final.status == "FAILED"
    assert final.failure_classification == "host_version_changed"
    assert (final.failure_detail or "").startswith("authority_sha_mismatch:")
    # The claim was settled through the normal completion path, not abandoned.
    assert _claim_status(store, task_id) == "COMPLETE"
    [event] = [e for e in store.get_events(task_id) if e.type == "EXECUTOR_FINISHED"]
    assert event.metadata["failure_classification"] == "host_version_changed"
    # The closed attempt is terminal; a second tick does not busy-loop it.
    assert coordinator.tick() == 0
    assert store.get_task(task_id).status == "FAILED"


def test_redeploy_planning_mismatch_is_also_a_host_version_change(tmp_path):
    """#1515 names any version/identity mismatch: a changed planning SHA closes the attempt too."""
    store, _control, coordinator, task_id = _redeploy_stranded(
        tmp_path, old_sha="same-sha", new_sha="same-sha")
    assert coordinator.tick() == 1
    final = store.get_task(task_id)
    assert final.status == "FAILED" and final.failure_classification == "host_version_changed"
    assert (final.failure_detail or "").startswith("planning_sha_mismatch:")


def test_redeploy_recovery_does_not_swallow_other_resume_refusals(tmp_path, monkeypatch):
    """Only host-version refusals are recovered; any other resume refusal still strands as before."""
    from reverse_agent.platform_v1.durable_execution import DurableResumeError, DurableExecutionService
    store, _control, coordinator, task_id = _redeploy_stranded(
        tmp_path, old_sha="same-sha", old_planning="same-sha", new_sha="same-sha", new_planning="same-sha")

    def refuse(self, task_id, *, lease_owner="", **kwargs):
        raise DurableResumeError("worktree_not_found:/gone")
    monkeypatch.setattr(DurableExecutionService, "resume_single", refuse)
    assert coordinator.tick() == 0
    assert store.get_task(task_id).status == "INTERRUPTED"
    assert _claim_status(store, task_id) != "ACTIVE"


@pytest.mark.parametrize("trace", ["none", "worktree", "checkpoint", "external_operation"])
def test_pre_dispatch_resume_refusal_closes_the_attempt_as_orphaned_preparation(tmp_path, monkeypatch, trace):
    """2026-11-17: a run a restart stopped before PRE_PLANNER has nothing to reconstruct.
    While nothing of it was dispatched the refusal closes the attempt, fenced like a
    redeploy close; with any trace of dispatch the refusal still strands as before."""
    from reverse_agent.platform_v1.durable_execution import DurableResumeError, DurableExecutionService
    store, _control, coordinator, task_id = _redeploy_stranded(
        tmp_path, old_sha="same-sha", old_planning="same-sha", new_sha="same-sha", new_planning="same-sha")
    run_id = store._conn.execute("SELECT run_id FROM durable_runs WHERE task_id = ?", (task_id,)).fetchone()[0]
    if trace == "worktree":
        store._conn.execute("UPDATE durable_runs SET worktree_prepared_at = 'now' WHERE run_id = ?", (run_id,))
    elif trace == "checkpoint":
        store._conn.execute("UPDATE durable_runs SET accepted_checkpoint = 'PRE_PLANNER' WHERE run_id = ?", (run_id,))
    elif trace == "external_operation":
        store._conn.execute(
            "INSERT INTO durable_external_operations (operation_id, run_id, task_id, operation_key, idempotency_key, "
            "request_digest, state, created_at, updated_at) VALUES ('op', ?, ?, 'k', 'i', 'd', 'SUCCESS', 'n', 'n')",
            (run_id, task_id))
    store._conn.commit()

    def refuse(self, task_id, *, lease_owner="", **kwargs):
        raise DurableResumeError(f"pre_pre_planner_no_reconstruction_path:{task_id}:accepted_checkpoint_empty_fail_closed")
    monkeypatch.setattr(DurableExecutionService, "resume_single", refuse)
    feedback = []
    monkeypatch.setattr(coordinator, "_report_account_feedback", lambda *a, **k: feedback.append(a))
    if trace != "none":
        assert coordinator.tick() == 0
        assert store.get_task(task_id).status == "INTERRUPTED"
        assert _claim_status(store, task_id) == "FAILED"
        return
    assert coordinator.tick() == 1
    final = store.get_task(task_id)
    assert (final.status, final.failure_classification) == ("FAILED", "orphaned_preparation")
    assert final.failure_detail.startswith("pre_pre_planner_no_reconstruction_path:")
    assert _claim_status(store, task_id) == "COMPLETE"
    [event] = [e for e in store.get_events(task_id) if e.type == "EXECUTOR_FINISHED"]
    assert event.metadata["failure_classification"] == "orphaned_preparation"
    assert feedback == []  # a host fault is not account evidence
    assert coordinator.tick() == 0


def test_free_host_resume_in_a_continuous_window_spends_no_retry(tmp_path):
    """#1538 / decision B: re-claiming a host-interrupted task in a continuous window is not
    gated by, and does not spend, retries_used; a resume that failed since, or a window
    with an expiry, still is."""
    store, control, _coordinator, task_id = _redeploy_stranded(tmp_path)
    window = control.active_window()
    store._conn.execute("UPDATE durable_runs SET recovery_classification = 'orphan_stale_lease' WHERE task_id = ?",
                        (task_id,))
    store._conn.execute("UPDATE platform_autonomous_windows SET retries_used = max_retries WHERE id = ?", (window.id,))
    store._conn.commit()
    # A window with an expiry: exhausted retries gate the INTERRUPTED task as before.
    assert task_id not in control.runnable_tasks(window.id, respect_attempt_limits=True)
    with pytest.raises(TaskStoreError, match="window_retry_budget_exhausted"):
        control.claim_task(window_id=window.id, task_id=task_id, owner="new-host", lease_ms=60_000)
    goal_id = control.goal_id_for_task(task_id)
    control.append_receipt(window_id=window.id, operation_type="owner_window_admission",
                           capability="execute_task", repository="dddd2024/reverse-agent", subject_id=goal_id,
                           decision="allowed", reason="test", input_payload={}, result="ok")
    from reverse_agent.platform_v1.control_store import OWNER_WINDOW_MODE, OWNER_WINDOW_RECEIPT
    store._conn.execute("UPDATE platform_operation_receipts SET operation_type = ?, confirmation_mode = ? "
                        "WHERE subject_id = ?", (OWNER_WINDOW_RECEIPT, OWNER_WINDOW_MODE, goal_id))
    store._conn.execute("UPDATE platform_autonomous_windows SET confirmation_mode = ?, expires_at = '' WHERE id = ?",
                        (OWNER_WINDOW_MODE, window.id))
    store._conn.commit()
    assert control.get_window(window.id).continuous
    assert task_id in control.runnable_tasks(window.id, respect_attempt_limits=True)
    before = control.get_window(window.id)
    epoch, after = control.claim_task(window_id=window.id, task_id=task_id, owner="new-host", lease_ms=60_000)
    assert (after.retries_used, after.tasks_started) == (before.retries_used, before.tasks_started)
    # That resume fails and abandons its claim: the next re-claim is a normal retry again.
    control.abandon_task_claim(window_id=window.id, task_id=task_id, owner="new-host", epoch=epoch,
                               reason="resume_refused")
    assert task_id not in control.runnable_tasks(window.id, respect_attempt_limits=True)
    with pytest.raises(TaskStoreError, match="window_retry_budget_exhausted"):
        control.claim_task(window_id=window.id, task_id=task_id, owner="new-host", lease_ms=60_000)


@pytest.mark.parametrize("successor", ["durable_resume", "claim_takeover", "re_leased"])
def test_redeploy_close_is_fenced_against_a_successor_that_won_the_race(tmp_path, monkeypatch, successor):
    """Review blocker on 952b366f: a successor that resumes, re-claims or re-runs the task
    between the coordinator's read and its close must never be overwritten as FAILED."""
    from reverse_agent.platform_v1.durable_execution import DurableResumeError, DurableExecutionService
    store, _control, coordinator, task_id = _redeploy_stranded(tmp_path)
    future_ms = int(time.time() * 1000) + 600000

    def resume_then_lose_the_race(self, task_id, *, lease_owner="", **kwargs):
        # The refusal is computed, then a successor wins before the close transaction.
        if successor == "durable_resume":
            store._conn.execute(
                "UPDATE durable_runs SET lease_owner = 'successor', lease_epoch = lease_epoch + 1, "
                "lease_expiry_ms = ? WHERE task_id = ?", (future_ms, task_id))
            store._conn.execute("UPDATE tasks SET status = 'RUNNING' WHERE id = ?", (task_id,))
        elif successor == "claim_takeover":
            store._conn.execute(
                "UPDATE platform_coordinator_claims SET owner = 'successor-host', epoch = epoch + 1 "
                "WHERE task_id = ?", (task_id,))
        else:
            # Re-leased by another owner (one durable run per task), status not yet moved.
            store._conn.execute(
                "UPDATE durable_runs SET lease_owner = 'successor', lease_epoch = lease_epoch + 1, "
                "lease_expiry_ms = ? WHERE task_id = ?", (future_ms, task_id))
        raise DurableResumeError("authority_sha_mismatch:old-authority-sha!=new-authority-sha")
    monkeypatch.setattr(DurableExecutionService, "resume_single", resume_then_lose_the_race)
    refusals = []
    close = coordinator._fail_redeploy_stranded_task

    def recording_close(*args, **kwargs):
        try:
            return close(*args, **kwargs)
        except TaskStoreError as exc:
            refusals.append(str(exc))
            raise
    monkeypatch.setattr(coordinator, "_fail_redeploy_stranded_task", recording_close)
    assert coordinator.tick() == 0  # the stale handler wrote nothing and abandoned its own claim
    final = store.get_task(task_id)
    assert final.failure_classification != "host_version_changed"
    assert final.status == ("RUNNING" if successor == "durable_resume" else "INTERRUPTED")
    assert not [e for e in store.get_events(task_id)
                if e.metadata.get("failure_classification") == "host_version_changed"]
    assert refusals and refusals[0].startswith(f"host_version_close_fenced:{task_id}:"), refusals


def test_redeploy_close_requires_the_callers_claim(tmp_path):
    """The close is only made under the executing worker's own claim identity."""
    store, _control, coordinator, task_id = _redeploy_stranded(tmp_path)
    with pytest.raises(TaskStoreError, match="host_version_close_unfenced"):
        coordinator._fail_redeploy_stranded_task(task_id, detail="authority_sha_mismatch:x!=y",
                                                 observed=coordinator._latest_durable_run_identity(task_id))
    assert store.get_task(task_id).status == "INTERRUPTED"


class TestConcurrentRuns:
    """#1552: one coordinator advances every active continuous run."""

    def runs(self, setup, tmp_path, *counts, max_concurrent=3, **options):  # noqa: F811
        control = setup.host._control_store
        windows, tasks = [], []
        for index, count in enumerate(counts):
            goal = setup.planned(f"run-{index}", "codex", "pinned", tasks=count)
            windows.append(admit(setup.host, (goal.id,), continuous=True, hours=0, max_tasks=0,
                                 max_concurrent=max_concurrent, separate_run=index > 0)[0])
            tasks.append([link["task_id"] for link in control.list_goal_tasks(goal.id)])
        ran = []

        def finish(task_id):
            ran.append(task_id)
            setup.db.set_state(task_id, "READY_FOR_REVIEW")
            return SimpleNamespace(success=True)
        coordinator = UnattendedCoordinator(
            store=setup.db, control_store=control,
            autonomy=AutonomyService(control_store=control, capabilities=CapabilityRegistry()),
            router=ExecutorRouter(), workspace_root=tmp_path / "ws", task_executor=finish, **options)
        return coordinator, control, windows, tasks, ran

    def test_a_long_queue_does_not_starve_the_other_run(self, setup, tmp_path):  # noqa: F811
        coordinator, _, windows, tasks, ran = self.runs(setup, tmp_path, 5, 1)
        assert coordinator.tick() == 3  # the aggregate, not three per window
        assert set(ran) == {*tasks[0][:2], tasks[1][0]}
        assert coordinator.tick() == 3
        assert set(ran) == {*tasks[0], *tasks[1]}
        assert coordinator.status()["active_window_ids"] == [window.id for window in windows]

    def test_one_free_slot_alternates_between_runs(self, setup, tmp_path):  # noqa: F811
        coordinator, control, _, tasks, ran = self.runs(setup, tmp_path, 3, 3)
        control.aggregate_concurrency = lambda windows: 1
        for _ in range(4):
            assert coordinator.tick() == 1
        assert ran == [tasks[0][0], tasks[1][0], tasks[0][1], tasks[1][1]]

    def test_an_unavailable_account_in_one_run_leaves_the_other_working(self, setup, tmp_path):  # noqa: F811
        def prepare(task):
            if task.id in blocked:
                raise TaskStoreError("QUOTA_WAIT:unknown_reset")
            return None
        blocked: set = set()
        coordinator, _, _, tasks, ran = self.runs(setup, tmp_path, 2, 2, quota_preparer=prepare)
        blocked.update(tasks[0])
        assert coordinator.tick() == 2
        assert set(ran) == set(tasks[1])
        assert all(setup.db.get_task(task_id).status == "QUEUED" for task_id in tasks[0])

    def test_a_broken_scan_of_one_run_leaves_the_other_working(self, setup, tmp_path, monkeypatch):  # noqa: F811
        coordinator, control, windows, tasks, ran = self.runs(setup, tmp_path, 1, 1)
        real = control.runnable_tasks

        def runnable(window_id, **kwargs):
            if window_id == windows[0].id:
                raise RuntimeError("scan")
            return real(window_id, **kwargs)
        monkeypatch.setattr(control, "runnable_tasks", runnable)
        assert coordinator.tick() == 1 and ran == tasks[1]

    def test_stopping_one_run_leaves_its_tasks_and_the_other_run_alone(self, setup, tmp_path):  # noqa: F811
        coordinator, control, windows, tasks, ran = self.runs(setup, tmp_path, 2, 2)
        control.stop_window(windows[1].id)
        assert coordinator.tick() == 2 and set(ran) == set(tasks[0])
        assert coordinator.tick() == 0
        assert all(setup.db.get_task(task_id).status == "QUEUED" for task_id in tasks[1])

    def test_a_run_stopped_while_its_batch_waits_is_not_started(self, setup, tmp_path):  # noqa: F811
        coordinator, control, windows, tasks, ran = self.runs(setup, tmp_path, 1, 1)
        finish = coordinator.task_executor

        def stop_other(task_id):
            control.stop_window(windows[1].id)
            return finish(task_id)
        coordinator.task_executor = stop_other
        assert coordinator.tick() == 1 and ran == tasks[0]
        assert _claim_status(setup.db, tasks[1][0]) == "FAILED"
        assert setup.db.get_task(tasks[1][0]).status == "QUEUED"

    def test_the_live_poller_fills_at_most_the_aggregate(self, setup, tmp_path):  # noqa: F811
        coordinator, control, _, tasks, ran = self.runs(setup, tmp_path, 3, 3, poll_interval=0.1)
        release, lock, live, peak = threading.Event(), threading.Lock(), [0], [0]
        finish = coordinator.task_executor

        def slow(task_id):
            with lock:
                live[0] += 1
                peak[0] = max(peak[0], live[0])
            assert release.wait(10)
            with lock:
                live[0] -= 1
                return finish(task_id)
        coordinator.task_executor = slow
        coordinator.start()
        try:
            deadline = time.monotonic() + 8
            while live[0] < 3 and time.monotonic() < deadline:
                time.sleep(0.02)
            ticks = coordinator.status()["ticks"]
            while coordinator.status()["ticks"] < ticks + 3 and time.monotonic() < deadline:
                time.sleep(0.02)
            assert live[0] == 3 and len({coordinator._active_task_windows[t] for t in coordinator._active_task_ids}) == 2
            release.set()
            while len(ran) < 6 and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            release.set()
            coordinator.stop(timeout=8)
        assert peak[0] == 3 and sorted(ran) == sorted([*tasks[0], *tasks[1]])

    def test_escalation_sweeps_the_goals_of_every_run(self, setup, tmp_path):  # noqa: F811
        seen = []
        coordinator, control, windows, tasks, _ = self.runs(setup, tmp_path, 1, 1, goal_escalator=seen.append)
        for (task_id,) in tasks:
            setup.db.set_state(task_id, "FAILED")
        coordinator._sweep_escalations()
        assert sorted(seen) == sorted(goal.id for window in windows for goal in control.list_window_goals(window.id))

    def test_a_resume_is_authorized_by_its_own_window_not_the_newest(self, setup, tmp_path):  # noqa: F811
        coordinator, control, windows, tasks, _ = self.runs(setup, tmp_path, 1, 1)
        assert coordinator._execution_window_id(tasks[0][0]) == windows[0].id
        coordinator._claim_local.claim = (windows[1].id, tasks[1][0], 1)
        assert coordinator._execution_window_id(tasks[1][0]) == windows[1].id
        assert coordinator._execution_window_id(tasks[0][0]) == windows[0].id
        assert control.active_window().id == windows[1].id

    def test_one_publication_per_tick_whichever_run_has_it(self, setup, tmp_path, monkeypatch):  # noqa: F811
        coordinator, _, windows, _, _ = self.runs(setup, tmp_path, 1, 1)
        coordinator.landing_loop = SimpleNamespace(tick=lambda *a, **k: None)
        offered = []
        monkeypatch.setattr(coordinator, "_publish_ready", lambda window: offered.append(window.id) or True)
        coordinator.tick()
        coordinator.tick()
        assert sorted(offered) == sorted(window.id for window in windows)


def _failed_and_queued_fixture(tmp_path, *, failed_count=1):
    store = TaskStore(str(tmp_path / "coordinator.sqlite3"))
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(store=store, control_store=control)
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "nonblocking-startup-sweep", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=2)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"], "capabilities": ["execute_task"],
        "max_concurrent_tasks": 1, "max_tasks": 10, "max_retries": 1, "confirmation": "ACTIVATE",
    })
    for idx in range(failed_count):
        goal = goals.create({
            "objective": f"Failed goal {idx}", "idempotency_key": f"failed-goal-{idx}",
            "executor_kind": "deterministic_fixture", "orchestration_mode": "single",
        })
        goals.plan(goal.id, expected_revision=1, tasks=[{"id": "T001", "title": "failed", "instruction": "fail"}])
        goals.approve(goal.id, expected_revision=1)
        goals.launch(goal.id, expected_revision=1, window_id=window.id)
        failed_task_id = control.list_goal_tasks(goal.id)[0]["task_id"]
        store._conn.execute(
            "UPDATE tasks SET status='FAILED', failure_classification='deterministic_validation_failure' WHERE id=?",
            (failed_task_id,),
        )
    queued_goal = goals.create({
        "objective": "Runnable goal", "idempotency_key": "runnable-goal",
        "executor_kind": "deterministic_fixture", "orchestration_mode": "single",
    })
    goals.plan(queued_goal.id, expected_revision=1, tasks=[{"id": "T001", "title": "run", "instruction": "run"}])
    goals.approve(queued_goal.id, expected_revision=1)
    goals.launch(queued_goal.id, expected_revision=1, window_id=window.id)
    store._conn.commit()
    return store, control, autonomy


def test_start_returns_before_slow_first_escalation_sweep_and_sweeps_before_first_dispatch(tmp_path):
    store, control, autonomy = _failed_and_queued_fixture(tmp_path, failed_count=1)
    order: list[str] = []
    order_lock = threading.Lock()
    sweep_entered = threading.Event()
    allow_finish = threading.Event()
    dispatched_done = threading.Event()

    def escalator(_goal_id: str) -> tuple:
        with order_lock:
            order.append("sweep_start")
        sweep_entered.set()
        allow_finish.wait(timeout=10.0)
        with order_lock:
            order.append("sweep_end")
        return ()

    def execute(task_id: str):
        with order_lock:
            order.append("dispatch")
        result = _ready_fixture(store, task_id)
        dispatched_done.set()
        return result

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
        workspace_root=tmp_path / "workspaces", goal_escalator=escalator,
        task_executor=execute, poll_interval=0.05,
    )
    try:
        started_at = time.monotonic()
        coordinator.start()
        assert time.monotonic() - started_at < 2.0
        assert sweep_entered.wait(timeout=5.0)
        status = coordinator.status()
        assert status["enabled"] is True
        assert status["lifecycle"] == "RECOVERING"
        assert status["recovering"] is True
        assert status["accepting_work"] is False
        assert status["ticks"] == 0
        assert coordinator.tick() == 0
        assert coordinator.tick(background=True) == 0
        with order_lock:
            assert "dispatch" not in order

        allow_finish.set()
        assert dispatched_done.wait(timeout=5.0)
        deadline = time.monotonic() + 2.0
        while coordinator.status()["recovering"] and time.monotonic() < deadline:
            time.sleep(0.02)
        with order_lock:
            assert order[:3] == ["sweep_start", "sweep_end", "dispatch"]
        running = coordinator.status()
        assert running["lifecycle"] == "RUNNING"
        assert running["recovering"] is False
        assert running["accepting_work"] is True
    finally:
        allow_finish.set()
        coordinator.stop(timeout=5.0)
        store._conn.close()


def test_stop_during_startup_sweep_halts_remaining_goals_without_dispatch(tmp_path):
    store, control, autonomy = _failed_and_queued_fixture(tmp_path, failed_count=2)
    swept: list[str] = []
    dispatched: list[str] = []
    sweep_entered = threading.Event()
    allow_finish = threading.Event()

    def escalator(goal_id: str) -> tuple:
        swept.append(goal_id)
        sweep_entered.set()
        allow_finish.wait(timeout=10.0)
        return ()

    def execute(task_id: str):
        dispatched.append(task_id)
        return _ready_fixture(store, task_id)

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
        workspace_root=tmp_path / "workspaces", goal_escalator=escalator,
        task_executor=execute, poll_interval=0.05,
    )
    stopper = None
    try:
        coordinator.start()
        assert sweep_entered.wait(timeout=5.0)
        stopper = threading.Thread(target=lambda: coordinator.stop(timeout=5.0), daemon=True)
        stopper.start()
        deadline = time.monotonic() + 2.0
        while not coordinator._stop.is_set() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert coordinator._stop.is_set()
        draining = coordinator.status()
        assert draining["lifecycle"] == "DRAINING"
        assert draining["recovering"] is False
        allow_finish.set()
        stopper.join(timeout=5.0)
        assert not stopper.is_alive()
        assert len(swept) == 1
        assert dispatched == []
        stopped = coordinator.status()
        assert stopped["lifecycle"] == "STOPPED"
        assert stopped["recovering"] is False
    finally:
        allow_finish.set()
        coordinator.stop(timeout=5.0)
        if stopper is not None:
            stopper.join(timeout=2.0)
        store._conn.close()


def _backoff_sweep_case(monkeypatch, *, two_steps: bool = False):
    from reverse_agent.platform_v1 import goal_service as gs
    from reverse_agent.platform_v1 import unattended_coordinator as uc

    wall = [1_800_000_000.0]
    mono = [1000.0]
    monkeypatch.setattr(gs.time, "time", lambda: wall[0])
    monkeypatch.setattr(uc.time, "monotonic", lambda: mono[0])
    monkeypatch.setattr(gs, "resolve_repository_workspace", lambda repository: object())
    monkeypatch.setattr(gs, "repository_base", lambda repository: "b" * 40)

    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(
        store=store,
        control_store=control,
        task_resolver=lambda plan_task, *, goal, **kw: {
            "binding_ref": "bind-a",
            "executor_kind": "opencode",
            "model_id": "m/a",
            "tier": 3,
            "reason": "fixture",
            "context_window": 128000,
        },
    )
    plan_tasks = [{"id": "T001", "title": "Step 1", "instruction": "Step 1", "agent_role": "coder"}]
    if two_steps:
        plan_tasks.append({"id": "T002", "title": "Step 2", "instruction": "Step 2", "agent_role": "coder"})
    goal = goals.create({
        "objective": "Backoff sweep scheduling",
        "repository": "dddd2024/Nerelan",
        "idempotency_key": f"sweep-backoff-{two_steps}",
        "executor_kind": "opencode",
        "orchestration_mode": "agent_team",
        "binding_ref": "",
    })
    goals.plan(goal.id, expected_revision=1, tasks=plan_tasks)
    goals.approve(goal.id, expected_revision=1)
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "continuous-sweep-test",
        "policy_revision": 1,
        "owner_identity": "owner@example",
        "starts_at": (now - timedelta(seconds=5)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/Nerelan"],
        "capabilities": ["execute_task"],
        "max_concurrent_tasks": 2,
        "max_tasks": 10,
        "max_retries": 0,
        "confirmation": "ACTIVATE",
    })
    goals.launch(goal.id, expected_revision=1, window_id=window.id)
    control.append_receipt(
        window_id=window.id,
        operation_type="owner_window_admission",
        capability="execute_task",
        repository="dddd2024/Nerelan",
        subject_id=goal.id,
        decision="allowed",
        reason="test",
        input_payload={},
        result="ok",
    )
    from reverse_agent.platform_v1.control_store import OWNER_WINDOW_MODE, OWNER_WINDOW_RECEIPT
    store._conn.execute(
        "UPDATE platform_operation_receipts SET operation_type = ?, confirmation_mode = ? WHERE subject_id = ?",
        (OWNER_WINDOW_RECEIPT, OWNER_WINDOW_MODE, goal.id),
    )
    store._conn.execute(
        "UPDATE platform_autonomous_windows SET confirmation_mode = ?, expires_at = '' WHERE id = ?",
        (OWNER_WINDOW_MODE, window.id),
    )
    store._conn.commit()

    calls: list[str] = []

    def escalator(gid: str) -> tuple:
        calls.append(gid)
        return goals.escalate_failed_tasks(gid)

    coordinator = uc.UnattendedCoordinator.__new__(uc.UnattendedCoordinator)
    coordinator.control_store = control
    coordinator._last_error = ""
    coordinator.goals = goals
    coordinator.goal_escalator = escalator

    def advance(seconds: float) -> None:
        wall[0] += seconds
        mono[0] += seconds

    def link_task(plan_task_id: str) -> str:
        return next(
            row["task_id"] for row in control.list_goal_tasks(goal.id)
            if row["plan_task_id"] == plan_task_id
        )

    return store, control, goals, goal, coordinator, wall, calls, advance, link_task, uc, gs


def test_sweep_reexamines_patient_429_on_first_tick_after_backoff_expiry(monkeypatch):
    store, _, goals, goal, coordinator, wall, calls, advance, link_task, _, gs = _backoff_sweep_case(monkeypatch)
    try:
        monkeypatch.setattr(gs, "MAX_TRANSIENT_RETRIES", 0)
        task_id = link_task("T001")
        age = datetime.fromtimestamp(wall[0] - (gs.TRANSIENT_BACKOFF_SECONDS - 30.0), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status='FAILED', failure_classification='api_error_429', "
            "failure_detail='opencode_server:api_error_429', updated_at=? WHERE id=?",
            (age, task_id),
        )
        store._conn.commit()

        coordinator._sweep_escalations()
        assert len(calls) == 1
        assert goals.next_backoff_delay(goal.id) == pytest.approx(30.0)
        assert link_task("T001") == task_id

        advance(15.0)
        coordinator._sweep_escalations()
        assert len(calls) == 1  # still inside 30 s backoff

        advance(16.0)  # 31 s after initial sweep: 1 s past backoff expiry
        coordinator._sweep_escalations()
        assert len(calls) == 2
        replacement = link_task("T001")
        assert replacement != task_id
        assert store.get_task(replacement).status == "QUEUED"
        assert goals.next_backoff_delay(goal.id) is None
    finally:
        store._conn.close()


def test_sweep_reexamines_stalled_step_after_backoff_and_clamps_long_backoff(monkeypatch):
    store, _, goals, goal, coordinator, wall, calls, advance, link_task, uc, gs = _backoff_sweep_case(monkeypatch)
    try:
        monkeypatch.setattr(gs, "MAX_TRANSIENT_RETRIES", 0)
        goals.roster_resolver = lambda role: ("opencode", "bind-a")
        goals.task_resolver = None  # same binding resumes once backoff expires
        task_id = link_task("T001")
        # 30 s remaining on a 120 s stall backoff.
        age_30 = datetime.fromtimestamp(wall[0] - (gs.TRANSIENT_BACKOFF_SECONDS - 30.0), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status='FAILED', failure_classification='server_stream_stalled', "
            "failure_detail='opencode_server:server_stream_stalled', updated_at=? WHERE id=?",
            (age_30, task_id),
        )
        store._conn.commit()

        coordinator._sweep_escalations()
        assert len(calls) == 1
        assert goals.next_backoff_delay(goal.id) == pytest.approx(30.0)
        advance(31.0)
        coordinator._sweep_escalations()
        assert len(calls) == 2
        second_task = link_task("T001")
        assert second_task != task_id

        # A backoff longer than SWEEP_REPEAT_SECONDS (2000 s left) clamps to 900 s upper bound.
        monkeypatch.setattr(gs, "TRANSIENT_BACKOFF_SECONDS", 2500)
        monkeypatch.setattr(gs, "PATIENT_BACKOFF_MAX_SECONDS", 7200)
        age_2000 = datetime.fromtimestamp(wall[0] - 500.0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status='FAILED', failure_classification='api_error_429', "
            "failure_detail='opencode_server:api_error_429', updated_at=? WHERE id=?",
            (age_2000, second_task),
        )
        store._conn.commit()

        coordinator._sweep_escalations()
        assert len(calls) == 3
        # Second retry (free_used=1): 2500 * 2**1 - 500 = 4500 s remaining, clamped to 900 s.
        assert goals.next_backoff_delay(goal.id) == pytest.approx(4500.0)

        advance(uc.SWEEP_REPEAT_SECONDS - 1.0)
        coordinator._sweep_escalations()
        assert len(calls) == 3

        advance(1.0)
        coordinator._sweep_escalations()
        assert len(calls) == 4
        assert link_task("T001") == second_task
    finally:
        store._conn.close()


def test_sweep_keeps_repeat_interval_for_unroutable_and_earliest_for_mixed_steps(monkeypatch):
    store, _, goals, goal, coordinator, wall, calls, advance, link_task, uc, gs = _backoff_sweep_case(
        monkeypatch, two_steps=True
    )
    try:
        # Both steps initially unroutable / held -> SWEEP_REPEAT_SECONDS applies without event spam.
        t1 = link_task("T001")
        t2 = link_task("T002")
        store._conn.execute(
            "UPDATE tasks SET status='FAILED', failure_classification='api_error_429', updated_at='2026-11-22T00:00:00Z' WHERE id=?",
            (t1,),
        )
        store._conn.execute("UPDATE tasks SET status='BLOCKED' WHERE id=?", (t2,))
        store._conn.commit()

        def no_model(*args, **kwargs):
            raise TaskStoreError("no_runnable_model")

        goals.task_resolver = no_model
        coordinator._sweep_escalations()
        assert len(calls) == 1
        assert goals.next_backoff_delay(goal.id) is None
        assert len([e for e in store.get_events(t1) if e.type == "MODEL_SELECTION_FAILED"]) == 1

        # Sweep 2 sees t1.updated_at updated by Sweep 1; after that, unchanged tasks wait 900 s.
        advance(10.0)
        coordinator._sweep_escalations()
        assert len(calls) == 2
        advance(uc.SWEEP_REPEAT_SECONDS - 1.0)
        coordinator._sweep_escalations()
        assert len(calls) == 2
        advance(1.0)
        coordinator._sweep_escalations()
        assert len(calls) == 3
        assert len([e for e in store.get_events(t1) if e.type == "MODEL_SELECTION_FAILED"]) == 1

        # Mixed goal: T001 held BLOCKED, T002 has a 30 s patient backoff -> wakes at 30 s for T002.
        monkeypatch.setattr(gs, "MAX_TRANSIENT_RETRIES", 0)
        goals.task_resolver = lambda plan_task, *, goal, **kw: {
            "binding_ref": "bind-a",
            "executor_kind": "opencode",
            "model_id": "m/a",
            "tier": 3,
            "reason": "fixture",
            "context_window": 128000,
        }
        store._conn.execute("UPDATE tasks SET status='BLOCKED' WHERE id=?", (t1,))
        age_30 = datetime.fromtimestamp(wall[0] - (gs.TRANSIENT_BACKOFF_SECONDS - 30.0), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status='FAILED', failure_classification='api_error_429', "
            "failure_detail='opencode_server:api_error_429', updated_at=? WHERE id=?",
            (age_30, t2),
        )
        store._conn.commit()

        coordinator._sweep_escalations()
        assert len(calls) == 4
        assert goals.next_backoff_delay(goal.id) == pytest.approx(30.0)

        advance(29.0)
        coordinator._sweep_escalations()
        assert len(calls) == 4

        advance(2.0)  # 31 s: T002 escalates to QUEUED, leaving only held T001
        coordinator._sweep_escalations()
        assert len(calls) == 5
        assert link_task("T002") != t2
        assert goals.next_backoff_delay(goal.id) is None

        # Next sweep observes the smaller stuck set ([T001] only) once and settles on 900 s.
        advance(1.0)
        coordinator._sweep_escalations()
        assert len(calls) == 6
        assert goals.next_backoff_delay(goal.id) is None

        # Only held T001 remains -> next sweep waits the full SWEEP_REPEAT_SECONDS.
        advance(uc.SWEEP_REPEAT_SECONDS - 1.0)
        coordinator._sweep_escalations()
        assert len(calls) == 6
        advance(1.0)
        coordinator._sweep_escalations()
        assert len(calls) == 7
    finally:
        store._conn.close()


def test_live_coordinator_runs_due_backoff_sweep_before_reconcile_interval(tmp_path, monkeypatch):
    from reverse_agent.platform_v1 import goal_service as gs

    monkeypatch.setattr(gs, "MAX_TRANSIENT_RETRIES", 0)
    monkeypatch.setattr(gs, "TRANSIENT_BACKOFF_SECONDS", 1)
    monkeypatch.setattr(gs, "resolve_repository_workspace", lambda repository: object())
    monkeypatch.setattr(gs, "repository_base", lambda repository: "b" * 40)

    store = TaskStore(str(tmp_path / "live_backoff.sqlite3"))
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    goals = GoalService(
        store=store,
        control_store=control,
        task_resolver=lambda plan_task, *, goal, **kw: {
            "binding_ref": "bind-a",
            "executor_kind": "opencode",
            "model_id": "m/a",
            "tier": 3,
            "reason": "fixture",
            "context_window": 128000,
        },
    )
    goal = goals.create({
        "objective": "Live backoff wake",
        "repository": "dddd2024/Nerelan",
        "idempotency_key": "live-backoff-wake",
        "executor_kind": "opencode",
        "orchestration_mode": "agent_team",
        "binding_ref": "",
    })
    goals.plan(goal.id, expected_revision=1, tasks=[{"id": "T001", "title": "Step", "instruction": "Step", "agent_role": "coder"}])
    goals.approve(goal.id, expected_revision=1)
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "live-backoff-window",
        "policy_revision": 1,
        "owner_identity": "owner@example",
        "starts_at": (now - timedelta(seconds=5)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/Nerelan"],
        "capabilities": ["execute_task"],
        "max_concurrent_tasks": 1,
        "max_tasks": 10,
        "max_retries": 0,
        "confirmation": "ACTIVATE",
    })
    goals.launch(goal.id, expected_revision=1, window_id=window.id)
    control.append_receipt(
        window_id=window.id,
        operation_type="owner_window_admission",
        capability="execute_task",
        repository="dddd2024/Nerelan",
        subject_id=goal.id,
        decision="allowed",
        reason="test",
        input_payload={},
        result="ok",
    )
    from reverse_agent.platform_v1.control_store import OWNER_WINDOW_MODE, OWNER_WINDOW_RECEIPT
    store._conn.execute(
        "UPDATE platform_operation_receipts SET operation_type = ?, confirmation_mode = ? WHERE subject_id = ?",
        (OWNER_WINDOW_RECEIPT, OWNER_WINDOW_MODE, goal.id),
    )
    store._conn.execute(
        "UPDATE platform_autonomous_windows SET confirmation_mode = ?, expires_at = '' WHERE id = ?",
        (OWNER_WINDOW_MODE, window.id),
    )
    store._conn.commit()

    first_task = control.list_goal_tasks(goal.id)[0]["task_id"]
    # Failed at current second -> 1 s backoff expires in ~1 s, well before 60 s reconcile_interval.
    recent = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    store._conn.execute(
        "UPDATE tasks SET status='FAILED', failure_classification='api_error_429', "
        "failure_detail='opencode_server:api_error_429', updated_at=? WHERE id=?",
        (recent, first_task),
    )
    store._conn.commit()

    dispatched = threading.Event()

    def fake_execute(task_id: str):
        if task_id != first_task:
            dispatched.set()
        return _ready_fixture(store, task_id)

    coordinator = UnattendedCoordinator(
        store=store,
        control_store=control,
        autonomy=autonomy,
        router=ExecutorRouter(),
        workspace_root=tmp_path / "workspaces",
        goal_escalator=goals.escalate_failed_tasks,
        goals=goals,
        task_executor=fake_execute,
        poll_interval=0.1,
        reconcile_interval=60.0,
    )
    try:
        coordinator.start()
        assert dispatched.wait(timeout=5.0)
        replacement = control.list_goal_tasks(goal.id)[0]["task_id"]
        assert replacement != first_task
    finally:
        coordinator.stop(timeout=5.0)
        store._conn.close()


def test_quota_wait_skips_duplicate_policy_receipts_and_last_error(tmp_path) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    now = datetime.now(timezone.utc)
    window = autonomy.activate(
        {
            "policy_id": "quota-wait-receipt-test",
            "policy_revision": 1,
            "owner_identity": "owner@example",
            "starts_at": (now - timedelta(seconds=5)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(),
            "repositories": ["dddd2024/Nerelan"],
            "max_tasks": 4,
            "max_concurrent_tasks": 1,
            "max_retries": 1,
            "capabilities": ["execute_task"],
            "confirmation": "ACTIVATE",
        }
    )
    goal = control.create_goal(
        title="Held goal",
        objective="Held goal",
        repository="dddd2024/Nerelan",
        idempotency_key="quota-wait-receipt-goal",
        executor_kind="opencode",
        orchestration_mode="single",
        binding_ref="coding-free",
    )
    control.save_goal_plan(
        goal.id,
        expected_revision=1,
        spec_markdown="spec",
        plan_markdown="plan",
        tasks=({"id": "T001", "title": "Held task", "instruction": "Held task"},),
        acceptance_criteria=("ok",),
    )
    control.approve_goal(goal.id, expected_revision=1)
    task = store.create_task(
        title="Held task",
        repository="dddd2024/Nerelan",
        executor_kind="opencode",
        binding_ref="coding-free",
        permission_profile="AUTONOMOUS_WINDOW",
        policy_ref=window.policy_id,
    )
    control.link_goal_task(goal.id, goal_revision=1, plan_task_id="T001", task_id=task.id, dependencies=(), seq=0)
    control.mark_goal_running(goal.id, revision=1, window_id=window.id)
    allow_quota = [False]
    executed: list[str] = []

    def prepare(item):
        if not allow_quota[0]:
            raise TaskStoreError("QUOTA_WAIT:quota_capacity")
        return None

    coordinator = UnattendedCoordinator(
        store=store,
        control_store=control,
        autonomy=autonomy,
        router=ExecutorRouter(),
        workspace_root=tmp_path / "workspaces",
        quota_preparer=prepare,
        task_executor=lambda tid: executed.append(tid) or _ready_fixture(store, tid),
    )
    try:
        assert coordinator.tick() == 0
        assert coordinator.status()["last_error"] == ""
        count_after_first = store._conn.execute(
            "SELECT COUNT(*) FROM platform_operation_receipts WHERE subject_id=? AND operation_type='policy_evaluation'",
            (task.id,),
        ).fetchone()[0]
        assert count_after_first == 1

        # Repeated QUOTA_WAIT ticks write zero duplicate policy_evaluation receipts.
        assert coordinator.tick() == 0
        assert coordinator.tick() == 0
        assert coordinator.status()["last_error"] == ""
        count_while_held = store._conn.execute(
            "SELECT COUNT(*) FROM platform_operation_receipts WHERE subject_id=? AND operation_type='policy_evaluation'",
            (task.id,),
        ).fetchone()[0]
        assert count_while_held == 1

        # Once quota clears, authorize runs right before claim_task and dispatches.
        allow_quota[0] = True
        assert coordinator.tick() == 1
        assert executed == [task.id]
        count_after_clear = store._conn.execute(
            "SELECT COUNT(*) FROM platform_operation_receipts WHERE subject_id=? AND operation_type='policy_evaluation'",
            (task.id,),
        ).fetchone()[0]
        assert count_after_clear == 2
    finally:
        store._conn.close()


def test_dated_quota_hold_is_not_rechecked_every_tick(tmp_path, monkeypatch) -> None:
    store = TaskStore(tmp_path / "tasks.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    now = datetime.now(timezone.utc)
    window = autonomy.activate(
        {
            "policy_id": "quota-wait-receipt-test",
            "policy_revision": 1,
            "owner_identity": "owner@example",
            "starts_at": (now - timedelta(seconds=5)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(),
            "repositories": ["dddd2024/Nerelan"],
            "max_tasks": 4,
            "max_concurrent_tasks": 1,
            "max_retries": 1,
            "capabilities": ["execute_task"],
            "confirmation": "ACTIVATE",
        }
    )
    goal = control.create_goal(
        title="Held goal",
        objective="Held goal",
        repository="dddd2024/Nerelan",
        idempotency_key="quota-wait-receipt-goal",
        executor_kind="opencode",
        orchestration_mode="single",
        binding_ref="coding-free",
    )
    control.save_goal_plan(
        goal.id,
        expected_revision=1,
        spec_markdown="spec",
        plan_markdown="plan",
        tasks=({"id": "T001", "title": "Held task", "instruction": "Held task"},),
        acceptance_criteria=("ok",),
    )
    control.approve_goal(goal.id, expected_revision=1)
    task = store.create_task(
        title="Held task",
        repository="dddd2024/Nerelan",
        executor_kind="opencode",
        binding_ref="coding-free",
        permission_profile="AUTONOMOUS_WINDOW",
        policy_ref=window.policy_id,
    )
    control.link_goal_task(goal.id, goal_revision=1, plan_task_id="T001", task_id=task.id, dependencies=(), seq=0)
    control.mark_goal_running(goal.id, revision=1, window_id=window.id)
    import reverse_agent.platform_v1.unattended_coordinator as coordinator_module
    clock = [1_800_000_000.0]
    monkeypatch.setattr(coordinator_module.time, "time", lambda: clock[0])
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: clock[0])
    until = "2028-01-15T08:00:00Z"  # far beyond the recheck interval
    prepared: list[str] = []

    reset_during_preparation = [False]

    def prepare(item):
        prepared.append(item.id)
        if reset_during_preparation[0]:
            reset_during_preparation[0] = False
            coordinator.request_reevaluation()  # a reset observed while this preparation runs
        raise TaskStoreError("QUOTA_WAIT:" + until)

    coordinator = UnattendedCoordinator(
        store=store,
        control_store=control,
        autonomy=autonomy,
        router=ExecutorRouter(),
        workspace_root=tmp_path / "workspaces",
        quota_preparer=prepare,
        task_executor=lambda tid: _ready_fixture(store, tid),
    )

    def receipts():
        return store._conn.execute(
            "SELECT COUNT(*) FROM platform_operation_receipts WHERE subject_id=? AND operation_type='policy_evaluation'",
            (task.id,),
        ).fetchone()[0]

    try:
        assert coordinator.tick() == 0
        assert (len(prepared), receipts()) == (1, 1)
        # Within the recheck interval: no quota read, no receipt, no claim.
        for _ in range(5):
            clock[0] += 30
            assert coordinator.tick() == 0
        assert (len(prepared), receipts()) == (1, 1)
        assert coordinator.status()["last_error"] == ""
        # After the interval the hold is checked again (a reset may come early).
        clock[0] += coordinator_module.QUOTA_HOLD_RECHECK_SECONDS
        assert coordinator.tick() == 0
        assert len(prepared) == 2
        # An observed reset ends every dated hold at once.
        coordinator.request_reevaluation()
        assert coordinator.tick() == 0
        assert len(prepared) == 3
        # A reroute to another binding invalidates the hold it was measured for.
        store._conn.execute("UPDATE tasks SET binding_ref = 'coding-other' WHERE id = ?", (task.id,))
        store._conn.commit()
        assert coordinator.tick() == 0
        assert len(prepared) == 4
        clock[0] += 30
        assert coordinator.tick() == 0
        assert len(prepared) == 4  # held again under the new identity
        # A hold installed by a preparation that overlapped a reset is not trusted.
        coordinator.request_reevaluation()
        reset_during_preparation[0] = True
        assert coordinator.tick() == 0
        assert len(prepared) == 5
        assert coordinator.tick() == 0
        assert len(prepared) == 6
    finally:
        store._conn.close()


def test_quota_hold_until_reads_only_future_timestamps() -> None:
    from reverse_agent.platform_v1.unattended_coordinator import _quota_hold_until
    now = 1_800_000_000.0
    assert _quota_hold_until("QUOTA_WAIT:2028-01-15T08:00:00Z", now) is not None
    assert _quota_hold_until("QUOTA_WAIT:2020-01-01T00:00:00Z", now) is None
    assert _quota_hold_until("QUOTA_WAIT:quota_capacity", now) is None
    assert _quota_hold_until("QUOTA_WAIT:unknown_reset", now) is None
    assert _quota_hold_until("window_wip_limit_reached", now) is None


def test_upgrade_retry_sweep_runs_once_per_window_and_host_version(tmp_path, monkeypatch) -> None:
    import reverse_agent.platform_v1.unattended_coordinator as coordinator_module
    clock = [1000.0]
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: clock[0])
    store = TaskStore(tmp_path / "tasks.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "upgrade-sweep-test", "policy_revision": 1, "owner_identity": "owner@example",
        "starts_at": (now - timedelta(seconds=5)).isoformat(), "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/Nerelan"], "max_tasks": 4, "max_concurrent_tasks": 1, "max_retries": 1,
        "capabilities": ["execute_task"], "confirmation": "ACTIVATE"})
    calls: list[str] = []

    class Goals:
        finished = [True]
        fail = [False]

        def retry_after_upgrade(self, window_id, *, host_version, authorize, limit):
            calls.append(host_version)
            if self.fail[0]:
                self.fail[0] = False
                raise RuntimeError("storage fault")
            return [{"from_task_id": "task-old"}], self.finished[0]

        def stop_if_source_closed(self, goal_id):
            return False
    goals = Goals()

    def coordinator(version, authority=None):
        return UnattendedCoordinator(store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
                                     workspace_root=tmp_path / "workspaces", goals=goals,
                                     execution_authority_sha=version if authority is None else authority,
                                     host_code_version=version)

    def receipts(version):
        return store._conn.execute("SELECT COUNT(*) FROM platform_operation_receipts WHERE subject_id = ?",
                                   (f"upgrade_retry_sweep:{version}",)).fetchone()[0]
    try:
        first = coordinator("sha-new")
        first._upgrade_retry_sweep(window)
        first._upgrade_retry_sweep(window)
        assert calls == ["sha-new"] and receipts("sha-new") == 1
        # A plain restart on the same code: no second sweep. New code: one more.
        coordinator("sha-new")._upgrade_retry_sweep(window)
        coordinator("sha-newer")._upgrade_retry_sweep(window)
        assert calls == ["sha-new", "sha-newer"]
        # No host code identity, an explicit different authority, or an empty
        # authority: runs cannot prove which code they ran on, so no sweep.
        coordinator("", authority="target-head")._upgrade_retry_sweep(window)
        coordinator("sha-x", authority="explicit-authority")._upgrade_retry_sweep(window)
        coordinator("sha-y", authority="")._upgrade_retry_sweep(window)
        assert calls == ["sha-new", "sha-newer"]
        # Unfinished (full batch or a refusal that may clear): no receipt, retried
        # after the recheck interval, not on every tick.
        goals.finished[0] = False
        busy = coordinator("sha-third")
        busy._upgrade_retry_sweep(window)
        busy._upgrade_retry_sweep(window)
        assert calls[-1:] == ["sha-third"] and calls.count("sha-third") == 1 and receipts("sha-third") == 0
        clock[0] += coordinator_module.QUOTA_HOLD_RECHECK_SECONDS
        goals.finished[0] = True
        busy._upgrade_retry_sweep(window)
        assert calls.count("sha-third") == 2 and receipts("sha-third") == 1
        # A storage fault: unfinished, retried later.
        goals.fail[0] = True
        failing = coordinator("sha-fourth")
        failing._upgrade_retry_sweep(window)
        assert failing.status()["last_error"].startswith("upgrade_retry_sweep_failed")
        assert receipts("sha-fourth") == 0
        clock[0] += coordinator_module.QUOTA_HOLD_RECHECK_SECONDS
        failing._upgrade_retry_sweep(window)
        assert calls.count("sha-fourth") == 2 and receipts("sha-fourth") == 1
    finally:
        store._conn.close()


def test_repeated_deferrals_and_undated_quota_wait_avoid_policy_receipt_storms(tmp_path, monkeypatch):
    store = TaskStore(tmp_path / "defer.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "defer-policy", "policy_revision": 1, "owner_identity": "owner@example",
        "starts_at": (now - timedelta(seconds=5)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/Nerelan"], "max_tasks": 4, "max_concurrent_tasks": 1,
        "max_retries": 1, "capabilities": ["execute_task"], "confirmation": "ACTIVATE",
    })
    goal = control.create_goal(title="Deferred", objective="Avoid receipt storms",
                               repository="dddd2024/Nerelan", idempotency_key="defer-goal")
    task = store.create_task(title="Deferred task", repository="dddd2024/Nerelan")
    control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, goal.id))
    control._conn.execute(
        "INSERT INTO platform_goal_task_links (goal_id, goal_revision, plan_task_id, task_id, dependencies_json, seq) "
        "VALUES (?, 1, 'T1', ?, '[]', 0)",
        (goal.id, task.id),
    )
    control._conn.commit()
    try:
        # Generic repeated TaskStoreError deferrals record at most 1 allowed receipt until cleared.
        preparer_mode = ["fail"]
        executed = []

        def preparer(_task):
            if preparer_mode[0] == "fail":
                raise TaskStoreError("temporary_routing_unavailable")
            return None

        coordinator = UnattendedCoordinator(
            store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
            workspace_root=tmp_path / "ws", quota_preparer=preparer,
            task_executor=lambda tid: executed.append(tid) or SimpleNamespace(failure_classification=""),
        )
        for _ in range(5):
            assert coordinator.tick() == 0
        receipts = lambda decision: store._conn.execute(
            "SELECT COUNT(*) FROM platform_operation_receipts "
            "WHERE operation_type='policy_evaluation' AND subject_id=? AND decision=?",
            (task.id, decision),
        ).fetchone()[0]
        assert receipts("allowed") == 1

        # Once transient error clears, fresh allowed receipt is recorded right before claim & execution.
        preparer_mode[0] = "ok"
        assert coordinator.tick() == 1
        assert executed == [task.id]
        assert receipts("allowed") == 2
    finally:
        store._conn.close()


def test_start_defers_closed_source_reconciliation_off_startup_thread(tmp_path):
    import threading

    store = TaskStore(tmp_path / "startup.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    caller_tid = threading.get_ident()
    observed_threads = []
    called = threading.Event()

    class StubGoals:
        def reconcile_closed_source_goals(self, *, stop_event=None):
            observed_threads.append((threading.get_ident(), stop_event))
            called.set()
            return []

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
        workspace_root=tmp_path / "ws", goals=StubGoals(), poll_interval=0.05,
    )
    try:
        coordinator.start()
        assert called.wait(timeout=2.0)
        assert observed_threads
        assert all(tid != caller_tid for tid, _ in observed_threads)
        assert all(ev is coordinator._stop for _, ev in observed_threads)
    finally:
        coordinator.stop()
        store._conn.close()


def test_zero_dispatch_interrupted_resume_skips_quota_gate(tmp_path):
    """POST_REVIEWER and authority-mismatch INTERRUPTED resumes make zero model
    calls and must not be stranded by an unavailable quota probe, while
    PRE_PLANNER on the same authority SHA still enforces quota admission."""
    import json
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    store = TaskStore(tmp_path / "zero_dispatch.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "zero-dispatch-policy",
        "policy_revision": 1,
        "owner_identity": "owner@example",
        "starts_at": (now - timedelta(seconds=5)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/Nerelan"],
        "max_tasks": 6,
        "max_concurrent_tasks": 3,
        "max_retries": 3,
        "capabilities": ["execute_task", "resume_task", "validate_task"],
        "confirmation": "ACTIVATE",
    })
    goal = control.create_goal(
        title="Zero-dispatch resume", objective="Do not strand POST_REVIEWER or redeploy",
        repository="dddd2024/Nerelan", idempotency_key="zero-dispatch-goal",
    )
    control._conn.execute(
        "UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?",
        (window.id, goal.id),
    )

    def _add_interrupted(plan_id: str, checkpoint: str, auth_sha: str) -> str:
        t = store.create_task(title=f"Task {plan_id}", repository="dddd2024/Nerelan")
        control._conn.execute(
            "UPDATE tasks SET status='INTERRUPTED', binding_ref='claude-sonnet' WHERE id=?",
            (t.id,),
        )
        control._conn.execute(
            "INSERT INTO platform_goal_task_links (goal_id, goal_revision, plan_task_id, task_id, dependencies_json, seq) "
            "VALUES (?, 1, ?, ?, '[]', 0)",
            (goal.id, plan_id, t.id),
        )
        control._conn.execute(
            "INSERT INTO durable_runs (run_id, task_id, execution_id, execution_authority_sha, planning_sha, "
            "repository_base_sha, worktree_path, worktree_head_sha, current_role, accepted_checkpoint, "
            "recovery_classification, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'base', '', '', 'verifier', ?, 'orphan_stale_lease', ?, ?)",
            (f"run-{plan_id}", t.id, f"exec-{plan_id}", auth_sha, auth_sha, checkpoint,
             now.isoformat(), now.isoformat()),
        )
        # Seed stale/UNKNOWN quota admission & observation rows that would otherwise block claim_task.
        unknown_ev = json.dumps({
            "account_ref": "acc-claude", "state": "UNKNOWN", "observed_at": None,
            "windows": [], "fresh": False, "eligible": False, "uncertain": True,
            "eligibility_reason": "refresh_required",
        })
        need = json.dumps({"account_ref": "acc-claude", "windows": {"five_hour": {"median": 10.0, "p80": 20.0}}})
        control._conn.execute(
            "INSERT OR REPLACE INTO platform_quota_observations (account_ref, observed_at, evidence_json) VALUES (?, ?, ?)",
            ("acc-claude", now.isoformat(), unknown_ev),
        )
        control._conn.execute(
            "INSERT OR REPLACE INTO platform_quota_admissions "
            "(task_id, binding_ref, account_ref, evidence_json, need_json, small_task, safety_buffer, verdict_json) "
            "VALUES (?, 'claude-sonnet', 'acc-claude', ?, ?, 0, 10.0, '{}')",
            (t.id, unknown_ev, need),
        )
        control._conn.commit()
        return t.id

    t_post_rev = _add_interrupted("post_rev", "POST_REVIEWER", "sha-current")
    t_redeploy = _add_interrupted("redeploy", "PRE_PLANNER", "sha-old")
    t_needs_llm = _add_interrupted("needs_llm", "PRE_PLANNER", "sha-current")

    preparer_calls: list[str] = []
    executed: list[str] = []

    def failing_preparer(task):
        preparer_calls.append(task.id)
        raise TaskStoreError("QUOTA_WAIT:refresh_required")

    coordinator = UnattendedCoordinator(
        store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
        workspace_root=tmp_path / "ws",
        execution_authority_sha="sha-current", planning_sha="sha-current",
        quota_preparer=failing_preparer,
        task_executor=lambda tid: executed.append(tid) or SimpleNamespace(failure_classification=""),
    )
    try:
        assert coordinator.tick() == 2
        assert set(executed) == {t_post_rev, t_redeploy}
        assert preparer_calls == [t_needs_llm]
    finally:
        store._conn.close()


def _make_async_review_fixture(tmp_path):
    from reverse_agent.platform_v1 import artifact_handoff as artifacts, model_review
    from reverse_agent.platform_v1.control_store import OWNER_LANDING_CAPABILITY, OWNER_WINDOW_CAPABILITIES
    from reverse_agent.platform_v1.landing_loop import LandingLoopController

    store = TaskStore(str(tmp_path / "async_review.sqlite3"))
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    now = datetime.now(timezone.utc)
    repository = "example/github-repo"
    window = autonomy.activate({
        "policy_id": "async-review-policy",
        "policy_revision": 1,
        "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=5)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": [repository],
        "capabilities": sorted(OWNER_WINDOW_CAPABILITIES | {OWNER_LANDING_CAPABILITY}),
        "max_concurrent_tasks": 3,
        "max_tasks": 10,
        "max_retries": 2,
        "confirmation": "ACTIVATE",
    })

    class FakeGitHub:
        def __init__(self):
            self.comments = []
            self.ticked_heads = []
            self.closed = set()
            self.merges = []

        def observe_pr(self, state):
            self.ticked_heads.append((state["identity"], state["head_sha"]))
            return {
                "repository": state["repository"],
                "base_branch": "main",
                "head_sha": state["head_sha"],
                "main_sha": "m" * 40,
                "state": "OPEN",
                "draft": True,
                "behind": False,
                "merged": False,
                "changed_paths": ["app.py"],
                "conflicting": False,
                "body": "",
            }

        def observe_checks(self, state):
            return {"checks": {
                name: {"head_sha": state["head_sha"], "status": "completed", "conclusion": "success", "fresh": True}
                for name in ("baseline", "state-gate", "landing-state-gate")
            }}

        def invoke_verdict(self, state, op):
            return {"passed": bool(self.comments), "reason": "accepted" if self.comments else "review_required"}

        def observe_main(self, state, sha):
            return {"held": False, "rerun": []}

        def post_review_comment(self, state, claim_id, body):
            self.comments.append({"identity": state["identity"], "claim_id": claim_id, "body": body})

        def reconcile_review_comment(self, state, claim_id):
            return {"identity": state["identity"], "claim_id": claim_id, "operation": "review_comment", "outcome": "SUCCEEDED"}

        def reconcile_operation(self, state, op, claim_id):
            return {"identity": state["identity"], "claim_id": claim_id, "operation": op, "outcome": "SUCCEEDED"}

        def observe_issue(self, repository, number):
            return {"state": "OPEN"}

        def ready_target_current(self, state):
            return True

        def mark_ready(self, state, claim_id):
            pass

        def merge_head_matched(self, state, claim_id):
            self.merges.append(state["identity"])

        def update_branch(self, state, claim_id):
            raise AssertionError("update_branch must not run while review is in flight")

    github = FakeGitHub()
    goals = GoalService(
        store=store, control_store=control,
        roster_resolver=lambda role: ("opencode", f"standin-{role}"),
    )
    landing = LandingLoopController(control_store=control, github=github, autonomy=autonomy, goals=goals)

    def bind_review_contract(goal_id: str, rev_task_id: str, base_commit: str) -> None:
        g = control.get_goal(goal_id)
        doc = {
            "version": 2,
            "task_id": rev_task_id,
            "repository": repository,
            "goal_id": g.id,
            "goal_revision": g.revision,
            "goal_artifact_digest": g.artifact_digest,
            "plan_task_id": "rev",
            "base_commit": base_commit,
            "artifact_input": {"plan_task_id": "impl"},
            "export_required": False,
            "capability": "validate_task",
            "kind": "review",
            "agent_role": "reviewer",
            "validation_mode": "model_review",
        }
        store._bind_artifact_evidence(rev_task_id, category=artifacts.CONTRACT_CATEGORY,
                                      label="approved_goal_artifact", document=doc)

    return store, control, autonomy, goals, landing, github, window, repository, artifacts, model_review, bind_review_contract


def test_background_slow_review_does_not_block_unrelated_tasks_or_landings(tmp_path, monkeypatch):
    monkeypatch.delenv("REVERSE_AGENT_PROJECT_REGISTRY", raising=False)
    store, control, autonomy, goals, landing, github, window, repository, artifacts, model_review, bind_review_contract = (
        _make_async_review_fixture(tmp_path)
    )
    try:
        # Goal 1: producer READY_FOR_REVIEW + QUEUED validate-only review.
        g1 = goals.create({"objective": "Goal 1", "idempotency_key": "async-g1", "repository": repository})
        goals.plan(g1.id, expected_revision=1, tasks=[
            {"id": "impl", "kind": "code", "title": "Implement", "instruction": "Edit code",
             "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
            {"id": "rev", "kind": "review", "agent_role": "reviewer", "title": "Review",
             "instruction": "Review diff", "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"},
             "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
        ])
        goals.approve(g1.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, g1.id))
        impl1 = store.create_task(title="impl1", repository=repository, executor_kind="codex", binding_ref="author-b")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(impl1.id, st)
        head1 = "a" * 40
        store._bind_artifact_evidence(impl1.id, category=artifacts.ACCEPTED_CATEGORY, label=impl1.execution_id,
                                      document={"commit": head1})
        rev1 = store.create_task(title="rev1", repository=repository, executor_kind="opencode", binding_ref="rev-b")
        control.link_goal_task(g1.id, goal_revision=1, plan_task_id="impl", task_id=impl1.id, dependencies=(), seq=0)
        control.link_goal_task(g1.id, goal_revision=1, plan_task_id="rev", task_id=rev1.id, dependencies=("impl",), seq=1)
        bind_review_contract(g1.id, rev1.id, head1)

        # Goal 2: unrelated runnable task.
        g2 = goals.create({"objective": "Goal 2", "idempotency_key": "async-g2", "repository": repository})
        goals.plan(g2.id, expected_revision=1, tasks=[
            {"id": "work", "kind": "code", "title": "Work", "instruction": "Do work"}
        ])
        goals.approve(g2.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, g2.id))
        impl2 = store.create_task(title="impl2", repository=repository, executor_kind="codex", binding_ref="author-b")
        control.link_goal_task(g2.id, goal_revision=1, plan_task_id="work", task_id=impl2.id, dependencies=(), seq=0)

        # Goal 3: unrelated landing already has review_comment SUCCEEDED and is ready to tick.
        g3 = goals.create({"objective": "Goal 3", "idempotency_key": "async-g3", "repository": repository})
        goals.plan(g3.id, expected_revision=1, tasks=[
            {"id": "work", "kind": "code", "title": "Work", "instruction": "Do work"}
        ])
        goals.approve(g3.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, g3.id))
        impl3 = store.create_task(title="impl3", repository=repository, executor_kind="codex", binding_ref="author-b")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(impl3.id, st)
        control.link_goal_task(g3.id, goal_revision=1, plan_task_id="work", task_id=impl3.id, dependencies=(), seq=0)
        l3 = control.ensure_landing(repository=repository, goal_id=g3.id, pr_number=303, head_sha="b" * 40, review_round=1)
        control.schedule_landing(l3["identity"], expected_phase=l3["phase"], phase="WAITING")
        c3 = control.claim_landing_operation(l3["identity"], "review_comment", window_id=window.id)
        control.record_landing_outcome(l3["identity"], "review_comment", c3, outcome="SUCCEEDED", evidence={"ok": True})
        store._conn.commit()

        monkeypatch.setattr(artifacts, "bind_consumer_input", lambda _s, tid, **_kw: {
            "goal_id": g1.id, "base_commit": head1, "producer": {"task_id": impl1.id, "commit": head1}
        })
        monkeypatch.setattr(model_review, "verified_evidence", lambda _s, t, _r, **_kw: {
            "head": head1, "result": json.loads(next(r["detail"] for r in t.evidence_refs if r["category"] == model_review.CATEGORY))["result"]
        })

        publish_calls = []
        publication = SimpleNamespace(
            publish_artifact=lambda tid, **kw: publish_calls.append(tid) or SimpleNamespace(commit_sha=head1, pr_number=101)
        )

        review_started = threading.Event()
        allow_review_finish = threading.Event()
        other_finished = threading.Event()
        executed = []

        def execute_task(task_id):
            executed.append(task_id)
            if task_id == rev1.id:
                review_started.set()
                assert allow_review_finish.wait(timeout=5.0)
                run = store._acquire_durable_lease(
                    task_id=task_id, execution_id=store.get_task(task_id).execution_id,
                    lease_owner="test-owner", execution_authority_sha="auth",
                    planning_sha="auth", repository_base_sha=head1)
                ev = {"version": 1, "evidence_kind": "model_review", "run_id": run.run_id,
                      "execution_id": store.get_task(task_id).execution_id, "lease_epoch": 1,
                      "input_digest": "d", "head": head1, "tree": "t", "base": head1,
                      "workspace_identity": {"head": head1, "tree": "t", "clean": True},
                      "binding_ref": "rev-b", "selected_model": "m-rev", "binding_identity": "bi",
                      "actual_models": ["m-rev"], "authors": ["author"],
                      "request_digest": "rd", "request_id": "req-1", "response": '{"verdict":"ACCEPT","findings":[]}',
                      "response_digest": "resp-d", "quota_observations": [],
                      "result": {"verdict": "ACCEPT", "findings": []}}
                store._bind_artifact_evidence(task_id, category=model_review.CATEGORY,
                                              label=store.get_task(task_id).execution_id, document=ev, lease=run)
                for st in ("RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
                    store.transition_to(task_id, st)
                return SimpleNamespace(success=True, execution_id=store.get_task(task_id).execution_id)
            for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
                store.transition_to(task_id, st)
            other_finished.set()
            return SimpleNamespace(success=True, execution_id=store.get_task(task_id).execution_id)

        coordinator = UnattendedCoordinator(
            store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
            workspace_root=tmp_path / "ws", goals=goals, goal_escalator=goals.escalate_failed_tasks,
            landing_loop=landing, publication=publication, task_executor=execute_task,
        )

        # Tick 1 (background=True): opens Draft PR for g1, ticks g3's landing, claims BOTH rev1 and impl2,
        # and returns immediately without waiting for slow rev1.
        assert coordinator.tick(background=True) == 2
        assert publish_calls == [impl1.id]
        assert review_started.wait(timeout=2.0)
        assert other_finished.wait(timeout=2.0)
        # Wait briefly for impl2's worker thread to finish claim completion while rev1 is still blocked.
        deadline = time.monotonic() + 2.0
        while store.get_task(impl2.id).status != "READY_FOR_REVIEW" and time.monotonic() < deadline:
            time.sleep(0.02)
        assert store.get_task(impl2.id).status == "READY_FOR_REVIEW"
        assert any(ident == l3["identity"] for ident, _ in github.ticked_heads)
        assert not any(head == head1 for _, head in github.ticked_heads)

        # Tick 2 while rev1 is STILL blocked: no duplicate publication and no duplicate review execution.
        assert coordinator.tick(background=True) == 0
        assert publish_calls == [impl1.id]
        assert executed.count(rev1.id) == 1
        assert not any(head == head1 for _, head in github.ticked_heads)

        # Unblock slow review and wait for its background worker to complete.
        allow_review_finish.set()
        deadline = time.monotonic() + 3.0
        while (store.get_task(rev1.id).status != "READY_FOR_REVIEW"
               or coordinator.status()["inflight_task_count"] > 0) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert store.get_task(rev1.id).status == "READY_FOR_REVIEW"

        # Tick 3: resumes parked/waiting landing, posts Nerelan-Review comment once, and advances g1 landing.
        coordinator.tick(background=True)
        assert publish_calls == [impl1.id]
        assert len(github.comments) == 1
        assert f"Nerelan-Review: ACCEPT {head1}" in github.comments[0]["body"]
        assert any(head == head1 for _, head in github.ticked_heads)
    finally:
        store._conn.close()


def test_background_review_rate_limit_retries_and_posts_verdict(tmp_path, monkeypatch):
    monkeypatch.delenv("REVERSE_AGENT_PROJECT_REGISTRY", raising=False)
    store, control, autonomy, goals, landing, github, window, repository, artifacts, model_review, bind_review_contract = (
        _make_async_review_fixture(tmp_path)
    )
    try:
        g1 = goals.create({"objective": "Goal retry", "idempotency_key": "async-retry", "repository": repository,
                           "orchestration_mode": "agent_team"})
        goals.plan(g1.id, expected_revision=1, tasks=[
            {"id": "impl", "kind": "code", "title": "Implement", "instruction": "Edit code",
             "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
            {"id": "rev", "kind": "review", "agent_role": "reviewer", "title": "Review",
             "instruction": "Review diff", "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"},
             "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
        ])
        goals.approve(g1.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, g1.id))
        impl1 = store.create_task(title="impl1", repository=repository, executor_kind="codex", binding_ref="author-b")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(impl1.id, st)
        head1 = "c" * 40
        store._bind_artifact_evidence(impl1.id, category=artifacts.ACCEPTED_CATEGORY, label=impl1.execution_id,
                                      document={"commit": head1})
        rev1 = store.create_task(title="rev1", repository=repository, executor_kind="opencode", binding_ref="rev-b")
        control.link_goal_task(g1.id, goal_revision=1, plan_task_id="impl", task_id=impl1.id, dependencies=(), seq=0)
        control.link_goal_task(g1.id, goal_revision=1, plan_task_id="rev", task_id=rev1.id, dependencies=("impl",), seq=1)
        bind_review_contract(g1.id, rev1.id, head1)
        store._conn.commit()

        monkeypatch.setattr(artifacts, "bind_consumer_input", lambda _s, tid, **_kw: {
            "goal_id": g1.id, "base_commit": head1, "producer": {"task_id": impl1.id, "commit": head1}
        })
        monkeypatch.setattr(model_review, "verified_evidence", lambda _s, t, _r, **_kw: {
            "head": head1, "result": json.loads(next(r["detail"] for r in t.evidence_refs if r["category"] == model_review.CATEGORY))["result"]
        })

        publication = SimpleNamespace(
            publish_artifact=lambda tid, **kw: SimpleNamespace(commit_sha=head1, pr_number=102)
        )

        def execute_task(task_id):
            t = store.get_task(task_id)
            if task_id == rev1.id:
                for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
                    store.transition_to(task_id, st)
                store._conn.execute(
                    "UPDATE tasks SET failure_classification='api_error_429', failure_detail='api_error_429' WHERE id=?",
                    (task_id,),
                )
                store._conn.commit()
                return SimpleNamespace(success=False, execution_id=t.execution_id, failure_classification="api_error_429")
            run = store._acquire_durable_lease(
                task_id=task_id, execution_id=t.execution_id, lease_owner="test-owner",
                execution_authority_sha="auth", planning_sha="auth", repository_base_sha=head1)
            ev = {"version": 1, "evidence_kind": "model_review", "run_id": run.run_id,
                  "execution_id": t.execution_id, "lease_epoch": 1,
                  "input_digest": "d", "head": head1, "tree": "t", "base": head1,
                  "workspace_identity": {"head": head1, "tree": "t", "clean": True},
                  "binding_ref": t.binding_ref, "selected_model": "m-rev2", "binding_identity": "bi2",
                  "actual_models": ["m-rev2"], "authors": ["author"],
                  "request_digest": "rd2", "request_id": "req-2", "response": '{"verdict":"ACCEPT","findings":[]}',
                  "response_digest": "resp-d2", "quota_observations": [],
                  "result": {"verdict": "ACCEPT", "findings": []}}
            store._bind_artifact_evidence(task_id, category=model_review.CATEGORY, label=t.execution_id, document=ev, lease=run)
            for st in ("RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
                store.transition_to(task_id, st)
            return SimpleNamespace(success=True, execution_id=t.execution_id)

        coordinator = UnattendedCoordinator(
            store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
            workspace_root=tmp_path / "ws", goals=goals, goal_escalator=goals.escalate_failed_tasks,
            landing_loop=landing, publication=publication, task_executor=execute_task,
        )

        # Tick 1 launches rev1 -> fails api_error_429 -> goal_escalator creates rev2 on standin-reviewer.
        assert coordinator.tick(background=True) == 1
        deadline = time.monotonic() + 3.0
        while (len(control.list_task_escalations(g1.id)) == 0
               or coordinator.status()["inflight_task_count"] > 0) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert store.get_task(rev1.id).status == "FAILED"
        assert store.get_task(rev1.id).failure_classification == "api_error_429"
        esc = control.list_task_escalations(g1.id)
        assert len(esc) == 1
        rev2_id = esc[0]["to_task_id"]
        assert store.get_task(rev2_id).binding_ref == "standin-reviewer"
        assert store.get_task(rev2_id).evidence_refs  # GoalService carries ArtifactContract onto escalated task

        # Tick 2 runs rev2 in background -> succeeds with ACCEPT.
        assert coordinator.tick(background=True) == 1
        deadline = time.monotonic() + 3.0
        while (store.get_task(rev2_id).status != "READY_FOR_REVIEW"
               or coordinator.status()["inflight_task_count"] > 0) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert store.get_task(rev2_id).status == "READY_FOR_REVIEW"

        # Tick 3 posts Nerelan-Review using rev2's retained evidence.
        coordinator.tick(background=True)
        assert len(github.comments) == 1
        assert f"Nerelan-Review: ACCEPT {head1}" in github.comments[0]["body"]
    finally:
        store._conn.close()


def test_background_review_blocked_parks_waiting_landing(tmp_path, monkeypatch):
    monkeypatch.delenv("REVERSE_AGENT_PROJECT_REGISTRY", raising=False)
    store, control, autonomy, goals, landing, github, window, repository, artifacts, _, bind_review_contract = (
        _make_async_review_fixture(tmp_path)
    )
    try:
        g1 = goals.create({"objective": "Goal blocked", "idempotency_key": "async-blk", "repository": repository})
        goals.plan(g1.id, expected_revision=1, tasks=[
            {"id": "impl", "kind": "code", "title": "Implement", "instruction": "Edit code",
             "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
            {"id": "rev", "kind": "review", "agent_role": "reviewer", "title": "Review",
             "instruction": "Review diff", "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"},
             "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
        ])
        goals.approve(g1.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, g1.id))
        impl1 = store.create_task(title="impl1", repository=repository, executor_kind="codex", binding_ref="author-b")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(impl1.id, st)
        head1 = "e" * 40
        store._bind_artifact_evidence(impl1.id, category=artifacts.ACCEPTED_CATEGORY, label=impl1.execution_id,
                                      document={"commit": head1})
        rev1 = store.create_task(title="rev1", repository=repository, executor_kind="opencode", binding_ref="rev-b")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "BLOCKED"):
            store.transition_to(rev1.id, st)
        store._conn.execute(
            "UPDATE tasks SET failure_classification='model_review_completion_unknown' WHERE id=?", (rev1.id,)
        )
        control.link_goal_task(g1.id, goal_revision=1, plan_task_id="impl", task_id=impl1.id, dependencies=(), seq=0)
        control.link_goal_task(g1.id, goal_revision=1, plan_task_id="rev", task_id=rev1.id, dependencies=("impl",), seq=1)
        bind_review_contract(g1.id, rev1.id, head1)
        l1 = control.ensure_landing(repository=repository, goal_id=g1.id, pr_number=103, head_sha=head1, review_round=1)
        control.schedule_landing(l1["identity"], expected_phase=l1["phase"], phase="WAITING")
        store._conn.commit()

        coordinator = UnattendedCoordinator(
            store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
            workspace_root=tmp_path / "ws", goals=goals, landing_loop=landing, publication=object(),
        )
        assert coordinator.tick(background=True) == 0
        assert control.get_landing(l1["identity"])["phase"] == "BLOCKED"
        assert github.ticked_heads == []
        parked_events = [e for e in store.get_events(rev1.id) if e.title == "Landing review parked"]
        assert len(parked_events) == 1
        assert parked_events[0].metadata["reason"] == "model_review_completion_unknown"
    finally:
        store._conn.close()


def test_background_review_denied_without_validate_task_capability(tmp_path, monkeypatch):
    monkeypatch.delenv("REVERSE_AGENT_PROJECT_REGISTRY", raising=False)
    store, control, autonomy, goals, landing, github, window, repository, artifacts, _, bind_review_contract = (
        _make_async_review_fixture(tmp_path)
    )
    try:
        store._conn.execute(
            "UPDATE platform_autonomous_windows SET capabilities_json=? WHERE id=?",
            (json.dumps(["execute_task", "open_draft_pr"]), window.id),
        )
        g1 = goals.create({"objective": "Goal denied", "idempotency_key": "async-denied", "repository": repository})
        goals.plan(g1.id, expected_revision=1, tasks=[
            {"id": "impl", "kind": "code", "title": "Implement", "instruction": "Edit code",
             "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
            {"id": "rev", "kind": "review", "agent_role": "reviewer", "title": "Review",
             "instruction": "Review diff", "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"},
             "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
        ])
        goals.approve(g1.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, g1.id))
        impl1 = store.create_task(title="impl1", repository=repository, executor_kind="codex", binding_ref="author-b")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(impl1.id, st)
        head1 = "f" * 40
        store._bind_artifact_evidence(impl1.id, category=artifacts.ACCEPTED_CATEGORY, label=impl1.execution_id,
                                      document={"commit": head1})
        rev1 = store.create_task(title="rev1", repository=repository, executor_kind="opencode", binding_ref="rev-b")
        control.link_goal_task(g1.id, goal_revision=1, plan_task_id="impl", task_id=impl1.id, dependencies=(), seq=0)
        control.link_goal_task(g1.id, goal_revision=1, plan_task_id="rev", task_id=rev1.id, dependencies=("impl",), seq=1)
        bind_review_contract(g1.id, rev1.id, head1)
        store._conn.commit()

        executed = []
        publication = SimpleNamespace(
            publish_artifact=lambda tid, **kw: SimpleNamespace(commit_sha=head1, pr_number=104)
        )
        coordinator = UnattendedCoordinator(
            store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
            workspace_root=tmp_path / "ws", goals=goals, landing_loop=landing, publication=publication,
            task_executor=lambda tid: executed.append(tid),
        )
        assert coordinator.tick(background=True) == 0
        assert executed == []
        assert store.get_task(rev1.id).status == "QUEUED"
        assert control.landing_progress(g1.id)["phase"] == "BLOCKED"
        parked_events = [e for e in store.get_events(rev1.id) if e.title == "Landing review parked"]
        assert len(parked_events) == 1
        assert parked_events[0].metadata["reason"] == "review_denied_by_window"
    finally:
        store._conn.close()


def test_background_retained_review_waits_for_review_comment_before_update_branch(tmp_path, monkeypatch):
    monkeypatch.delenv("REVERSE_AGENT_PROJECT_REGISTRY", raising=False)
    store, control, autonomy, goals, landing, github, window, repository, artifacts, model_review, bind_review_contract = (
        _make_async_review_fixture(tmp_path)
    )
    try:
        def setup_ready_goal(idx: int, head_sha: str, pr_number: int):
            g = goals.create({"objective": f"Goal {idx}", "idempotency_key": f"async-ret-{idx}", "repository": repository})
            goals.plan(g.id, expected_revision=1, tasks=[
                {"id": "impl", "kind": "code", "title": "Implement", "instruction": "Edit code",
                 "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
                {"id": "rev", "kind": "review", "agent_role": "reviewer", "title": "Review",
                 "instruction": "Review diff", "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"},
                 "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
            ])
            goals.approve(g.id, expected_revision=1)
            control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, g.id))
            impl = store.create_task(title=f"impl{idx}", repository=repository, executor_kind="codex", binding_ref="author-b")
            for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
                store.transition_to(impl.id, st)
            store._bind_artifact_evidence(impl.id, category=artifacts.ACCEPTED_CATEGORY, label=impl.execution_id,
                                          document={"commit": head_sha})
            rev = store.create_task(title=f"rev{idx}", repository=repository, executor_kind="opencode", binding_ref="rev-b")
            control.link_goal_task(g.id, goal_revision=1, plan_task_id="impl", task_id=impl.id, dependencies=(), seq=0)
            control.link_goal_task(g.id, goal_revision=1, plan_task_id="rev", task_id=rev.id, dependencies=("impl",), seq=1)
            bind_review_contract(g.id, rev.id, head_sha)
            run = store._acquire_durable_lease(
                task_id=rev.id, execution_id=rev.execution_id, lease_owner="test-owner",
                execution_authority_sha="auth", planning_sha="auth", repository_base_sha=head_sha)
            ev = {"version": 1, "evidence_kind": "model_review", "run_id": run.run_id,
                  "execution_id": rev.execution_id, "lease_epoch": 1,
                  "input_digest": f"d-{idx}", "head": head_sha, "tree": "t", "base": head_sha,
                  "workspace_identity": {"head": head_sha, "tree": "t", "clean": True},
                  "binding_ref": "rev-b", "selected_model": "m-rev", "binding_identity": "bi",
                  "actual_models": ["m-rev"], "authors": ["author"],
                  "request_digest": f"rd-{idx}", "request_id": f"req-{idx}",
                  "response": '{"verdict":"ACCEPT","findings":[]}',
                  "response_digest": f"resp-{idx}", "quota_observations": [],
                  "result": {"verdict": "ACCEPT", "findings": []}}
            store._bind_artifact_evidence(rev.id, category=model_review.CATEGORY,
                                          label=rev.execution_id, document=ev, lease=run)
            for st in ("RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
                store.transition_to(rev.id, st)
            ln = control.ensure_landing(repository=repository, goal_id=g.id, pr_number=pr_number,
                                        head_sha=head_sha, review_round=1)
            control.schedule_landing(ln["identity"], expected_phase=ln["phase"], phase="WAITING")
            return g, impl, rev, ln

        head1, head2 = "1" * 40, "2" * 40
        g1, impl1, rev1, l1 = setup_ready_goal(1, head1, 201)
        g2, impl2, rev2, l2 = setup_ready_goal(2, head2, 202)
        store._conn.commit()

        by_rev = {
            rev1.id: {"goal_id": g1.id, "base_commit": head1, "producer": {"task_id": impl1.id, "commit": head1}},
            rev2.id: {"goal_id": g2.id, "base_commit": head2, "producer": {"task_id": impl2.id, "commit": head2}},
        }
        monkeypatch.setattr(artifacts, "bind_consumer_input", lambda _s, tid, **_kw: by_rev[tid])
        monkeypatch.setattr(model_review, "verified_evidence", lambda _s, t, _r, **_kw: {
            "head": by_rev[t.id]["base_commit"],
            "result": json.loads(next(r["detail"] for r in t.evidence_refs if r["category"] == model_review.CATEGORY))["result"],
        })

        orig_observe = github.observe_pr
        updated_heads = []

        def observe_with_behind(state):
            obs = orig_observe(state)
            if state["head_sha"] == head2:
                obs["behind"] = True
            return obs

        github.observe_pr = observe_with_behind
        github.update_branch = lambda state, claim_id: updated_heads.append(state["head_sha"])

        coordinator = UnattendedCoordinator(
            store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
            workspace_root=tmp_path / "ws", goals=goals, landing_loop=landing, publication=object(),
        )

        # Tick 1: one publication posts l1's review_comment; l2 has retained review but NO review_comment yet,
        # so landing_loop.tick must NOT touch l2 or call update_branch before review_comment is posted.
        coordinator.tick(background=True)
        assert len(github.comments) == 1
        assert updated_heads == []
        posted_first = github.comments[0]["identity"]
        other_head = head2 if posted_first == l1["identity"] else head1
        assert not any(head == other_head for _, head in github.ticked_heads)

        # Tick 2: posts the second review_comment; only after review_comment posts can l2's update_branch run.
        coordinator.tick(background=True)
        assert len(github.comments) == 2
        assert control.landing_operation(l2["identity"], "review_comment")["status"] == "SUCCEEDED"
        assert updated_heads == [head2]
    finally:
        store._conn.close()


@pytest.mark.parametrize("status,classification,expected_reason", [
    ("FAILED", "review_not_independent", "review_not_independent"),
    ("CANCELLED", "", "review_cancelled"),
])
def test_background_terminal_failed_or_cancelled_review_parks_waiting_landing(
        tmp_path, monkeypatch, status, classification, expected_reason):
    monkeypatch.delenv("REVERSE_AGENT_PROJECT_REGISTRY", raising=False)
    store, control, autonomy, goals, landing, github, window, repository, artifacts, _, bind_review_contract = (
        _make_async_review_fixture(tmp_path)
    )
    try:
        g1 = goals.create({"objective": "Goal terminal", "idempotency_key": f"async-term-{status}",
                           "repository": repository})
        goals.plan(g1.id, expected_revision=1, tasks=[
            {"id": "impl", "kind": "code", "title": "Implement", "instruction": "Edit code",
             "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
            {"id": "rev", "kind": "review", "agent_role": "reviewer", "title": "Review",
             "instruction": "Review diff", "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"},
             "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
        ])
        goals.approve(g1.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, g1.id))
        impl1 = store.create_task(title="impl1", repository=repository, executor_kind="codex", binding_ref="author-b")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(impl1.id, st)
        head1 = "d" * 40
        store._bind_artifact_evidence(impl1.id, category=artifacts.ACCEPTED_CATEGORY, label=impl1.execution_id,
                                      document={"commit": head1})
        rev1 = store.create_task(title="rev1", repository=repository, executor_kind="opencode", binding_ref="rev-b")
        for st in (("PREPARING_WORKSPACE", "RUNNING", "FAILED") if status == "FAILED" else ("CANCELLED",)):
            store.transition_to(rev1.id, st)
        if classification:
            store._conn.execute("UPDATE tasks SET failure_classification=? WHERE id=?", (classification, rev1.id))
        control.link_goal_task(g1.id, goal_revision=1, plan_task_id="impl", task_id=impl1.id, dependencies=(), seq=0)
        control.link_goal_task(g1.id, goal_revision=1, plan_task_id="rev", task_id=rev1.id, dependencies=("impl",), seq=1)
        bind_review_contract(g1.id, rev1.id, head1)
        l1 = control.ensure_landing(repository=repository, goal_id=g1.id, pr_number=105, head_sha=head1, review_round=1)
        control.schedule_landing(l1["identity"], expected_phase=l1["phase"], phase="WAITING")
        store._conn.commit()

        coordinator = UnattendedCoordinator(
            store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
            workspace_root=tmp_path / "ws", goals=goals, landing_loop=landing, publication=object(),
        )
        assert coordinator.tick(background=True) == 0
        assert control.get_landing(l1["identity"])["phase"] == "BLOCKED"
        assert github.ticked_heads == []
        parked_events = [e for e in store.get_events(rev1.id) if e.title == "Landing review parked"]
        assert len(parked_events) == 1
        assert parked_events[0].metadata["reason"] == expected_reason
    finally:
        store._conn.close()


def test_background_unreasoned_blocked_landing_waits_to_post_reject_before_repair(tmp_path, monkeypatch):
    monkeypatch.delenv("REVERSE_AGENT_PROJECT_REGISTRY", raising=False)
    store, control, autonomy, goals, landing, github, window, repository, artifacts, model_review, bind_review_contract = (
        _make_async_review_fixture(tmp_path)
    )
    try:
        g1 = goals.create({"objective": "Goal unreasoned reject", "idempotency_key": "async-unr-rej",
                           "repository": repository, "orchestration_mode": "agent_team"})
        goals.plan(g1.id, expected_revision=1, tasks=[
            {"id": "impl", "kind": "code", "title": "Implement", "instruction": "Edit code",
             "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
            {"id": "rev", "kind": "review", "agent_role": "reviewer", "title": "Review",
             "instruction": "Review diff", "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"},
             "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
        ])
        goals.approve(g1.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, g1.id))
        impl1 = store.create_task(title="impl1", repository=repository, executor_kind="codex", binding_ref="author-b")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(impl1.id, st)
        head1 = "9" * 40
        g_approved = control.get_goal(g1.id)
        store._bind_artifact_evidence(impl1.id, category=artifacts.CONTRACT_CATEGORY, label="approved_goal_artifact",
                                      document={
                                          "version": 2, "task_id": impl1.id, "repository": repository,
                                          "goal_id": g1.id, "goal_revision": 1,
                                          "goal_artifact_digest": g_approved.artifact_digest,
                                          "plan_task_id": "impl", "base_commit": "0" * 40,
                                          "artifact_input": None, "export_required": True,
                                          "capability": "execute_task", "kind": "code",
                                          "agent_role": "coder", "validation_mode": "functional_checks",
                                      })
        store._bind_artifact_evidence(impl1.id, category=artifacts.ACCEPTED_CATEGORY, label=impl1.execution_id,
                                      document={"commit": head1})
        rev2 = store.create_task(title="rev2", repository=repository, executor_kind="opencode", binding_ref="rev-b")
        control.link_goal_task(g1.id, goal_revision=1, plan_task_id="impl", task_id=impl1.id, dependencies=(), seq=0)
        control.link_goal_task(g1.id, goal_revision=1, plan_task_id="rev", task_id=rev2.id, dependencies=("impl",), seq=1)
        bind_review_contract(g1.id, rev2.id, head1)
        run = store._acquire_durable_lease(
            task_id=rev2.id, execution_id=rev2.execution_id, lease_owner="test-owner",
            execution_authority_sha="auth", planning_sha="auth", repository_base_sha=head1)
        reject_payload = {
            "verdict": "REJECT",
            "findings": [{"path": "app.py", "line": 1, "severity": "high", "message": "Fix bug"}],
        }
        ev = {"version": 1, "evidence_kind": "model_review", "run_id": run.run_id,
              "execution_id": rev2.execution_id, "lease_epoch": 1,
              "input_digest": "d", "head": head1, "tree": "t", "base": head1,
              "workspace_identity": {"head": head1, "tree": "t", "clean": True},
              "binding_ref": "rev-b", "selected_model": "m-rev", "binding_identity": "bi",
              "actual_models": ["m-rev"], "authors": ["author"],
              "request_digest": "rd", "request_id": "req-rej",
              "response": json.dumps(reject_payload),
              "response_digest": "resp-rej", "quota_observations": [],
              "result": reject_payload}
        store._bind_artifact_evidence(rev2.id, category=model_review.CATEGORY,
                                      label=rev2.execution_id, document=ev, lease=run)
        for st in ("RUNNING", "FAILED"):
            store.transition_to(rev2.id, st)
        store._conn.execute("UPDATE tasks SET failure_classification='model_review_rejected' WHERE id=?", (rev2.id,))
        l1 = control.ensure_landing(repository=repository, goal_id=g1.id, pr_number=106, head_sha=head1, review_round=1)
        control.schedule_landing(l1["identity"], expected_phase=l1["phase"], phase="BLOCKED")
        store._conn.commit()

        monkeypatch.setattr(artifacts, "bind_consumer_input", lambda _s, tid, **_kw: {
            "goal_id": g1.id, "base_commit": head1, "producer": {"task_id": impl1.id, "commit": head1}
        })
        monkeypatch.setattr(artifacts, "load_input_binding", lambda _t, **_kw: {
            "goal_id": g1.id, "base_commit": head1, "producer": {"task_id": impl1.id, "commit": head1}
        })
        monkeypatch.setattr(model_review, "verified_evidence", lambda _s, t, _r, **_kw: {
            "head": head1, "result": reject_payload
        })

        # Unreasoned BLOCKED landing must still hold repair relinking until review_comment is posted.
        assert list(goals.escalate_failed_tasks(g1.id)) == []

        coordinator = UnattendedCoordinator(
            store=store, control_store=control, autonomy=autonomy, router=ExecutorRouter(),
            workspace_root=tmp_path / "ws", goals=goals, goal_escalator=goals.escalate_failed_tasks,
            landing_loop=landing, publication=object(),
        )
        coordinator.tick(background=True)
        assert len(github.comments) == 1
        assert f"Nerelan-Review: REJECT {head1}" in github.comments[0]["body"]
        assert control.landing_operation(l1["identity"], "review_comment")["status"] == "SUCCEEDED"
        repairs = [row for row in control.list_task_escalations(g1.id) if row["reason"].startswith("model_review_repair:")]
        assert len(repairs) == 1
    finally:
        store._conn.close()
