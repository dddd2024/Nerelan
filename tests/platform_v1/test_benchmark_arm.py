import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

from reverse_agent.platform_v1.benchmark_arm import arm_before_dispatch, run_owned_arm


def test_benchmark_deadline_is_single_and_never_renewed(tmp_path):
    now = time.monotonic()
    (tmp_path / "setup.json").write_text(json.dumps({
        "created_at": now, "setup_expires_at": now + 10, "arm_seconds": 1,
    }), encoding="utf-8")
    deadline = arm_before_dispatch(tmp_path)
    assert deadline.can_dispatch() and deadline.expires_at - deadline.first_dispatch == 1
    with pytest.raises(FileExistsError):
        arm_before_dispatch(tmp_path)


_PLANNER_WORKER = """
from pathlib import Path
import json, subprocess, sys, time
from reverse_agent.platform_v1.agent_planner import AgentPlanner
from reverse_agent.platform_v1.benchmark_arm import arm_before_dispatch
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.goal_service import GoalService
from reverse_agent.platform_v1.run_store import TaskStore

root = Path.cwd()
store = TaskStore(str(root / "tasks.sqlite3"))
control = PlatformControlStore(store)
goals = GoalService(store=store, control_store=control)
goal = goals.create({"objective": "Create a local status page", "repository": "example/fixture",
                     "idempotency_key": "e1-probe", "executor_kind": "opencode",
                     "orchestration_mode": "agent_team", "binding_ref": ""})
def runner(**kwargs):
    output = {"tasks": [{"id": "T1", "title": "Status page", "instruction": "Create it"}],
              "acceptance_criteria": ["A deterministic check passes"]}
    if sys.argv[1] == "block":
        child = subprocess.Popen([sys.executable, "-c",
            "from pathlib import Path; import time; time.sleep(4); Path('descendant_completed').touch()"])
        (root / "child_pid").write_text(str(child.pid), encoding="utf-8")
        child.wait()
    return json.dumps(output)
planner = AgentPlanner(goal_service=goals, roster_resolver=lambda role: ("claude_code", "fixture"),
                       binding_model=lambda ref: "sonnet", repo_dir_for=lambda repo: str(root / "source"),
                       runner=runner, workspace_root=root / "workspaces")
deadline = arm_before_dispatch()
seen = planner.start(goal.id, expected_revision=1, background=False, can_dispatch=deadline.can_dispatch)
if deadline.can_dispatch() and seen["status"] == "PLANNED":
    (root / "planner_completed").touch()
"""


@pytest.mark.skipif(os.name != "nt", reason="benchmark needs an outer Windows job for nested product workers")
@pytest.mark.parametrize("block", [False, True])
def test_owned_deadline_covers_actual_file_backed_agent_planner(tmp_path, block):
    repo = tmp_path / "source"
    repo.mkdir()
    for args in (["init"], ["-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                             "commit", "--allow-empty", "-m", "fixture"]):
        subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True)
    roots = str(Path(__file__).resolve().parents[2])
    separate = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(12)"],
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        outcome, deadline = run_owned_arm(
            [sys.executable, "-c", _PLANNER_WORKER, "block" if block else "finish"],
            cwd=tmp_path, control_dir=tmp_path / "control",
            env={**os.environ, "PYTHONPATH": roots}, arm_seconds=2, setup_seconds=20,
        )
        assert deadline and outcome.cleanup_confirmed and outcome.timed_out is block
        assert separate.poll() is None
        with sqlite3.connect(tmp_path / "tasks.sqlite3") as db:
            assert db.execute("SELECT status FROM platform_goals").fetchone() == (
                "DRAFT" if block else "PLANNED",
            )
            assert db.execute("SELECT status FROM platform_goal_planning_usage").fetchone() == (
                "RUNNING" if block else "PLANNED",
            )
        receipt = json.loads((tmp_path / "control/local_outcome.json").read_bytes())
        assert receipt["upstream_cleanup_confirmed"] is None
        assert (tmp_path / "planner_completed").exists() is not block
        if block:
            assert (tmp_path / "child_pid").exists()
            assert not (tmp_path / "descendant_completed").exists()
    finally:
        separate.terminate()
        separate.wait(timeout=3)


@pytest.mark.skipif(os.name != "nt", reason="benchmark needs an outer Windows job")
def test_bootstrap_timeout_preserves_an_unarmed_attempt(tmp_path):
    control = tmp_path / "control"
    outcome, deadline = run_owned_arm([sys.executable, "-c", "import time; time.sleep(10)"],
                                      cwd=tmp_path, control_dir=control, env=os.environ, setup_seconds=.25)
    assert deadline is None and outcome.timed_out and outcome.cleanup_confirmed
    receipt = json.loads((control / "local_outcome.json").read_bytes())
    assert receipt["first_dispatch"] is None and receipt["upstream_cleanup_confirmed"] is None
    with pytest.raises(FileExistsError):
        run_owned_arm([sys.executable, "-c", "raise AssertionError('already exists')"],
                      cwd=tmp_path, control_dir=control, env=os.environ)


@pytest.mark.skipif(os.name != "nt", reason="benchmark needs an outer Windows job")
def test_failed_worker_start_preserves_terminal_attempt_receipt(tmp_path):
    control = tmp_path / "control"
    with pytest.raises(FileNotFoundError):
        run_owned_arm([str(tmp_path / "missing-worker.exe")], cwd=tmp_path, control_dir=control, env=os.environ)
    receipt = json.loads((control / "local_outcome.json").read_bytes())
    assert receipt == {
        "first_dispatch": None, "expires_at": None, "returncode": None, "timed_out": None,
        "local_cleanup_confirmed": None, "upstream_cleanup_confirmed": None,
        "failure_kind": "launch_or_supervision_error",
    }


@pytest.mark.skipif(os.name != "nt", reason="benchmark needs an outer Windows job")
def test_ownership_error_preserves_armed_deadline_with_no_cleanup_claim(tmp_path, monkeypatch):
    from reverse_agent.platform_v1 import opencode_executor

    error = opencode_executor.OwnedCliCleanupUnconfirmedError("fixture_supervision_error")
    control = tmp_path / "control"

    def fail_after_arming(*args, **kwargs):
        deadline = arm_before_dispatch(control)
        assert kwargs["armed_deadline"]() == deadline.expires_at
        raise error

    monkeypatch.setattr(opencode_executor, "_run_owned_cli_process", fail_after_arming)
    with pytest.raises(opencode_executor.OwnedCliCleanupUnconfirmedError) as raised:
        run_owned_arm(["unused-fixture"], cwd=tmp_path, control_dir=control, env=os.environ)
    assert raised.value is error
    receipt = json.loads((control / "local_outcome.json").read_bytes())
    armed = json.loads((control / "first_dispatch.json").read_bytes())
    assert receipt == {
        **armed, "returncode": None, "timed_out": None,
        "local_cleanup_confirmed": None, "upstream_cleanup_confirmed": None,
        "failure_kind": "launch_or_supervision_error",
    }
