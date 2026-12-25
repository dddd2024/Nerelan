import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1 import benchmark_arm
from reverse_agent.platform_v1.benchmark_arm import (
    CONTROL_FILE_ENV, SETUP_DIGEST_ENV, arm_before_dispatch, remaining_arm_seconds, run_owned_arm,
)


@pytest.fixture(autouse=True)
def isolated_worker(monkeypatch):
    monkeypatch.setattr("reverse_agent.platform_v1.benchmark_arm._worker_deadline", None)


def pin_setup(tmp_path, monkeypatch, *, arm_seconds=1, created_at=None):
    now = time.monotonic() if created_at is None else created_at
    data = json.dumps({"created_at": now, "setup_expires_at": now + 10, "arm_seconds": arm_seconds}).encode()
    monkeypatch.setenv(CONTROL_FILE_ENV, str(tmp_path))
    monkeypatch.setenv(SETUP_DIGEST_ENV, hashlib.sha256(data).hexdigest())
    (tmp_path / "setup.json").write_bytes(data)


def test_benchmark_deadline_is_single_and_never_renewed(tmp_path, monkeypatch):
    # This CI timestamp crosses 64 seconds when armed for one second.
    # Adding one gives the right expiry even when subtracting the start rounds down.
    start = 63.147388719
    now = start
    monkeypatch.setattr(benchmark_arm, "time", SimpleNamespace(monotonic=lambda: now))
    pin_setup(tmp_path, monkeypatch, created_at=start)
    deadline = arm_before_dispatch(tmp_path)
    expires = start + 1
    assert deadline.first_dispatch == start
    assert deadline.expires_at == expires
    marker = tmp_path / "first_dispatch.json"
    original = marker.read_bytes()
    assert json.loads(original) == {"first_dispatch": start, "expires_at": expires}
    assert deadline.can_dispatch()
    with pytest.raises(FileExistsError):
        arm_before_dispatch(tmp_path)

    now = math.nextafter(expires, start)
    assert deadline.can_dispatch()
    assert remaining_arm_seconds() == expires - now
    now = expires
    assert not deadline.can_dispatch()
    assert remaining_arm_seconds() == 0
    with pytest.raises(FileExistsError):
        arm_before_dispatch(tmp_path)
    with monkeypatch.context() as fresh_worker:
        fresh_worker.setattr(benchmark_arm, "_worker_deadline", None)
        with pytest.raises(FileExistsError):
            arm_before_dispatch(tmp_path)
    assert marker.read_bytes() == original


@pytest.mark.parametrize("change", ["setup", "marker"])
def test_worker_permit_rechecks_the_sealed_setup_and_original_dispatch(tmp_path, monkeypatch, change):
    pin_setup(tmp_path, monkeypatch, arm_seconds=5)
    deadline = arm_before_dispatch()
    assert deadline.can_dispatch()
    if change == "setup":
        setup_path = tmp_path / "setup.json"
        setup = json.loads(setup_path.read_bytes())
        setup["arm_seconds"] = 60
        setup_path.write_text(json.dumps(setup), encoding="utf-8")
    else:
        started = time.monotonic()
        assert started > deadline.first_dispatch
        (tmp_path / "first_dispatch.json").write_text(json.dumps({
            "first_dispatch": started, "expires_at": started + 5,
        }), encoding="utf-8")
    assert not deadline.can_dispatch()
    assert remaining_arm_seconds() == 0
    (tmp_path / "first_dispatch.json").unlink()
    with pytest.raises(FileExistsError):
        arm_before_dispatch()


def test_review_cannot_adopt_an_existing_marker_or_drop_the_armed_environment(tmp_path, monkeypatch):
    pin_setup(tmp_path, monkeypatch, arm_seconds=5)
    arm_before_dispatch()
    assert remaining_arm_seconds() > 0
    with monkeypatch.context() as other_process:
        other_process.setattr("reverse_agent.platform_v1.benchmark_arm._worker_deadline", None)
        assert remaining_arm_seconds() == 0
    monkeypatch.delenv(CONTROL_FILE_ENV)
    monkeypatch.delenv(SETUP_DIGEST_ENV)
    assert remaining_arm_seconds() == 0


@pytest.mark.parametrize("missing", [CONTROL_FILE_ENV, SETUP_DIGEST_ENV])
def test_worker_requires_inherited_setup_identity(tmp_path, monkeypatch, missing):
    pin_setup(tmp_path, monkeypatch)
    monkeypatch.delenv(missing)
    with pytest.raises(ValueError, match="invalid_benchmark_arm_setup"):
        arm_before_dispatch(tmp_path)
    assert not (tmp_path / "first_dispatch.json").exists()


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
            env={**os.environ, "PYTHONPATH": roots, SETUP_DIGEST_ENV: "not-the-parent-setup"},
            arm_seconds=2, setup_seconds=20,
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
        monkeypatch.setenv(CONTROL_FILE_ENV, kwargs["env"][CONTROL_FILE_ENV])
        monkeypatch.setenv(SETUP_DIGEST_ENV, kwargs["env"][SETUP_DIGEST_ENV])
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



_SETUP_REPLACEMENT_WORKER = """
from pathlib import Path
from types import SimpleNamespace
import json, os, time
from reverse_agent.platform_v1.benchmark_arm import CONTROL_FILE_ENV, arm_before_dispatch, remaining_arm_seconds
from reverse_agent.platform_v1 import model_review_transport as transport
from reverse_agent.platform_v1.run_store import TaskStoreError

control = Path(os.environ[CONTROL_FILE_ENV])
setup_path = control / "setup.json"
setup = json.loads(setup_path.read_bytes())
assert setup["arm_seconds"] == 1
setup["arm_seconds"] = 60
setup_path.write_text(json.dumps(setup), encoding="utf-8")
try:
    arm_before_dispatch()
except ValueError as error:
    assert str(error) == "invalid_benchmark_arm_setup"
else:
    raise AssertionError("worker armed an altered setup")

started = time.monotonic()
(control / "first_dispatch.json").write_text(json.dumps({
    "first_dispatch": started, "expires_at": started + 60,
}), encoding="utf-8")
assert remaining_arm_seconds() == 0
resolution = SimpleNamespace(executor_id="opencode", auth_method="none", relay_required=False,
    native_endpoint="/chat/completions", base_url="http://127.0.0.1:9/v1",
    provider_id="magpie", model_id="magpie/claude/claude-sonnet-5-5")

def unexpected_http(*args, **kwargs):
    Path("fake_http_called").touch()
    raise AssertionError("review reached outbound boundary")

transport.urlopen_direct = unexpected_http
try:
    transport.review("fixture", resolution, None)
except TaskStoreError as error:
    assert str(error) == "benchmark_arm_deadline_expired"
else:
    raise AssertionError("review accepted altered setup")
Path("altered_setup_denied").touch()
"""


@pytest.mark.skipif(os.name != "nt", reason="benchmark needs an outer Windows job")
def test_owned_parent_worker_and_reviewer_reject_replaced_setup(tmp_path):
    directory = tmp_path / "control"
    result, deadline = run_owned_arm(
        [sys.executable, "-c", _SETUP_REPLACEMENT_WORKER], cwd=tmp_path, control_dir=directory,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])}, arm_seconds=1,
    )
    assert result.returncode == 0 and result.cleanup_confirmed
    assert deadline is None and (tmp_path / "altered_setup_denied").is_file()
    assert not (tmp_path / "fake_http_called").exists()
    receipt = json.loads((directory / "local_outcome.json").read_bytes())
    assert receipt["first_dispatch"] is None and receipt["upstream_cleanup_confirmed"] is None


_SHIFTED_DISPATCH_WORKER = """
from pathlib import Path
from types import SimpleNamespace
import json, sys, time
from reverse_agent.platform_v1.benchmark_arm import arm_before_dispatch
from reverse_agent.platform_v1 import model_review_transport as transport
from reverse_agent.platform_v1.run_store import TaskStoreError

deadline = arm_before_dispatch()
time.sleep(.4)
if sys.argv[1] == "shift":
    started = time.monotonic()
    (deadline.control_dir / "first_dispatch.json").write_text(json.dumps({
        "first_dispatch": started, "expires_at": started + 2,
    }), encoding="utf-8")
seen = {"original": deadline.expires_at, "permit": deadline.can_dispatch()}

def intercept(request, *, timeout):
    seen.update(timeout=timeout)
    raise TimeoutError

def lease(resolution):
    seen["leased"] = True
    raise AssertionError("unexpected lease")

transport.urlopen_direct = intercept
for relay in (False, True) if not seen["permit"] else (False,):
    resolution = SimpleNamespace(executor_id="opencode", auth_method="api_key" if relay else "none",
        relay_required=relay, native_endpoint="/chat/completions", base_url="http://127.0.0.1:9/v1",
        provider_id="magpie", model_id="magpie/claude/claude-sonnet-5-5")
    if seen["permit"]:
        seen["remaining"] = deadline.expires_at - time.monotonic()
    try:
        transport.review("fixture", resolution, lease)
    except TaskStoreError as exc:
        seen["relay" if relay else "gateway"] = str(exc)
Path("observed.json").write_text(json.dumps(seen), encoding="utf-8")
"""


@pytest.mark.skipif(os.name != "nt", reason="benchmark needs an outer Windows job")
@pytest.mark.parametrize("mode", ["original", "shift"])
def test_owned_review_uses_only_the_workers_original_dispatch(tmp_path, mode):
    directory = tmp_path / "control"
    result, deadline = run_owned_arm(
        [sys.executable, "-c", _SHIFTED_DISPATCH_WORKER, mode], cwd=tmp_path, control_dir=directory,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])}, arm_seconds=2,
    )
    assert result.returncode == 0 and result.cleanup_confirmed
    seen = json.loads((tmp_path / "observed.json").read_bytes())
    receipt = json.loads((directory / "local_outcome.json").read_bytes())
    assert receipt["expires_at"] == deadline.expires_at == seen.pop("original")
    assert receipt["upstream_cleanup_confirmed"] is None
    if mode == "shift":
        assert seen == {"permit": False, "gateway": "benchmark_arm_deadline_expired",
                        "relay": "benchmark_arm_deadline_expired"}
    else:
        assert seen["permit"] and seen["gateway"] == "timeout"
        assert 0 < seen["timeout"] <= seen["remaining"] < 2
