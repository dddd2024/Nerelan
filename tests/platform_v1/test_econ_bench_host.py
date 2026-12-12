"""Provider-free host arm assembly with a real Owner admission and TaskStore."""

from dataclasses import asdict
from hashlib import sha256
import json
import time
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1.agent_planner import AgentPlanner
from reverse_agent.platform_v1.cost_quality_benchmark import BenchmarkContract
from scripts.econ_bench import git, task_prompt
from scripts.econ_bench_host import prepare_isolated_host_arm, run_host_arm_fixture
from test_owner_window import setup


def _prepared_input(tmp_path, arm):
    prepared_dir = tmp_path / "held-input"
    source = prepared_dir / "repo"
    source.mkdir(parents=True)
    git("init", "-b", "main", cwd=source)
    (source / "fixture.py").write_text("x = 1\n", encoding="utf-8")
    git("add", "--", "fixture.py", cwd=source)
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qm", "frozen input", cwd=source)
    task = {"id": "T2", "statement": "Implement the exact fixture.", "visible_tests": ["test_fixture.py"]}
    prompt = task_prompt(task)
    base = git("rev-parse", "HEAD", cwd=source).decode().strip()
    (prepared_dir / "meta.json").write_text(json.dumps({
        "task": task["id"], "arm": "nerelan-single-r1" if arm == "nerelan-single" else "nerelan",
        "base": base, "prompt": prompt,
    }), encoding="utf-8")
    contract = BenchmarkContract(base, sha256(prompt.encode()).hexdigest(), "a" * 64, "b" * 64, "c" * 64)
    comparison = tmp_path / "comparison.json"
    comparison.write_text(json.dumps({
        "task": task["id"], "arms": ["nerelan-single", "nerelan-multi"],
        "prepared_tree": git("rev-parse", "HEAD^{tree}", cwd=source).decode().strip(),
        "measurement_contract": asdict(contract), "contract_identity": contract.identity,
        "resources": {"deadline_seconds": 2700, "max_concurrent_tasks_per_host_arm": 1,
                      "physical_account_exclusivity_confirmed": None,
                      "previous_upstream_cleanup_confirmed": None},
        "tools": {"protected_evaluator_os_isolation_confirmed": None},
    }), encoding="utf-8")
    return task, {
        "arm": arm, "prepared_dir": prepared_dir, "state_dir": tmp_path / "isolated-state",
        "comparison_file": comparison, "comparison_sha256": sha256(comparison.read_bytes()).hexdigest(),
    }


def test_mismatched_comparison_leaves_prepared_input_and_state_untouched(tmp_path):
    task, params = _prepared_input(tmp_path, "nerelan-single")
    fixture = params["prepared_dir"] / "meta.json"
    original = fixture.read_bytes()
    with pytest.raises(ValueError, match="benchmark_host_comparison_changed"):
        prepare_isolated_host_arm(task, **{**params, "comparison_sha256": "0" * 64})
    assert not params["state_dir"].exists()
    assert fixture.read_bytes() == original


@pytest.mark.parametrize("arm, expected", [
    ("nerelan-single", ["admission", "deadline", "execution", "review"]),
    ("nerelan-multi", ["deadline", "planning", "admission", "execution", "review"]),
])
def test_fixture_arm_uses_one_clock_for_its_real_owner_window(tmp_path, monkeypatch, arm, expected):
    from reverse_agent.platform_v1 import goal_service, owner_window

    task, params = _prepared_input(tmp_path, arm)
    prepared = prepare_isolated_host_arm(task, **params)
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(prepared.state_dir / "project_workspaces.json"))
    fixture = setup.__wrapped__(prepared.state_dir, monkeypatch)
    host = next(fixture).host
    try:
        workspace = SimpleNamespace(repository=prepared.repository, repo_dir=prepared.source)
        for module in (owner_window, goal_service):
            monkeypatch.setattr(module, "resolve_repository_workspace", lambda _: workspace)
            monkeypatch.setattr(module, "repository_base", lambda _: prepared.source_head)
        trace = []
        goals = host._goal_service
        goals.task_resolver = None
        goals.quota_forecaster = None
        control = host._control_store
        store = host._task_store

        def start_deadline():
            trace.append("deadline")
            expires_at = time.monotonic() + 60
            return SimpleNamespace(expires_at=expires_at, can_dispatch=lambda: time.monotonic() < expires_at)

        def plan(**_):
            assert trace == ["deadline"]
            trace.append("planning")
            return json.dumps({"tasks": [
                {"id": "T001", "title": "Implement", "instruction": "Implement the fixture", "agent_role": "coder"},
                {"id": "T002", "title": "Check", "instruction": "Check the fixture result", "agent_role": "simple",
                 "kind": "analysis", "dependencies": ["T001"]},
            ]})

        planner = AgentPlanner(goal_service=goals, roster_resolver=lambda _: ("codex", "pinned"),
                               binding_model=lambda _: "gpt-test", repo_dir_for=lambda _: str(prepared.source),
                               workspace_root=prepared.state_dir / "workspaces", runner=plan)
        coordinator = SimpleNamespace(store=store, control_store=control, dispatch_permit=None,
                                      task_executor=lambda _: None, _thread=None)

        def complete_tasks():
            assert coordinator.dispatch_permit()
            trace.append("execution")
            goal = control.list_goals()[0]
            for link in control.list_goal_tasks(goal.id):
                for status in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
                    store.transition_to(link["task_id"], status)
            control.refresh_goal_status(goal.id)
            return 1

        coordinator.tick = complete_tasks

        def confirm(*_):
            trace.append("admission")
            return True

        def review(goal_id):
            assert coordinator.dispatch_permit()
            assert control.get_goal(goal_id).status == "COMPLETED"
            trace.append("review")

        result = run_host_arm_fixture(prepared, goals=goals, planner=planner,
                                      owner_window=host._owner_window_admission, coordinator=coordinator,
                                      start_deadline=start_deadline, confirm=confirm, review_fixture=review,
                                      executor_kind="codex", binding_ref="pinned")
        assert result["status"] == "COMPLETED" and result["phase"] == "review"
        assert trace == expected
        window = control.get_window(result["window_id"])
        assert window.status == "STOPPED" and window.max_concurrent_tasks == 1 and window.max_retries == 0
    finally:
        next(fixture, None)
