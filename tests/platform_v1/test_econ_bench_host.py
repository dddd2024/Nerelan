"""Provider-free host arm assembly with a real Owner admission and TaskStore."""

from contextlib import closing
from dataclasses import asdict, replace
from hashlib import sha256
import json
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1.agent_planner import run_planner_cli
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.cost_quality_benchmark import BenchmarkContract
from reverse_agent.platform_v1.functional_validation import repository_base
from reverse_agent.platform_v1.repository_workspace import git_identity_environment
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost
from scripts.econ_bench import git, task_prompt
from scripts.econ_bench_host import prepare_isolated_host_arm, run_host_arm_fixture


def _prepared_input(tmp_path, arm):
    prepared_dir = tmp_path / "held-input"
    source = prepared_dir / "repo"
    source.mkdir(parents=True)
    git("init", "-b", "main", cwd=source)
    (source / "fixture.py").write_bytes(b"x = 1\n")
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


def _configure_worker_git(monkeypatch):
    environment = git_identity_environment()
    for key in os.environ.keys() - environment.keys():
        monkeypatch.delenv(key)
    for key in ("GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_NO_REPLACE_OBJECTS"):
        monkeypatch.setenv(key, environment[key])


def test_mismatched_comparison_leaves_prepared_input_and_state_untouched(tmp_path):
    task, params = _prepared_input(tmp_path, "nerelan-single")
    fixture = params["prepared_dir"] / "meta.json"
    original = fixture.read_bytes()
    with pytest.raises(ValueError, match="benchmark_host_comparison_changed"):
        prepare_isolated_host_arm(task, **{**params, "comparison_sha256": "0" * 64})
    assert not params["state_dir"].exists()
    assert fixture.read_bytes() == original


def test_prepared_tree_and_owner_base_use_registered_git_identity(tmp_path, monkeypatch):
    task, params = _prepared_input(tmp_path, "nerelan-single")
    # Invalid inherited values are harmless when the registered repository is
    # used. The test never changes an object or reference in the source.
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "unavailable"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "invalid")
    prepared = prepare_isolated_host_arm(task, **params)
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(prepared.state_dir / "project_workspaces.json"))
    monkeypatch.setenv("REVERSE_AGENT_BASE_REF", prepared.source_head)
    assert repository_base(prepared.repository) == prepared.source_head


@pytest.mark.parametrize("arm, expected", [
    ("nerelan-single", ["admission", "deadline", "execution", "review"]),
    ("nerelan-multi", ["deadline", "planning", "admission", "execution", "execution", "review"]),
])
def test_fixture_arm_uses_one_clock_for_its_real_owner_window(tmp_path, monkeypatch, arm, expected):
    task, params = _prepared_input(tmp_path, arm)
    prepared = prepare_isolated_host_arm(task, **params)
    _configure_worker_git(monkeypatch)
    monkeypatch.setattr(CombinedTrustedHost, "_refresh_external_session_auth",
                        lambda *_: pytest.fail("fixture must not reach live session refresh"))
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(prepared.state_dir / "project_workspaces.json"))
    monkeypatch.delenv("REVERSE_AGENT_BASE_REF", raising=False)
    git("switch", "-c", "other", cwd=prepared.source)
    (prepared.source / "fixture.py").write_bytes(b"x = 2\n")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qam", "other tree", cwd=prepared.source)
    git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=prepared.source)
    git("switch", "main", cwd=prepared.source)
    assert repository_base(prepared.repository) != prepared.source_head
    trace = []

    def start_deadline():
        trace.append("deadline")
        expires_at = time.monotonic() + 60
        return SimpleNamespace(expires_at=expires_at, can_dispatch=lambda: time.monotonic() < expires_at)

    plan = json.dumps({"tasks": [
        {"id": "T001", "title": "Implement", "instruction": "Implement the fixture", "agent_role": "coder"},
        {"id": "T002", "title": "Check", "instruction": "Check the fixture result", "agent_role": "simple",
         "kind": "analysis", "dependencies": ["T001"]},
    ]})

    def execute(store, task_id):
        assert store.get_task(task_id, event_limit=0).branch == prepared.source_head
        trace.append("execution")
        for status in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(task_id, status)
        return SimpleNamespace(success=True)

    def confirm(*_):
        if arm == "nerelan-multi":
            db = (prepared.state_dir / "tasks.sqlite3").as_uri()
            with closing(sqlite3.connect(db + "?mode=ro", uri=True)) as observer:
                assert observer.execute("SELECT status FROM platform_goal_planning_usage").fetchone() == ("PLANNED",)
            trace.append("planning")
        trace.append("admission")
        return True

    def review(store, goal_id):
        assert store._conn.execute("SELECT status FROM platform_goals WHERE id=?", (goal_id,)).fetchone()[0] == "COMPLETED"
        trace.append("review")

    callbacks = {"plan_fixture": plan, "execute_fixture": execute, "start_deadline": start_deadline,
                 "confirm": confirm, "review_fixture": review}
    with pytest.raises(ValueError, match="benchmark_host_frozen_base_required"):
        run_host_arm_fixture(prepared, **callbacks)
    assert not trace and not (prepared.state_dir / "tasks.sqlite3").exists()

    monkeypatch.setenv("REVERSE_AGENT_BASE_REF", prepared.source_head)
    assert repository_base(prepared.repository) == prepared.source_head
    with monkeypatch.context() as inherited:
        inherited.setenv("GIT_CONFIG_COUNT", "invalid")
        with pytest.raises(ValueError, match="benchmark_host_git_environment_required"):
            run_host_arm_fixture(prepared, **callbacks)
    with pytest.raises(ValueError, match="benchmark_host_source_changed"):
        run_host_arm_fixture(replace(prepared, source_tree="0" * 40), **callbacks)
    assert not trace and not (prepared.state_dir / "tasks.sqlite3").exists()
    with pytest.raises(ValueError, match="benchmark_host_fixture_adapter_required"):
        run_host_arm_fixture(prepared, **{**callbacks, "plan_fixture": run_planner_cli})
    assert not trace and not (prepared.state_dir / "tasks.sqlite3").exists()

    result = run_host_arm_fixture(prepared, **callbacks)
    assert result["status"] == "COMPLETED" and result["phase"] == "review"
    assert trace == expected
    store = TaskStore(str(prepared.state_dir / "tasks.sqlite3"))
    with closing(store._conn):
        window = PlatformControlStore(store).get_window(result["window_id"])
        assert window.status == "STOPPED" and window.max_concurrent_tasks == 1 and window.max_retries == 0


def test_fixture_rejects_a_changed_pin_before_owner_authorization(tmp_path, monkeypatch):
    task, params = _prepared_input(tmp_path, "nerelan-single")
    prepared = prepare_isolated_host_arm(task, **params)
    _configure_worker_git(monkeypatch)
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(prepared.state_dir / "project_workspaces.json"))
    monkeypatch.setenv("REVERSE_AGENT_BASE_REF", prepared.source_head)

    def confirm(*_):
        monkeypatch.delenv("REVERSE_AGENT_BASE_REF")
        return True

    def unexpected(*_):
        pytest.fail("worker must not dispatch after losing the frozen base")

    with pytest.raises(ValueError, match="benchmark_host_frozen_base_required"):
        run_host_arm_fixture(prepared, plan_fixture="", execute_fixture=unexpected,
                             start_deadline=unexpected, confirm=confirm, review_fixture=unexpected)
    store = TaskStore(str(prepared.state_dir / "tasks.sqlite3"))
    with closing(store._conn):
        assert not PlatformControlStore(store).list_windows()
        assert store.count_tasks() == 0
