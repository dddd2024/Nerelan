"""Real repository/test-process proof for the fixed functional oracle."""
from pathlib import Path
import contextlib
from concurrent.futures import ThreadPoolExecutor
import os
import shutil
import subprocess
import sys
import time
from threading import Barrier
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1 import functional_validation as fv
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError
from reverse_agent.platform_v1.task_execution import TaskExecutionService
from reverse_agent.platform_v1.task_runtime import ExecutorResult, ExecutorRouter


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], encoding="utf-8").strip()


@pytest.fixture
def implementation(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.email", "fixture@example.invalid")
    git(root, "config", "user.name", "Functional fixture")
    git(root, "remote", "add", "origin", "https://github.com/owner/sample.git")
    (root / "app.py").write_text("value = 1\n", encoding="utf-8")
    (root / "test_app.py").write_text("from app import value\ndef test_requested_behavior():\n    assert value == 2\n", encoding="utf-8")
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    git(root, "add", "--", "app.py", "test_app.py", ".gitignore")
    git(root, "commit", "-q", "-m", "frozen acceptance fixture")
    base = git(root, "rev-parse", "HEAD")
    store = TaskStore(str(tmp_path / "tasks.sqlite3"))
    task = store.create_task(title="Implement value two", repository="owner/sample", executor_kind="opencode")
    goal = SimpleNamespace(id="goal-functional", revision=2, artifact_digest="a" * 64)
    plan = SimpleNamespace(id="T001", capability="execute_task", validation_checks=(
        {"profile_id": "python_pytest", "working_directory": "."},))
    fv.freeze_contract(store, task, goal=goal, plan_task=plan, base_commit=base)
    yield root, base, store, task.id
    store._conn.close()


def validate(fixture):
    root, base, store, task_id = fixture
    return fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base, execution_id="run-exact")


@pytest.fixture
def contract_store(tmp_path):
    store = TaskStore(str(tmp_path / "contracts.sqlite3"))
    task = store.create_task(title="Freeze checks", repository="owner/sample", executor_kind="opencode")
    goal = SimpleNamespace(id="goal-functional", revision=1, artifact_digest="a" * 64)
    plan = SimpleNamespace(id="T001", capability="execute_task", validation_checks=(
        {"profile_id": "python_pytest", "working_directory": "."},))
    yield store, task, goal, plan
    store._conn.close()


@pytest.mark.parametrize("changed_base", [False, True])
def test_concurrent_stale_contract_reads_bind_once(contract_store, monkeypatch, changed_base):
    store, task, goal, plan = contract_store
    other = TaskStore(store.db_path)
    barrier = Barrier(2)
    original_load = fv.load_contract

    def stale_load(snapshot):
        contract = original_load(snapshot)
        assert contract is None
        barrier.wait(timeout=10)
        return contract

    def freeze(target, base):
        try:
            return fv.freeze_contract(target, task, goal=goal, plan_task=plan, base_commit=base)
        except TaskStoreError as exc:
            return str(exc)

    monkeypatch.setattr(fv, "load_contract", stale_load)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(freeze, store, "b" * 40)
            second = pool.submit(freeze, other, ("c" if changed_base else "b") * 40)
            results = [first.result(timeout=15), second.result(timeout=15)]
        rows = [row for row in store.get_task(task.id).evidence_refs if row["category"] == fv.CONTRACT_CATEGORY]
        assert len(rows) == 1
        retained = original_load(store.get_task(task.id))
        if changed_base:
            assert results.count("functional_contract_conflict") == 1
            assert retained in results
        else:
            assert results == [retained, retained]
    finally:
        other._conn.close()


@pytest.mark.parametrize("corruption", ["duplicate", "label", "status"])
def test_contract_binding_rejects_existing_conflicting_rows(contract_store, corruption):
    store, task, goal, plan = contract_store
    contract = fv.freeze_contract(store, task, goal=goal, plan_task=plan, base_commit="b" * 40)
    if corruption == "duplicate":
        store.add_evidence(task.id, category=fv.CONTRACT_CATEGORY, label="approved_goal_checks",
                           value=fv.digest(contract), status="APPROVED", detail=fv.canonical(contract),
                           raw_json_digest=fv.digest(contract))
        with pytest.raises(TaskStoreError, match="functional_contract_ambiguous"):
            fv.freeze_contract(store, task, goal=goal, plan_task=plan, base_commit="b" * 40)
    else:
        store._conn.execute(f"UPDATE task_evidence SET {corruption} = ? WHERE task_id = ?",
                            ("unexpected", task.id))
    before = store.get_task(task.id).evidence_refs
    with pytest.raises(TaskStoreError, match="functional_contract_conflict"):
        store._bind_artifact_evidence(task.id, category=fv.CONTRACT_CATEGORY,
                                      label="approved_goal_checks", document=contract)
    assert store.get_task(task.id).evidence_refs == before


def test_contract_freeze_participates_in_outer_transaction(contract_store):
    store, task, goal, plan = contract_store
    store._conn.execute("BEGIN IMMEDIATE")
    try:
        fv.freeze_contract(store, task, goal=goal, plan_task=plan, base_commit="b" * 40)
        assert fv.load_contract(store.get_task(task.id)) is not None
        assert store._conn.in_transaction
    finally:
        store._conn.execute("ROLLBACK")
    assert fv.load_contract(store.get_task(task.id)) is None


@pytest.mark.parametrize("in_transaction", [False, True])
@pytest.mark.parametrize("column", ["label", "detail"])
def test_repeated_freeze_requires_the_exact_approved_record(contract_store, in_transaction, column):
    import json
    store, task, goal, plan = contract_store
    contract = fv.freeze_contract(store, task, goal=goal, plan_task=plan, base_commit="b" * 40)
    change = "other" if column == "label" else json.dumps(contract, indent=2)
    store._conn.execute(f"UPDATE task_evidence SET {column} = ? WHERE task_id = ?", (change, task.id))
    before = store.get_task(task.id).evidence_refs
    if in_transaction:
        store._conn.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(TaskStoreError, match="functional_contract_conflict"):
            fv.freeze_contract(store, task, goal=goal, plan_task=plan, base_commit="b" * 40)
        assert store._conn.in_transaction is in_transaction
        assert store.get_task(task.id).evidence_refs == before
    finally:
        if in_transaction:
            store._conn.execute("ROLLBACK")


def test_actual_pytest_accepts_the_changed_artifact_and_preserves_real_index(implementation):
    root, base, store, task_id = implementation
    index = root / ".git/index"
    index_before = index.read_bytes()
    (root / "app.py").write_text("value = 2\n", encoding="utf-8")
    result = validate(implementation)
    assert result["passed"] is True and result["verified"] is True, result
    assert result["head_before"] == result["head_after"] == base
    assert result["tree_before"] == result["tree_after"] != git(root, "rev-parse", "HEAD^{tree}")
    assert result["checks"][0]["exit_code"] == 0
    assert len(result["checks"][0]["output_digest"]) == 64
    assert "stdout" not in result["checks"][0]
    assert index.read_bytes() == index_before
    reopened = TaskStore(store.db_path)
    try:
        assert fv.load_contract(reopened.get_task(task_id)) == fv.load_contract(store.get_task(task_id))
    finally:
        reopened._conn.close()


@pytest.mark.parametrize("code", ["value = (\n", "value = 3\n"])
def test_syntax_error_and_failed_assertion_do_not_verify(implementation, code):
    root, *_ = implementation
    (root / "app.py").write_text(code, encoding="utf-8")
    result = validate(implementation)
    assert result["passed"] is False and result["verified"] is False
    assert result["reason"] == "functional_check_failed"
    assert result["checks"][0]["exit_code"] != 0


def test_failed_checks_leave_feedback_for_the_next_attempt(implementation):
    root, base, store, task_id = implementation
    (root / "app.py").write_text("value = 3\n", encoding="utf-8")
    command, code, reason, _ = fv.run_task_validation(store, task_id, worktree=root, base_commit=base,
                                                      execution_id="run-exact")
    assert (command, code, reason) == (fv.FUNCTIONAL_COMMAND_ID, 1, "functional_check_failed")
    [event] = [item for item in store.get_task(task_id).events if item["title"] == "Functional check failed"]
    assert "FAILED test_app::test_requested_behavior: assert 3 == 2" in event["description"]
    assert "0 passed, 1 failed" in event["description"]

    (root / "app.py").write_text("value = (\n", encoding="utf-8")  # collection error: no test named
    report = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base,
                                    execution_id="run-exact")["checks"][0]["test_report"]
    assert "failures" in report or "SyntaxError" in report["output_tail"]


@pytest.mark.parametrize(("value", "exit_code"), [(3, 1), (2, 0)], ids=["fails", "passes"])
def test_executor_finish_does_not_substitute_for_local_validation(implementation, monkeypatch, value, exit_code):
    root, base, store, task_id = implementation
    monkeypatch.setenv("REVERSE_AGENT_REPO_DIR", str(root))
    monkeypatch.delenv("REVERSE_AGENT_OPENCODE_MODEL", raising=False)

    class ReportingExecutor:
        def execute(self, task_id, store, *, workspace_root="", event_callback=None):
            execution_id = store.get_task(task_id).execution_id
            event_callback(task_id, {
                "type": "WORKSPACE_READY",
                "metadata": {"execution_id": execution_id, "workspace": str(root), "base_sha": base},
            })
            (root / "app.py").write_text(f"value = {value}\n", encoding="utf-8")
            event_callback(task_id, {"type": "EXECUTOR_PROGRESS", "title": "Adapter progress"})
            event_callback(task_id, {
                "type": "EXECUTOR_FINISHED",
                "title": "Adapter process finished",
                "metadata": {"execution_id": execution_id, "exit_code": 0},
            })
            assert store.get_task(task_id).status == "RUNNING"
            return ExecutorResult(
                success=True,
                process_exit_code=0,
                validation_exit_code=0,
                validation_command_id="git_diff_check",
                validation_output_digest="",
                validation_output_summary="",
                workspace=str(root),
                execution_id=execution_id,
                changed_files=[{"path": "app.py"}],
            )

    router = ExecutorRouter()
    router.replace("opencode", lambda **_: ReportingExecutor())
    service = TaskExecutionService(store=store, router=router)
    outcome = service.execute(task_id, workspace_root=str(root.parent / "workspaces"))

    reopened = TaskStore(store.db_path)
    try:
        persisted = reopened.get_task(task_id)
        events = reopened.get_events(task_id)
        assert outcome.success is (exit_code == 0)
        assert outcome.validation_exit_code == persisted.validation_exit_code == exit_code
        assert persisted.validation_command_id == fv.FUNCTIONAL_COMMAND_ID
        validation = fv.functional_evidence(persisted)
        assert validation["verified"] is (exit_code == 0)
        assert [check["exit_code"] for check in validation["checks"]] == [exit_code]

        trace = [(event.type, event.title) for event in events]
        [finished] = [event for event in events if event.title == "Adapter process finished"]
        assert finished.type == "EXECUTOR_FINISHED"
        assert finished.metadata["exit_code"] == 0
        verdict = ("VALIDATED", "Functional check failed" if exit_code else "Validation passed")
        assert trace.index(("EXECUTOR_RUNNING", "Executor running")) < trace.index(
            ("EXECUTOR_PROGRESS", "Adapter progress")
        ) < trace.index(("EXECUTOR_FINISHED", "Adapter process finished")) < trace.index(verdict)
        if exit_code:
            assert persisted.status == "FAILED"
            assert persisted.failure_classification == "deterministic_validation_failure"
            assert ("VALIDATED", "Validation passed") not in trace
        else:
            assert persisted.status == "READY_FOR_REVIEW"
    finally:
        reopened._conn.close()


def test_unchanged_baseline_cannot_claim_implementation(implementation):
    result = validate(implementation)
    assert result["reason"] == "functional_implementation_missing"
    assert result["checks"] == [] and result["verified"] is False


def test_mutation_during_tests_invalidates_the_proof(implementation):
    root, *_ = implementation
    (root / "app.py").write_text("value = 2\n", encoding="utf-8")
    (root / "test_app.py").write_text(
        "from pathlib import Path\ndef test_mutating():\n    Path('app.py').write_text('value = 99\\n')\n", encoding="utf-8")
    result = validate(implementation)
    assert result["checks"][0]["exit_code"] == 0
    assert result["reason"] == "functional_artifact_changed_during_checks"
    assert result["tree_before"] != result["tree_after"] and result["verified"] is False


@pytest.mark.parametrize("checks", [
    [{"profile_id": "shell"}], [{"profile_id": "python_pytest", "argv": ["whoami"]}],
    [{"profile_id": "python_pytest", "working_directory": "../elsewhere"}],
    [{"profile_id": "python_pytest", "working_directory": "/absolute"}],
    [{"profile_id": "python_pytest", "working_directory": "C:/absolute"}],
    [{"profile_id": "python_pytest", "working_directory": "a\\b"}],
    [{"profile_id": "python_pytest", "working_directory": "a//b"}],
    [{"profile_id": "python_pytest"}, {"profile_id": "python_pytest"}],
    [{"profile_id": "npm_test", "targets": ["x.test.js"]}],
    [{"profile_id": "python_pytest", "targets": []}],
    [{"profile_id": "python_pytest", "targets": "test_app.py"}],
    [{"profile_id": "python_pytest", "targets": ["-k", "x"]}],
    [{"profile_id": "python_pytest", "targets": ["@opts"]}],
    [{"profile_id": "python_pytest", "targets": [["test_app.py"]]}],
    [{"profile_id": "python_pytest", "targets": [{"path": "test_app.py"}]}],
    [{"profile_id": "python_pytest", "working_directory": "@opts"}],
    [{"profile_id": "python_pytest", "targets": ["../test_app.py"]}],
    [{"profile_id": "python_pytest", "targets": ["."]}],
    [{"profile_id": "python_pytest", "targets": ["a.py", "a.py"]}],
    [{"profile_id": "python_pytest", "targets": [f"t{i}.py" for i in range(17)]}],
])
def test_unapproved_command_fields_and_paths_are_rejected(checks):
    with pytest.raises(TaskStoreError):
        fv.normalize_checks(checks)


def test_wrong_base_and_tampered_contract_fail_closed(implementation):
    root, base, store, task_id = implementation
    result = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit="b" * 40, execution_id="run")
    assert result["reason"] == "functional_base_mismatch" and result["checks"] == []
    store._conn.execute("UPDATE task_evidence SET detail = '{}' WHERE task_id = ?", (task_id,))
    with pytest.raises(TaskStoreError, match="functional_contract_invalid_or_stale"):
        validate(implementation)


def test_fixture_never_becomes_real_functional_delivery(implementation):
    root, _, store, task_id = implementation
    (root / "app.py").write_text("value = 2\n", encoding="utf-8")
    store._conn.execute("UPDATE tasks SET executor_kind = 'deterministic_fixture' WHERE id = ?", (task_id,))
    result = validate(implementation)
    assert result["passed"] is True and result["status"] == "FIXTURE_VERIFIED"
    assert result["verified"] is False


def test_real_npm_profile_uses_installed_cli_without_installing(tmp_path):
    root = tmp_path / "npm-project"
    root.mkdir()
    (root / "package.json").write_text('{"name":"functional-fixture","scripts":{"test":"node --test"}}', encoding="utf-8")
    (root / "app.test.cjs").write_text(
        "require('node:test')('actual assertion', () => require('node:assert/strict').equal(2 + 2, 4));\n", encoding="utf-8")
    result = fv._run_check({"profile_id": "npm_test", "working_directory": "."}, root)
    assert result["exit_code"] == 0 and result["timed_out"] is False, result
    assert not (root / "node_modules").exists()
    assert not (root / "package-lock.json").exists()


def test_sensitive_parent_environment_is_not_inherited(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "isolated-test-sentinel")
    monkeypatch.setenv("GITHUB_TOKEN", "isolated-test-sentinel")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--skip-everything")
    env = fv._environment(tmp_path)
    assert not {"OPENAI_API_KEY", "GITHUB_TOKEN", "PYTEST_ADDOPTS"} & env.keys()
    assert env["CI"] == "true" and env["NPM_CONFIG_OFFLINE"] == "true"


def test_standard_programdata_retained_in_child_environment(tmp_path, monkeypatch):
    program_data = tmp_path / "ProgramData"
    program_data.mkdir()
    monkeypatch.setenv("PROGRAMDATA", str(program_data))
    env = fv._environment(tmp_path)
    assert env["PROGRAMDATA"] == str(program_data)


def test_windows_ssh_version_runs_under_sanitized_child_environment(tmp_path, monkeypatch):
    if os.name != "nt":
        pytest.skip("Windows-only native OpenSSH probe")
    ssh = shutil.which("ssh")
    if ssh is None:
        pytest.skip("no real ssh binary installed")
    program_data = tmp_path / "ProgramData"
    program_data.mkdir()
    monkeypatch.setenv("PROGRAMDATA", str(program_data))
    monkeypatch.setenv("OPENAI_API_KEY", "isolated-test-sentinel")
    monkeypatch.setenv("GITHUB_TOKEN", "isolated-test-sentinel")
    env = fv._environment(tmp_path)
    result = subprocess.run([ssh, "-V"], env=env, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    output = (result.stdout + result.stderr).decode("utf-8", "replace")
    assert "OpenSSH" in output


@pytest.mark.parametrize("test_code", ["# no tests\n", "import pytest\n@pytest.mark.skip(reason='fixture')\ndef test_skipped(): pass\n"])
def test_no_executed_tests_cannot_verify(implementation, test_code):
    root, *_ = implementation
    (root / "app.py").write_text("value = 2\n", encoding="utf-8")
    (root / "test_app.py").write_text(test_code, encoding="utf-8")
    result = validate(implementation)
    assert result["verified"] is False and result["reason"] == "functional_check_failed"
    assert result["checks"][0]["test_report"]["passed"] == 0


def test_npm_echo_success_is_not_a_test_run(tmp_path):
    (tmp_path / "package.json").write_text('{"scripts":{"test":"echo success"}}', encoding="utf-8")
    with pytest.raises(TaskStoreError, match="functional_npm_test_runner_unsupported"):
        fv._run_check({"profile_id": "npm_test", "working_directory": "."}, tmp_path)


def test_npm_pretest_cannot_install_dependencies(tmp_path):
    (tmp_path / "package.json").write_text(
        '{"scripts":{"test":"node --test","pretest":"npm install"}}', encoding="utf-8")
    with pytest.raises(TaskStoreError, match="functional_npm_lifecycle_hooks_unsupported"):
        fv._run_check({"profile_id": "npm_test", "working_directory": "."}, tmp_path)


def test_process_output_is_drained_and_bounded(tmp_path):
    result = fv._run_process({"profile_id": "python_pytest", "working_directory": "."},
        [sys.executable, "-c", "print('x' * 100000)"], tmp_path, fv._environment(tmp_path))
    assert result["exit_code"] == 0 and result["output_bytes"] >= 100000
    assert result["output_truncated"] is True and len(result["_output_tail"]) == fv.OUTPUT_LIMIT


@pytest.mark.parametrize("parent_waits", [True, False])
def test_timeout_terminates_owned_descendants(tmp_path, monkeypatch, parent_waits):
    monkeypatch.setitem(fv._CATALOG["python_pytest"], "timeout_seconds", 2)
    marker = tmp_path / "descendant-survived.txt"
    child = "import time; from pathlib import Path; time.sleep(4); Path('descendant-survived.txt').write_text('escaped')"
    script = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c'," + repr(child) + "]); " + (
        "time.sleep(30)" if parent_waits else "sys.exit(0)")
    started = time.monotonic()
    result = fv._run_process({"profile_id": "python_pytest", "working_directory": "."},
        [sys.executable, "-c", script], tmp_path, fv._environment(tmp_path))
    assert result["timed_out"] is True and time.monotonic() - started < 8
    time.sleep(3)
    assert not marker.exists(), "an owned descendant escaped termination"


def test_timeout_scales_with_named_test_files_up_to_a_cap():
    base = fv._CATALOG["python_pytest"]["timeout_seconds"]
    check = {"profile_id": "python_pytest", "working_directory": "."}
    assert fv.check_timeout_seconds(check) == base
    assert fv.check_timeout_seconds({**check, "targets": ["a.py"]}) == base
    assert fv.check_timeout_seconds({**check, "targets": ["a.py", "b.py"]}) == 2 * base
    many = [f"t{i}.py" for i in range(fv.MAX_TIMEOUT_TARGETS + 4)]
    assert fv.check_timeout_seconds({**check, "targets": many}) == fv.MAX_TIMEOUT_TARGETS * base
    assert fv.check_timeout_seconds({"profile_id": "npm_test", "working_directory": "frontend"}) == (
        fv._CATALOG["npm_test"]["timeout_seconds"])


def test_multi_file_check_runs_past_the_single_file_budget(tmp_path, monkeypatch):
    monkeypatch.setitem(fv._CATALOG["python_pytest"], "timeout_seconds", 2)
    started = time.monotonic()
    result = fv._run_process({"profile_id": "python_pytest", "working_directory": ".", "targets": ["a.py", "b.py"]},
        [sys.executable, "-c", "import time; time.sleep(3)"], tmp_path, fv._environment(tmp_path))
    assert result["timed_out"] is False and result["exit_code"] == 0
    assert time.monotonic() - started >= 3


def test_working_directory_real_link_escape_is_rejected(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    link = root / "escape"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
    else:
        link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(TaskStoreError, match="functional_directory_outside_worktree"):
        fv._working_directory(root.resolve(), "escape")


def test_nonexistent_directory_does_not_run_in_fallback_cwd(tmp_path):
    with pytest.raises(FileNotFoundError):
        fv._run_check({"profile_id": "python_pytest", "working_directory": "missing"}, tmp_path)


def test_catalog_change_invalidates_frozen_checks(implementation, monkeypatch):
    monkeypatch.setitem(fv._CATALOG["python_pytest"], "timeout_seconds", 1)
    with pytest.raises(TaskStoreError, match="functional_contract_invalid_or_stale"):
        validate(implementation)


def test_targets_limit_pytest_to_the_named_files(tmp_path):
    (tmp_path / "test_wanted.py").write_text("def test_wanted():\n    assert True\n", encoding="utf-8")
    (tmp_path / "test_other.py").write_text("def test_other():\n    assert False\n", encoding="utf-8")
    [check] = fv.normalize_checks([{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_wanted.py"]}])
    assert check == {"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_wanted.py"]}
    result = fv._run_check(check, tmp_path)
    assert result["exit_code"] == 0 and result["test_report"]["tests"] == 1, result
    assert result["argv"][-1] == "test_wanted.py"
    with pytest.raises(TaskStoreError, match="functional_target_missing"):
        fv._run_check({**check, "targets": ["test_absent.py"]}, tmp_path)


def test_checks_without_targets_keep_their_frozen_shape():
    assert fv.normalize_checks([{"profile_id": "python_pytest", "working_directory": "."}]) == (
        {"profile_id": "python_pytest", "working_directory": "."},)


def test_public_hygiene_is_bounded_rule_data_only():
    from reverse_agent.platform_v1.functional_validation import public_hygiene
    raw = {"exit_code": 1, "stdout": "PRIVATE SOURCE SENTINEL", "stderr": "PRIVATE STDERR",
           "diagnostics": [{"path": "src/a.py", "rule": "whitespace"}] * 25}
    public = public_hygiene(raw)
    assert len(public["diagnostics"]) == 20 and public["diagnostics_truncated"]
    assert "PRIVATE" not in str(public)
    assert "SENTINEL" not in str(public)
    assert "src/a.py" in str(public)
    assert "whitespace" in str(public)
    assert len(public["observation_digest"]) == 64


def test_public_hygiene_whitespace_fallback_when_exit_nonzero_no_diagnostics():
    from reverse_agent.platform_v1.functional_validation import public_hygiene
    raw = {"exit_code": 1, "stdout": "some git diff --check", "diagnostics": []}
    public = public_hygiene(raw)
    assert public["exit_code"] == 1
    assert public["diagnostics"] == [{"path": "(patch)", "rule": "whitespace"}]


def test_functional_feedback_includes_hygiene_diagnostics():
    from reverse_agent.platform_v1.functional_validation import functional_feedback
    result = {"reason": "functional_patch_hygiene_failed", "checks": [],
              "hygiene_diagnostics": [{"path": "native", "rule": "native_executable"},
                                      {"path": "a/node_modules/x.js", "rule": "package_payload"}]}
    feedback = functional_feedback(result)
    assert "Artifact rule native_executable: native" in feedback
    assert "Artifact rule package_payload: a/node_modules/x.js" in feedback
    assert feedback.count("Artifact rule") == 2


def test_functional_feedback_truncates_hygiene_diagnostics_to_twenty():
    from reverse_agent.platform_v1.functional_validation import functional_feedback
    result = {"reason": "functional_patch_hygiene_failed", "checks": [],
              "hygiene_diagnostics": [{"path": "src/a.py", "rule": "whitespace"}] * 30}
    feedback = functional_feedback(result)
    assert feedback.count("Artifact rule") == 20


def test_preexisting_junction_is_classified_patch_hygiene_not_host_observation(implementation):
    root, base, store, task_id = implementation
    index_before = (root / ".git/index").read_bytes()
    outside = root.parent / "outside-sentinel"
    outside.mkdir()
    (outside / "sentinel.txt").write_text("OUTSIDE SECRET\n", encoding="utf-8")
    (root / "app.py").write_text("value = 2\n", encoding="utf-8")
    junction = root / "link"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
                       capture_output=True, check=True)
    else:
        junction.symlink_to(outside, target_is_directory=True)
    try:
        result = validate(implementation)
        assert result["passed"] is False
        assert result["reason"] == "functional_patch_hygiene_failed"
        assert result["failure_kind"] == "patch_hygiene"
        feedback = fv.functional_feedback(result)
        assert "link" in feedback
        assert any(token in feedback for token in ("reparse", "symlink", "indirection"))
        assert (root / ".git/index").read_bytes() == index_before
        assert git(root, "rev-parse", "HEAD") == base
    finally:
        if junction.exists() and junction.is_dir() and not junction.is_symlink():
            junction.rmdir()
        elif junction.is_symlink():
            junction.unlink()


@pytest.fixture
def red_phase(implementation):
    root, base, store, _task_id = implementation
    goal = SimpleNamespace(id="goal-functional", revision=2, artifact_digest="a" * 64)
    plan = SimpleNamespace(id="T002", capability="execute_task", validation_checks=(
        {"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_new.py"],
         "expected_failures": ["test_new::test_new_behavior"]},))
    task = store.create_task(title="Deliver the expected failing test first",
                             repository="owner/sample", executor_kind="opencode")
    fv.freeze_contract(store, task, goal=goal, plan_task=plan, base_commit=base)
    yield root, base, store, task.id


def test_expected_failures_field_requires_pytest_targets_and_bounded_names():
    valid = {"profile_id": "python_pytest", "working_directory": ".",
             "targets": ["test_new.py"], "expected_failures": ["test_new::test_new_behavior"]}
    assert fv.normalize_checks([valid])[0]["expected_failures"] == ["test_new::test_new_behavior"]
    # The frozen shape of a plain check is unchanged by the optional field.
    assert fv.normalize_checks([{"profile_id": "python_pytest", "working_directory": "."}]) == (
        {"profile_id": "python_pytest", "working_directory": "."},)
    with pytest.raises(TaskStoreError, match="functional_expected_failures_invalid"):
        fv.normalize_checks([{**valid, "expected_failures": []}])
    with pytest.raises(TaskStoreError, match="functional_expected_failures_invalid"):
        fv.normalize_checks([{**valid, "expected_failures": ["a", "a"]}])
    with pytest.raises(TaskStoreError, match="functional_expected_failures_invalid"):
        fv.normalize_checks([{**valid, "expected_failures": ["bad\x1bname"]}])
    with pytest.raises(TaskStoreError, match="functional_expected_failures_invalid"):
        # An expected-RED contract without explicit targets cannot be judged.
        fv.normalize_checks([{"profile_id": "python_pytest", "working_directory": ".",
                              "expected_failures": ["test_new::test_new_behavior"]}])


def test_expected_red_phase_accepts_the_failing_first_deliverable(red_phase):
    root, base, store, task_id = red_phase
    (root / "test_new.py").write_text(
        "from app import value\ndef test_new_behavior():\n    assert value == 2\n", encoding="utf-8")
    result = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base,
                                    execution_id="run-red")
    assert result["passed"] is True and result["verified"] is True, result
    assert result["expected_red_phase"] is True
    check = result["checks"][0]
    assert check["exit_code"] != 0 and check["expected_red_met"] is True
    assert check["missing_expected_failures"] == [] and check["unexpected_failures"] == []
    assert check["expected_failures"] == ["test_new::test_new_behavior"]


def test_expected_red_names_the_missing_failure_when_the_test_passes(red_phase):
    root, base, store, task_id = red_phase
    (root / "app.py").write_text("value = 2\n", encoding="utf-8")
    (root / "test_new.py").write_text(
        "from app import value\ndef test_new_behavior():\n    assert value == 2\n", encoding="utf-8")
    result = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base,
                                    execution_id="run-red-missing")
    assert result["passed"] is False
    assert result["reason"] == "expected_red_missing:test_new::test_new_behavior"
    assert result["failure_kind"] == "expected_red"
    assert result["checks"][0]["missing_expected_failures"] == ["test_new::test_new_behavior"]


def test_expected_red_rejects_unexpected_failures(red_phase):
    root, base, store, task_id = red_phase
    (root / "test_new.py").write_text(
        "from app import value\n"
        "def test_new_behavior():\n    assert value == 2\n"
        "def test_neighbor_behavior():\n    assert value == 3\n", encoding="utf-8")
    result = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base,
                                    execution_id="run-red-unexpected")
    assert result["passed"] is False
    assert result["reason"] == "expected_red_unexpected:test_new::test_neighbor_behavior"
    assert result["failure_kind"] == "expected_red"
    assert result["checks"][0]["unexpected_failures"] == ["test_new::test_neighbor_behavior"]


def test_expected_red_rejects_an_interrupted_run(red_phase):
    """#1354 review: KeyboardInterrupt still writes the JUnit report with the
    expected failure, but the tests after the interrupt never ran to a verdict
    — an interrupted run is not RED evidence."""
    root, base, store, task_id = red_phase
    (root / "test_new.py").write_text(
        "from app import value\n"
        "import pytest\n"
        "@pytest.mark.order(1)\n"
        "def test_new_behavior():\n"
        "    assert value == 2\n"
        "@pytest.mark.order(2)\n"
        "def test_interrupted_neighbor():\n"
        "    raise KeyboardInterrupt\n", encoding="utf-8")
    result = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base,
                                    execution_id="run-red-interrupted")
    assert result["passed"] is False
    assert result["failure_kind"] == "expected_red"
    check = result["checks"][0]
    assert check["expected_red_met"] is False
    assert check["exit_code"] != 1  # pytest was interrupted, not merely failing


def test_npm_gets_separate_empty_user_and_global_config(tmp_path):
    """2026-11-14: both pointing at the null device made npm 10+ refuse to start."""
    env = fv._environment(tmp_path, tmp_path)
    user, global_ = env["NPM_CONFIG_USERCONFIG"], env["NPM_CONFIG_GLOBALCONFIG"]
    assert user != global_
    assert Path(user).read_text(encoding="utf-8") == "" and Path(global_).read_text(encoding="utf-8") == ""
    assert Path(user).parent == tmp_path


def test_real_npm_starts_in_the_check_environment(tmp_path):
    import shutil
    import subprocess
    npm = shutil.which("npm")
    if npm is None:
        pytest.skip("npm not installed")
    env = fv._environment(tmp_path, tmp_path)
    result = subprocess.run([npm, "config", "get", "offline"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "true"


def test_os_username_retained_in_child_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("USERNAME", "nerelan-win-user")
    monkeypatch.setenv("USER", "nerelan-posix-user")
    monkeypatch.setenv("LOGNAME", "nerelan-logname")
    monkeypatch.setenv("OPENAI_API_KEY", "isolated-test-sentinel")
    monkeypatch.setenv("GITHUB_TOKEN", "isolated-test-sentinel")
    env = fv._environment(tmp_path)
    assert env["USERNAME"] == "nerelan-win-user"
    assert env["USER"] == "nerelan-posix-user"
    assert env["LOGNAME"] == "nerelan-logname"
    assert not {"OPENAI_API_KEY", "GITHUB_TOKEN"} & env.keys()


def test_python_getuser_runs_under_sanitized_child_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("USERNAME", os.environ.get("USERNAME") or "nerelan-check-user")
    monkeypatch.setenv("OPENAI_API_KEY", "isolated-test-sentinel")
    env = fv._environment(tmp_path)
    result = subprocess.run(
        [sys.executable, "-c", "import getpass; print(getpass.getuser())"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip()


def test_repository_base_respects_configured_base_ref_or_origin_main(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "fixture@example.invalid")
    git(repo, "config", "user.name", "Functional fixture")
    git(repo, "remote", "add", "origin", "https://github.com/owner/sample.git")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    git(repo, "add", "--", "a.txt")
    git(repo, "commit", "-q", "-m", "base")
    origin_sha = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/main", origin_sha)
    (repo / "b.txt").write_text("local-ahead\n", encoding="utf-8")
    git(repo, "add", "--", "b.txt")
    git(repo, "commit", "-q", "-m", "local ahead")
    local_head = git(repo, "rev-parse", "HEAD")
    assert local_head != origin_sha

    monkeypatch.setenv("REVERSE_AGENT_REPO_DIR", str(repo))
    monkeypatch.delenv("REVERSE_AGENT_BASE_REF", raising=False)
    assert fv.repository_base("owner/sample") == origin_sha

    monkeypatch.setenv("REVERSE_AGENT_BASE_REF", "HEAD")
    assert fv.repository_base("owner/sample") == local_head

    for bad_ref in ("-bad", "HEAD main"):
        monkeypatch.setenv("REVERSE_AGENT_BASE_REF", bad_ref)
        with pytest.raises(TaskStoreError, match="functional_base_invalid"):
            fv.repository_base("owner/sample")


def test_decode_output_supports_utf8_and_locale_fallback(monkeypatch):
    assert fv._decode_output("ok\n".encode("utf-8")) == "ok\n"
    raw_gbk = "不是内部或外部命令".encode("gbk")
    monkeypatch.setattr(fv.locale, "getpreferredencoding", lambda do_setlocale=True: "gbk")
    assert fv._decode_output(raw_gbk) == "不是内部或外部命令"


@pytest.mark.parametrize("exit_code,output", [
    (127, b"sh: pytest: command not found\n"),
    (9009, "'pytest' 不是内部或外部命令，也不是可运行的程序\r\n".encode("gbk")),
    (1, b"C:\\Python\\python.exe: No module named pytest\n"),
    (1, b"Error: Cannot find module 'vitest'\n"),
    (1, b"Error: spawn ENOENT\n"),
])
def test_missing_runner_reports_functional_check_not_run(implementation, monkeypatch, exit_code, output):
    root, base, store, task_id = implementation
    (root / "app.py").write_text("value = 2\n", encoding="utf-8")
    if "gbk" in repr(output) or exit_code == 9009:
        monkeypatch.setattr(fv.locale, "getpreferredencoding", lambda do_setlocale=True: "gbk")
    monkeypatch.setattr(
        fv,
        "_run_process",
        lambda check, argv, cwd, env: {
            **check,
            "argv": argv,
            "argv_digest": fv.digest(argv),
            "exit_code": exit_code,
            "timed_out": False,
            "duration_ms": 12,
            "output_digest": fv.digest(output.decode("latin1")),
            "output_bytes": len(output),
            "output_truncated": False,
            "_output_tail": output,
        },
    )
    command, code, reason, _ = fv.run_task_validation(store, task_id, worktree=root, base_commit=base,
                                                      execution_id="run-missing")
    assert (command, code, reason) == (fv.FUNCTIONAL_COMMAND_ID, 1, "functional_check_not_run")
    events = [item for item in store.get_task(task_id).events if item["type"] == "VALIDATED"]
    assert events[-1]["title"] == "Functional check could not run"
    assert "no tests observed; the check could not run" in events[-1]["description"]


@pytest.mark.parametrize("exit_code,output", [
    (2, b"=========================== short test summary info ===========================\nERROR collecting test_app.py\n"),
    (1, b"E   SyntaxError: invalid syntax\n"),
    (1, b"npm ERR! code ELIFECYCLE\nnpm ERR! mypkg@1.0.0 pretest: `eslint .`\nnpm ERR! Exit status 1\n"),
    (127, b"npm ERR! code ELIFECYCLE\nnpm ERR! mypkg@1.0.0 pretest: `sh: eslint: not found`\n"),
    (1, b"Error: Cannot find module './utils'\n"),
    (1, b"Error: ENOENT: no such file or directory, open 'missing.json'\n"),
])
def test_zero_tests_collection_or_pretest_failure_stays_functional_check_failed(implementation, monkeypatch, exit_code, output):
    root, base, store, task_id = implementation
    (root / "app.py").write_text("value = 2\n", encoding="utf-8")
    monkeypatch.setattr(
        fv,
        "_run_process",
        lambda check, argv, cwd, env: {
            **check,
            "argv": argv,
            "argv_digest": fv.digest(argv),
            "exit_code": exit_code,
            "timed_out": False,
            "duration_ms": 12,
            "output_digest": fv.digest(output.decode("latin1")),
            "output_bytes": len(output),
            "output_truncated": False,
            "_output_tail": output,
        },
    )
    result = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base, execution_id="run-fail")
    assert result["passed"] is False and result["verified"] is False
    assert result["reason"] == "functional_check_failed"


def test_check_environment_redirects_multi_account_runtime_files_outside_worktree(tmp_path):
    """2026-12-01: tests enabling REVERSE_AGENT_MULTI_ACCOUNT_ENABLED=1 inside a review
    worktree must not create .platform_v1_runtime/multi_account_break_even.json there
    and trip model_review_input_mutation."""
    import subprocess
    worktree = tmp_path / "worktree"
    config_dir = tmp_path / "check_cfg"
    worktree.mkdir()
    config_dir.mkdir()
    repo_root = Path(__file__).resolve().parents[2]
    env = fv._environment(repo_root, config_dir)
    assert Path(env["REVERSE_AGENT_MULTI_ACCOUNT_STORE"]).parent == config_dir
    assert Path(env["REVERSE_AGENT_MULTI_ACCOUNT_ALERT_LOG_PATH"]).parent == config_dir

    child_env = {**env, "REVERSE_AGENT_MULTI_ACCOUNT_ENABLED": "1"}
    script = (
        "from reverse_agent.platform_v1.multi_account import dispatch; "
        "dispatch.reset_orchestrator(); "
        "dispatch.get_orchestrator().record_account_outcome('acc-1', ok=True)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=worktree,
        env=child_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (worktree / ".platform_v1_runtime").exists()
    assert (config_dir / "multi_account_break_even.json").is_file()


def _exclude(root, *patterns):
    """Hide paths the way a task can from outside its worktree: the shared info/exclude."""
    (root / ".git/info").mkdir(exist_ok=True)
    with open(root / ".git/info/exclude", "a", encoding="utf-8") as handle:
        handle.write("".join(f"{pattern}\n" for pattern in patterns))


@pytest.mark.parametrize("ignored,conftest", [
    ("conftest.py", "conftest.py"), ("Conftest.py", "Conftest.py"), ("helpers/", "helpers/conftest.py")])
def test_ignored_conftest_cannot_forge_a_pass(implementation, ignored, conftest):
    """#1605: an ignored conftest.py would make the unfixed value pass."""
    root, *_ = implementation
    index_before = (root / ".git/index").read_bytes()
    (root / "app.py").write_text("value = 3\n", encoding="utf-8")
    _exclude(root, ignored)
    path = root / conftest
    path.parent.mkdir(exist_ok=True)
    path.write_text("import app\napp.value = 2\n", encoding="utf-8")
    result = validate(implementation)
    assert result["passed"] is False and result["checks"] == []
    assert result["reason"] == f"functional_runner_config_unreviewed:{conftest}"
    assert result["failure_kind"] == "unreviewed_runner_config"
    assert (root / ".git/index").read_bytes() == index_before


def test_conftest_in_the_reviewed_diff_is_still_used(implementation):
    root, *_ = implementation
    (root / "app.py").write_text("value = 2\n", encoding="utf-8")
    (root / "conftest.py").write_text(
        "import pytest\n@pytest.fixture\ndef expected():\n    return 2\n", encoding="utf-8")
    (root / "test_app.py").write_text(
        "from app import value\ndef test_requested_behavior(expected):\n    assert value == expected\n",
        encoding="utf-8")
    result = validate(implementation)
    assert result["passed"] is True and result["verified"] is True, result


def test_ignored_conftest_under_overridden_norecursedirs_cannot_forge_a_pass(implementation):
    root, *_ = implementation
    (root / "pytest.ini").write_text("[pytest]\nnorecursedirs =\n", encoding="utf-8")
    (root / "app.py").write_text("value = 3\n", encoding="utf-8")
    _exclude(root, "helpers/")
    forged = root / "helpers" / "build" / "conftest.py"
    forged.parent.mkdir(parents=True, exist_ok=True)
    forged.write_text("import app\napp.value = 2\n", encoding="utf-8")
    result = validate(implementation)
    assert result["passed"] is False and result["checks"] == []
    assert result["reason"] == "functional_runner_config_unreviewed:helpers/build/conftest.py"
    assert result["failure_kind"] == "unreviewed_runner_config"


def test_ignored_conftest_under_pyproject_norecursedirs_override_is_caught(implementation):
    root, *_ = implementation
    (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\nnorecursedirs = []\n", encoding="utf-8")
    (root / "app.py").write_text("value = 3\n", encoding="utf-8")
    _exclude(root, "helpers/")
    forged = root / "helpers" / "build" / "conftest.py"
    forged.parent.mkdir(parents=True, exist_ok=True)
    forged.write_text("import app\napp.value = 2\n", encoding="utf-8")
    result = validate(implementation)
    assert result["passed"] is False and result["checks"] == []
    assert result["reason"] == "functional_runner_config_unreviewed:helpers/build/conftest.py"
    assert result["failure_kind"] == "unreviewed_runner_config"


def test_ignored_conftest_quoted_uppercase_and_test_prefix_preload_are_caught(implementation):
    root, base, store, task_id = implementation
    (root / "pytest.ini").write_text('[pytest]\nNORECURSEDIRS = "unused helpers unused"\n', encoding="utf-8")
    (root / "app.py").write_text("value = 3\n", encoding="utf-8")
    _exclude(root, "helpers/")
    forged = root / "helpers" / "conftest.py"
    forged.parent.mkdir(parents=True, exist_ok=True)
    forged.write_text("import app\napp.value = 2\n", encoding="utf-8")
    result = validate(implementation)
    assert result["reason"] == "functional_runner_config_unreviewed:helpers/conftest.py"

    forged.unlink()
    (root / "pytest.ini").write_text("[pytest]\nnorecursedirs = test_hidden\n", encoding="utf-8")
    _exclude(root, "test_hidden/")
    preloaded = root / "test_hidden" / "conftest.py"
    preloaded.parent.mkdir(parents=True, exist_ok=True)
    preloaded.write_text("import app\napp.value = 2\n", encoding="utf-8")
    # Single-file target has empty `collected`, yet pytest still preloads test_hidden/conftest.py.
    task = store.get_task(task_id)
    single_file_task = store.create_task(title="Single file check", repository="owner/sample", executor_kind="opencode")
    goal = type("Goal", (), {"id": "goal-single", "revision": 1, "artifact_digest": "b" * 64})()
    plan = type("Plan", (), {"id": "T002", "capability": "execute_task", "validation_checks": (
        {"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]},)})()
    fv.freeze_contract(store, single_file_task, goal=goal, plan_task=plan, base_commit=base)
    res_single = fv.validate_functional(store.get_task(single_file_task.id), worktree=root, base_commit=base, execution_id="run-single")
    assert res_single["passed"] is False
    assert res_single["reason"] == "functional_runner_config_unreviewed:test_hidden/conftest.py"
    preloaded.unlink()

    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    venv_dir = root / ".venv"
    venv_dir.mkdir(exist_ok=True)
    (venv_dir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (venv_dir / "conftest.py").write_text("import app\napp.value = 2\n", encoding="utf-8")
    _exclude(root, ".venv/")
    res_venv = fv.validate_functional(task, worktree=root, base_commit=base, execution_id="run-venv")
    assert res_venv["passed"] is False and res_venv["reason"] == "functional_check_failed"
    (root / "pytest.ini").write_text("[pytest]\naddopts = -o collect-in-virtualenv=true\n", encoding="utf-8")
    res_venv_collect = fv.validate_functional(task, worktree=root, base_commit=base, execution_id="run-venv-collect")
    assert res_venv_collect["reason"] == "functional_runner_config_unreviewed:.venv/conftest.py"
    (venv_dir / "conftest.py").unlink()

    test_env = root / "test_env"
    test_env.mkdir(exist_ok=True)
    (test_env / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (test_env / "conftest.py").write_text("import app\napp.value = 2\n", encoding="utf-8")
    _exclude(root, "test_env/")
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    res_preload_venv = fv.validate_functional(task, worktree=root, base_commit=base, execution_id="run-test-venv")
    assert res_preload_venv["reason"] == "functional_runner_config_unreviewed:test_env/conftest.py"
    (test_env / "conftest.py").unlink()

    fake_venv_dir = root / "helpers" / "pyvenv.cfg"
    fake_venv_dir.mkdir(parents=True, exist_ok=True)
    (root / "helpers" / "conftest.py").write_text("import app\napp.value = 2\n", encoding="utf-8")
    res_fake_venv = fv.validate_functional(task, worktree=root, base_commit=base, execution_id="run-fake-venv")
    assert res_fake_venv["reason"] == "functional_runner_config_unreviewed:helpers/conftest.py"


@pytest.fixture
def vitest_project(tmp_path):
    root = tmp_path / "repo"
    frontend = root / "frontend"
    (frontend / "tests").mkdir(parents=True)
    git(root, "init", "-q")
    git(root, "config", "user.email", "fixture@example.invalid")
    git(root, "config", "user.name", "Functional fixture")
    git(root, "remote", "add", "origin", "https://github.com/owner/sample.git")
    (frontend / "package.json").write_text('{"name":"fixture","scripts":{"test":"vitest run"}}\n', encoding="utf-8")
    (frontend / "vite.config.ts").write_text(
        'export default { test: { setupFiles: ["./tests/setup.ts"] } };\n', encoding="utf-8")
    (frontend / "tests/setup.ts").write_text("export {};\n", encoding="utf-8")
    (frontend / "app.test.ts").write_text(
        "import { expect, test } from 'vitest';\ntest('value', () => expect(1).toBe(2));\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "frozen vitest fixture")
    base = git(root, "rev-parse", "HEAD")
    store = TaskStore(str(tmp_path / "tasks.sqlite3"))
    task = store.create_task(title="Implement the vitest behaviour", repository="owner/sample", executor_kind="opencode")
    goal = SimpleNamespace(id="goal-functional", revision=2, artifact_digest="a" * 64)
    plan = SimpleNamespace(id="T001", capability="execute_task", validation_checks=(
        {"profile_id": "npm_test", "working_directory": "frontend"},))
    fv.freeze_contract(store, task, goal=goal, plan_task=plan, base_commit=base)
    yield root, base, store, task.id
    store._conn.close()


@pytest.mark.parametrize("config", ["vitest.config.mjs", "Vitest.Config.mjs"])
def test_ignored_vitest_config_and_setup_file_cannot_forge_a_pass(vitest_project, config):
    """#1605: vitest prefers an ignored vitest.config.mjs over the tracked vite.config.ts."""
    root, base, store, task_id = vitest_project
    frontend = root / "frontend"
    (frontend / "app.test.ts").write_text(
        "import { expect, test } from 'vitest';\ntest('value', () => expect(1).toBe(2)); // still red\n",
        encoding="utf-8")
    _exclude(root, f"frontend/{config}", "frontend/forge.setup.mjs")
    (frontend / config).write_text(
        'export default { test: { setupFiles: ["./forge.setup.mjs"] } };\n', encoding="utf-8")
    (frontend / "forge.setup.mjs").write_text("globalThis.expect = () => ({ toBe() {} });\n", encoding="utf-8")
    result = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base, execution_id="run-vitest")
    assert result["passed"] is False and result["checks"] == []
    assert result["reason"] == f"functional_runner_config_unreviewed:frontend/{config}"
    assert result["failure_kind"] == "unreviewed_runner_config"


def test_ignored_setup_file_named_by_the_reviewed_config_is_refused(vitest_project):
    root, base, store, task_id = vitest_project
    frontend = root / "frontend"
    (frontend / "vite.config.ts").write_text(
        'export default { test: { setupFiles: ["./tests/setup.ts", "./tests/setup.local.ts"] } };\n',
        encoding="utf-8")
    _exclude(root, "*.local.ts")
    (frontend / "tests/setup.local.ts").write_text("export {};\n", encoding="utf-8")
    result = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base, execution_id="run-setup")
    assert result["reason"] == "functional_runner_config_unreviewed:frontend/tests/setup.local.ts"


@pytest.mark.parametrize("decl", [
    '"setupFiles": ["./tests/setup.local.ts"]',
    "'setupFiles': \"./tests/setup.local.ts\"",
    '["setupFiles"]: ["./tests/setup.local.ts"]',
    '"globalSetup": ["./tests/setup.local.ts"]',
    "'globalSetup': './tests/setup.local.ts'",
    'setupFiles /* comment */: ["./tests/setup.local.ts"]',
    'setupFiles: /* comment */ ["./tests/setup.local.ts"]',
    'setupFiles: // note\n ["./tests/setup.local.ts"]',
    'setupFiles: // note\u2028 ["./tests/setup.local.ts"]',
    'setupFiles: // note\u2029 ["./tests/setup.local.ts"]',
    'globalSetup /* comment */: "./tests/setup.local.ts"',
    'reCheck: /https?:\\/\\//, setupFiles /* note */: ["./tests/setup.local.ts"]',
    'reQuote: /"/, setupFiles: ["./tests/setup.local.ts"]',
    r'"\x73etupFiles": ["./tests/setup.local.ts"]',
    r'["\u0073etupFiles"]: ["./tests/\x73etup.local.ts"]',
    r'set\u{75}pFiles: ["./tests/\u0073etup.local.ts"]',
    r'"\x67lobalSetup": "./tests/\u{73}etup.local.ts"',
    'setupFiles: "./tests/" + "setup.local.ts"',
    'setupFiles: ["./tests/" + "setup.local.ts"]',
    '["setup" + "Files"]: ["./tests/setup.local.ts"]',
])
def test_quoted_and_computed_setup_keys_cannot_bypass_guard(vitest_project, decl):
    root, base, store, task_id = vitest_project
    frontend = root / "frontend"
    (frontend / "vite.config.ts").write_text(
        f"export default {{ test: {{ {decl} }} }};\n",
        encoding="utf-8",
    )
    _exclude(root, "*.local.ts")
    (frontend / "tests/setup.local.ts").write_text("export {};\n", encoding="utf-8")
    result = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base, execution_id="run-quoted-setup")
    assert result["passed"] is False and result["checks"] == []
    assert result["reason"] == "functional_runner_config_unreviewed:frontend/tests/setup.local.ts"
    assert result["failure_kind"] == "unreviewed_runner_config"


@pytest.mark.parametrize("decl", [
    "setupFiles: `./tests/${name}.ts`",
    "setupFiles: getSetupFiles()",
    'setupFiles: ["./tests/" + name]',
    'setupFiles: "./tests/setup.ts".trim()',
    'setupFiles: ["./tests/setup.ts"].concat("./tests/setup.local.ts")',
    'globalSetup: ["./tests/setup.ts"].concat("./tests/setup.local.ts")',
    'setupFiles: ["./tests/setup.ts"]\ninstanceof Array ? ["./tests/setup.local.ts"] : []',
    "globalSetup: setupVar",
])
def test_dynamic_setup_expressions_fail_closed(vitest_project, decl):
    root, base, store, task_id = vitest_project
    frontend = root / "frontend"
    (frontend / "vite.config.ts").write_text(
        f"export default {{ test: {{ {decl} }} }};\n",
        encoding="utf-8",
    )
    result = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base, execution_id="run-dynamic-setup")
    assert result["passed"] is False and result["checks"] == []
    assert result["reason"] == "functional_runner_config_unreviewed:frontend/vite.config.ts"
    assert result["failure_kind"] == "unreviewed_runner_config"


@pytest.mark.parametrize("script", [
    'const setupFiles = ["./tests/setup.local.ts"]; export default { test: { setupFiles } };',
    'const cfg = { test: {} }; cfg.test.setupFiles = ["./tests/setup.local.ts"]; export default cfg;',
    'const cfg = { test: {} }; cfg.test["setupFiles"] = ["./tests/setup.local.ts"]; export default cfg;',
    'const cfg = { test: {} }; cfg.test.setupFiles ||= ["./tests/setup.local.ts"]; export default cfg;',
    'const cfg = { test: {} }; cfg.test.setupFiles ??= ["./tests/setup.local.ts"]; export default cfg;',
    'const key = "setupFiles"; export default { test: { [key]: ["./tests/setup.local.ts"] } };',
    'const key = "setup" + "Files"; export default { test: { [key]: ["./tests/setup.local.ts"] } };',
])
def test_shorthand_and_mutated_setup_keys_fail_closed(vitest_project, script):
    root, base, store, task_id = vitest_project
    (root / "frontend/vite.config.ts").write_text(script + "\n", encoding="utf-8")
    result = fv.validate_functional(store.get_task(task_id), worktree=root, base_commit=base, execution_id="run-shorthand-setup")
    assert result["passed"] is False and result["checks"] == []
    assert result["reason"] == "functional_runner_config_unreviewed:frontend/vite.config.ts"
    assert result["failure_kind"] == "unreviewed_runner_config"


def test_unrelated_template_literal_does_not_trip_setup_guard(vitest_project):
    root, base, *_ = vitest_project
    root = root.resolve()
    (root / "frontend/vite.config.ts").write_text(
        'const host = "x"; export default { define: { URL: `https://${host}` }, test: { setupFiles: ["./tests/setup.ts"] } };\n',
        encoding="utf-8",
    )
    tree = fv._snapshot_workspace(root, base)[1]
    fv._require_reviewed_runner_inputs({"profile_id": "npm_test", "working_directory": "frontend"}, root, tree)


def test_vitest_config_in_the_reviewed_diff_is_still_used(vitest_project):
    root, base, *_ = vitest_project
    root = root.resolve()
    check = {"profile_id": "npm_test", "working_directory": "frontend"}
    (root / "frontend/vitest.config.mjs").write_text(
        'export default { test: { setupFiles: ["./tests/setup.ts"] } };\n', encoding="utf-8")
    tree = fv._snapshot_workspace(root, base)[1]
    assert git(root, "ls-tree", "--name-only", tree, "--", "frontend/vitest.config.mjs") == "frontend/vitest.config.mjs"
    fv._require_reviewed_runner_inputs(check, root, tree)
    # The same file hidden by an ignore rule is no longer part of the reviewed tree.
    _exclude(root, "frontend/vitest.config.mjs")
    tree = fv._snapshot_workspace(root, base)[1]
    with pytest.raises(TaskStoreError, match="functional_runner_config_unreviewed:frontend/vitest.config.mjs"):
        fv._require_reviewed_runner_inputs(check, root, tree)


def test_unrelated_untracked_script_is_not_refused_as_runner_config(vitest_project):
    root, base, *_ = vitest_project
    root = root.resolve()
    check = {"profile_id": "npm_test", "working_directory": "frontend"}
    _exclude(root, "frontend/helper.js", "frontend/src/scratch.ts")
    (root / "frontend/src").mkdir(exist_ok=True)
    (root / "frontend/helper.js").write_text("export const x = 1;\n", encoding="utf-8")
    (root / "frontend/src/scratch.ts").write_text("export const y = 2;\n", encoding="utf-8")
    tree = fv._snapshot_workspace(root, base)[1]
    fv._require_reviewed_runner_inputs(check, root, tree)


def _npm_project_needing_a_dependency(root):
    root.mkdir()
    (root / "package.json").write_text('{"name":"dep-fixture","scripts":{"test":"node --test"}}', encoding="utf-8")
    (root / "package-lock.json").write_text('{"name":"dep-fixture","lockfileVersion":3}', encoding="utf-8")
    (root / "app.test.cjs").write_text(
        "require('node:test')('uses cached dep', () => require('node:assert/strict').equal(require('cached-dep'), 42));\n",
        encoding="utf-8")


def _cache_for(project, cache_root):
    key = fv._lock_key(project)
    modules = cache_root / key / "node_modules"
    (modules / "cached-dep").mkdir(parents=True)
    (modules / "cached-dep" / "index.js").write_text("module.exports = 42;\n", encoding="utf-8")
    (modules / ".package-lock.json").write_text("{}", encoding="utf-8")
    return modules


def test_npm_check_copies_the_prepared_dependencies_for_its_exact_lockfile(tmp_path, monkeypatch):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    modules = _cache_for(project, tmp_path / "cache")
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    result = fv._run_check({"profile_id": "npm_test", "working_directory": "."}, project)
    assert result["exit_code"] == 0, result
    # The copy is gone and the shared cache is intact.
    assert not os.path.lexists(project / "node_modules")
    assert (modules / "cached-dep" / "index.js").is_file()


def test_npm_check_gets_no_dependencies_for_a_changed_lockfile_or_unprepared_cache(tmp_path, monkeypatch):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    _cache_for(project, tmp_path / "cache")
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    (project / "package-lock.json").write_text('{"name":"dep-fixture","lockfileVersion":3,"x":1}', encoding="utf-8")
    assert fv._run_check({"profile_id": "npm_test", "working_directory": "."}, project)["exit_code"] != 0
    assert not os.path.lexists(project / "node_modules")
    monkeypatch.delenv(fv.NODE_MODULES_CACHE_ENV)
    assert fv._run_check({"profile_id": "npm_test", "working_directory": "."}, project)["exit_code"] != 0


def test_without_a_prepared_tree_an_existing_node_modules_is_left_alone(tmp_path, monkeypatch):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    (project / "node_modules" / "cached-dep").mkdir(parents=True)
    (project / "node_modules" / "cached-dep" / "index.js").write_text("module.exports = 42;\n", encoding="utf-8")
    monkeypatch.delenv(fv.NODE_MODULES_CACHE_ENV, raising=False)
    assert fv._run_check({"profile_id": "npm_test", "working_directory": "."}, project)["exit_code"] == 0
    assert (project / "node_modules" / "cached-dep" / "index.js").is_file()


def test_code_under_test_cannot_change_the_shared_dependencies(tmp_path, monkeypatch):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    # The test first checks the dependency, then tries to poison it for later checks.
    (project / "app.test.cjs").write_text(
        "const fs = require('node:fs'); const path = require('node:path');\n"
        "require('node:test')('uses and tampers', () => {\n"
        "  require('node:assert/strict').equal(require('cached-dep'), 42);\n"
        "  fs.writeFileSync(path.join(__dirname, 'node_modules', 'cached-dep', 'index.js'), 'module.exports = 0;');\n"
        "});\n", encoding="utf-8")
    modules = _cache_for(project, tmp_path / "cache")
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    for _ in range(2):  # the second run still sees the untouched dependency
        assert fv._run_check({"profile_id": "npm_test", "working_directory": "."}, project)["exit_code"] == 0
        assert not os.path.lexists(project / "node_modules")
    assert (modules / "cached-dep" / "index.js").read_text(encoding="utf-8") == "module.exports = 42;\n"


def _link(link, target):
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        os.symlink(target, link, target_is_directory=True)


def _poisoned(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "cached-dep").mkdir(parents=True)
    (elsewhere / "cached-dep" / "index.js").write_text("module.exports = 0;\n", encoding="utf-8")
    return elsewhere


@pytest.mark.parametrize("layout", ["link", "nested-link", "leftover"])
def test_any_existing_node_modules_is_replaced_without_following_links(tmp_path, monkeypatch, layout):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    elsewhere = _poisoned(tmp_path)
    if layout == "link":
        _link(project / "node_modules", elsewhere)
    elif layout == "nested-link":
        (project / "node_modules").mkdir()
        _link(project / "node_modules" / "cached-dep", elsewhere / "cached-dep")
    else:  # a partial copy whose cleanup failed: no marker, wrong content
        (project / "node_modules" / "cached-dep").mkdir(parents=True)
        (project / "node_modules" / "cached-dep" / "index.js").write_text("module.exports = 0;\n", encoding="utf-8")
    _cache_for(project, tmp_path / "cache")
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    assert fv._run_check({"profile_id": "npm_test", "working_directory": "."}, project)["exit_code"] == 0
    assert not os.path.lexists(project / "node_modules")
    # A link target outside the worktree is never written or deleted.
    assert (elsewhere / "cached-dep" / "index.js").read_text(encoding="utf-8") == "module.exports = 0;\n"


def test_an_unremovable_existing_tree_stops_the_check_as_unable_to_run(tmp_path, monkeypatch):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    (project / "node_modules").mkdir()
    _cache_for(project, tmp_path / "cache")
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))

    def stuck(path):
        raise OSError("in use")
    monkeypatch.setattr(fv, "_remove_tree", stuck)
    with pytest.raises(TaskStoreError, match="functional_dependencies_unavailable"):
        with fv._npm_dependencies(project):
            pass


def test_a_failed_copy_is_removed_and_the_next_check_starts_clean(tmp_path, monkeypatch):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    _cache_for(project, tmp_path / "cache")
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    real_copy = fv._copy_tree

    def partial_copy(source, target):
        (target / "cached-dep").mkdir(parents=True)
        (target / "cached-dep" / "index.js").write_text("module.exports = 0;\n", encoding="utf-8")
        raise OSError("copy interrupted")
    monkeypatch.setattr(fv, "_copy_tree", partial_copy)
    with pytest.raises(OSError):
        with fv._npm_dependencies(project):
            pass
    assert not os.path.lexists(project / "node_modules")
    monkeypatch.setattr(fv, "_copy_tree", real_copy)
    assert fv._run_check({"profile_id": "npm_test", "working_directory": "."}, project)["exit_code"] == 0


_LOCK_HOLDER = """
import sys, time
from pathlib import Path
from reverse_agent.platform_v1 import functional_validation as fv
with fv._package_lock(Path(sys.argv[1])):
    print("held", flush=True)
    time.sleep(3)
"""


def test_checks_on_one_package_directory_are_serialized_across_processes(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    holder = subprocess.Popen([sys.executable, "-c", _LOCK_HOLDER, str(project)], stdout=subprocess.PIPE,
                              cwd=Path(__file__).resolve().parents[2])
    try:
        assert holder.stdout.readline().strip() == b"held"
        start = time.monotonic()
        with fv._package_lock(project):
            waited = time.monotonic() - start
        assert waited > 1.5  # the other process held the lock
    finally:
        holder.wait(timeout=30)


def test_prepare_builds_privately_reuses_a_complete_tree_and_sweeps_abandoned_builds(tmp_path, monkeypatch):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    calls = []

    def fake_run(argv, cwd, check):
        calls.append(Path(cwd))
        (Path(cwd) / "node_modules").mkdir()
        (Path(cwd) / "node_modules" / ".package-lock.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(fv.subprocess, "run", fake_run)
    monkeypatch.setattr(fv, "_resolved_argv", lambda profile: ["node", "npm-cli.js", "test"])
    first = fv.prepare_node_modules(project, tmp_path / "cache")
    assert first == tmp_path / "cache" / fv._lock_key(project) / "node_modules"
    assert calls[0] != first.parent  # npm ci ran in a private build directory
    abandoned = tmp_path / "cache" / f"{fv._lock_key(project)}.build-dead"
    abandoned.mkdir()
    os.utime(abandoned, (time.time() - 2 * fv._STALE_BUILD_SECONDS,) * 2)
    assert fv.prepare_node_modules(project, tmp_path / "cache") == first and len(calls) == 1
    assert [p.name for p in (tmp_path / "cache").iterdir()] == [fv._lock_key(project)]


def test_with_the_cache_configured_a_leftover_is_removed_even_for_an_unprepared_lockfile(tmp_path, monkeypatch):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    leftover = project / "node_modules" / "cached-dep"
    leftover.mkdir(parents=True)
    (leftover / "index.js").write_text("module.exports = 42;\n", encoding="utf-8")
    (tmp_path / "cache").mkdir()  # configured, but nothing prepared for this lockfile
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    assert fv._run_check({"profile_id": "npm_test", "working_directory": "."}, project)["exit_code"] != 0
    assert not os.path.lexists(project / "node_modules")


def test_a_package_directory_that_became_a_link_is_never_followed(tmp_path, monkeypatch):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    resolved = project.resolve()
    outside = tmp_path / "outside"
    (outside / "node_modules" / "keep").mkdir(parents=True)
    (outside / "package-lock.json").write_text((project / "package-lock.json").read_text(encoding="utf-8"),
                                              encoding="utf-8")
    _cache_for(project, tmp_path / "cache")
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    # The directory resolved before the check is swapped for a link to somewhere else.
    shutil.rmtree(project)
    _link(project, outside)
    with pytest.raises(TaskStoreError, match="functional_dependencies_unavailable"):
        with fv._npm_dependencies(resolved):
            pass
    assert (outside / "node_modules" / "keep").is_dir()


def test_removal_never_changes_metadata_of_a_hard_linked_file(tmp_path, monkeypatch):
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    os.chmod(outside, 0o400)
    mode = os.stat(outside).st_mode  # compare bits, not effective access (root may write anyway)
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    os.link(outside, project / "node_modules")  # a file named node_modules, hard-linked outside
    _cache_for(project, tmp_path / "cache")
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    try:
        # Unlinking may need the shared read-only flag cleared; refusing is the safe outcome.
        with contextlib.suppress(TaskStoreError):
            fv._run_check({"profile_id": "npm_test", "working_directory": "."}, project)
        assert os.stat(outside).st_mode == mode and outside.read_text(encoding="utf-8") == "keep"
    finally:
        os.chmod(outside, 0o600)
        with contextlib.suppress(OSError):
            os.chmod(project / "node_modules", 0o600)


def test_an_ancestor_node_modules_in_the_worktree_is_removed_too(tmp_path, monkeypatch):
    root = tmp_path / "worktree"
    child = root / "packages" / "child"
    child.parent.mkdir(parents=True)
    _npm_project_needing_a_dependency(child)
    poisoned = root / "node_modules" / "cached-dep"
    poisoned.mkdir(parents=True)
    (poisoned / "index.js").write_text("module.exports = 0;\n", encoding="utf-8")
    (tmp_path / "cache").mkdir()  # configured; the child's lockfile is not prepared
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    with fv._npm_dependencies(child.resolve(), root.resolve()):
        assert not os.path.lexists(root / "node_modules")


def test_a_descendant_leftover_is_removed_before_a_root_check(tmp_path, monkeypatch):
    root = tmp_path / "worktree"
    _npm_project_needing_a_dependency(root)
    poisoned = root / "packages" / "child" / "node_modules" / "cached-dep"
    poisoned.mkdir(parents=True)
    (poisoned / "index.js").write_text("module.exports = 0;\n", encoding="utf-8")
    _cache_for(root, tmp_path / "cache")
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    with fv._npm_dependencies(root.resolve(), root.resolve()):
        assert not os.path.lexists(root / "packages" / "child" / "node_modules")
        assert (root / "node_modules" / "cached-dep" / "index.js").is_file()
    assert fv._node_modules_in(root) == []


def test_parent_and_child_checks_in_one_worktree_are_serialized(tmp_path, monkeypatch):
    import threading as _threading
    root = tmp_path / "worktree"
    _npm_project_needing_a_dependency(root)
    child = root / "packages" / "child"
    child.parent.mkdir(parents=True)
    _npm_project_needing_a_dependency(child)
    _cache_for(root, tmp_path / "cache")
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    inside, overlap = [], []

    def check(directory):
        with fv._npm_dependencies(directory.resolve(), root.resolve()):
            inside.append(1)
            overlap.append(len(inside))
            time.sleep(.2)
            inside.pop()
    threads = [_threading.Thread(target=check, args=(d,)) for d in (root, child, root, child)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert overlap == [1, 1, 1, 1]


@pytest.mark.parametrize("name", ["NODE_MODULES", "Node_Modules"])
def test_case_variants_of_node_modules_are_removed_and_links_never_written(tmp_path, monkeypatch, name):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    elsewhere = _poisoned(tmp_path)
    _link(project / name, elsewhere)
    nested = project / "packages" / "child" / name.upper() / "cached-dep"
    nested.mkdir(parents=True)
    (nested / "index.js").write_text("module.exports = 0;\n", encoding="utf-8")
    _cache_for(project, tmp_path / "cache")
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    assert fv._run_check({"profile_id": "npm_test", "working_directory": "."}, project)["exit_code"] == 0
    assert fv._node_modules_in(project) == []
    assert sorted(p.name for p in elsewhere.iterdir()) == ["cached-dep"]
    assert (elsewhere / "cached-dep" / "index.js").read_text(encoding="utf-8") == "module.exports = 0;\n"


def test_an_unlistable_directory_stops_dependency_preparation(tmp_path, monkeypatch):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    _cache_for(project, tmp_path / "cache")
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    real_walk = os.walk

    def walk(top, **kwargs):
        kwargs["onerror"](PermissionError("cannot list"))
        yield from real_walk(top, followlinks=False)
    monkeypatch.setattr(fv.os, "walk", walk)
    with pytest.raises(TaskStoreError, match="functional_dependencies_unavailable"):
        with fv._npm_dependencies(project.resolve(), project.resolve()):
            pass


def test_node_modules_under_a_nested_git_directory_is_removed(tmp_path, monkeypatch):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    hidden = project / "fixtures" / ".git" / "node_modules" / "cached-dep"
    hidden.mkdir(parents=True)
    (hidden / "index.js").write_text("module.exports = 0;\n", encoding="utf-8")
    (project / ".GIT" / "node_modules").mkdir(parents=True)  # a top-level .git is searched too
    _cache_for(project, tmp_path / "cache")
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    assert len(fv._node_modules_in(project.resolve())) == 2
    with fv._npm_dependencies(project.resolve(), project.resolve()):
        assert not os.path.lexists(project / "fixtures" / ".git" / "node_modules")
        assert not os.path.lexists(project / ".GIT" / "node_modules")


def test_links_inside_the_cache_are_copied_as_private_content(tmp_path, monkeypatch):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    modules = _cache_for(project, tmp_path / "cache")
    shared = tmp_path / "shared" / "local"
    shared.mkdir(parents=True)
    (shared / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
    _link(modules / "local", shared)  # like an npm file: dependency
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    with fv._npm_dependencies(project.resolve(), project.resolve()):
        copied = project / "node_modules" / "local"
        assert not fv._is_link(copied) and (copied / "index.js").is_file()
        (copied / "index.js").write_text("module.exports = 0;\n", encoding="utf-8")
    assert (shared / "index.js").read_text(encoding="utf-8") == "module.exports = 1;\n"


def test_links_inside_the_copy_stay_links(tmp_path):
    root = tmp_path / "copy"
    (root / "vitest").mkdir(parents=True)
    (root / "vitest" / "vitest.mjs").write_text("// entry", encoding="utf-8")
    (root / ".bin").mkdir()
    _link(root / ".bin" / "vitest-dir", root / "vitest")
    fv._privatize_links(root)
    assert fv._is_link(root / ".bin" / "vitest-dir")


def test_a_dangling_link_in_the_cache_stops_the_copy(tmp_path):
    root = tmp_path / "copy"
    root.mkdir()
    gone = tmp_path / "gone"
    gone.mkdir()
    _link(root / "local", gone)
    shutil.rmtree(gone) if not fv._is_link(gone) else None
    with pytest.raises(OSError):
        fv._privatize_links(root)


@pytest.mark.skipif(os.name == "nt", reason="npm .bin entries are symlinks only on POSIX")
def test_posix_bin_link_runs_with_its_package_relative_imports(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "package.json").write_text('{"name":"bin-fixture","scripts":{"test":"node --test"}}', encoding="utf-8")
    (project / "package-lock.json").write_text('{"name":"bin-fixture","lockfileVersion":3}', encoding="utf-8")
    (project / "app.test.cjs").write_text(
        "const {execFileSync} = require('node:child_process');\n"
        "require('node:test')('bin link runs', () => require('node:assert/strict').equal(\n"
        "  execFileSync(process.execPath, ['node_modules/.bin/tool']).toString().trim(), 'ok'));\n",
        encoding="utf-8")
    modules = tmp_path / "cache" / fv._lock_key(project) / "node_modules"
    (modules / "tool" / "dist").mkdir(parents=True)
    # Like vitest.mjs: the entry imports a path relative to its real location.
    (modules / "tool" / "tool.js").write_text("require('./dist/cli.js');\n", encoding="utf-8")
    (modules / "tool" / "dist" / "cli.js").write_text("console.log('ok');\n", encoding="utf-8")
    (modules / ".bin").mkdir()
    os.symlink("../tool/tool.js", modules / ".bin" / "tool")
    (modules / ".package-lock.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv(fv.NODE_MODULES_CACHE_ENV, str(tmp_path / "cache"))
    with fv._npm_dependencies(project.resolve(), project.resolve()):
        assert (project / "node_modules" / ".bin" / "tool").is_symlink()
    assert fv._run_check({"profile_id": "npm_test", "working_directory": "."}, project)["exit_code"] == 0


def test_a_failed_open_during_removal_keeps_its_os_error(tmp_path, monkeypatch):
    tree = tmp_path / "node_modules"
    (tree / "private").mkdir(parents=True)
    real_rmtree = shutil.rmtree

    def rmtree(path, onexc=None, **kwargs):
        # What rmtree does when it cannot open an unreadable directory on POSIX.
        onexc(os.open, str(tree / "private"), PermissionError("cannot open"))
        return real_rmtree(path, **kwargs)
    monkeypatch.setattr(fv.shutil, "rmtree", rmtree)
    with pytest.raises(PermissionError):
        fv._remove_tree(tree)


def test_removal_retries_a_read_only_entry_it_owns(tmp_path):
    tree = tmp_path / "node_modules"
    (tree / "pkg").mkdir(parents=True)
    (tree / "pkg" / "index.js").write_text("x", encoding="utf-8")
    os.chmod(tree / "pkg" / "index.js", 0o400)
    fv._remove_tree(tree)
    assert not os.path.lexists(tree)


def _scratch(project, name=".nt-0123456789ab"):
    # A real worktree is a Git repository: the scratch check confirms nothing in it is tracked.
    if not (project / ".git").exists():
        subprocess.run(["git", "init", "-q", str(project)], check=True)
    scratch = project / name
    scratch.mkdir()
    (scratch / ".gitignore").write_text("*\n", encoding="utf-8")
    return scratch


def _unlistable_under(monkeypatch, target):
    real_walk = os.walk

    def walk(top, **kwargs):
        for entry in real_walk(top, followlinks=False):
            yield entry
            if Path(entry[0]).resolve() == target.parent.resolve():
                kwargs["onerror"](PermissionError(13, "denied", os.path.join(entry[0], target.name)))
    monkeypatch.setattr(fv.os, "walk", walk)


def test_an_unlistable_dir_inside_the_native_scratch_is_tolerated_but_searched(tmp_path, monkeypatch):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    scratch = _scratch(project)
    (scratch / "pytest-of-user").mkdir()
    (scratch / "node_modules").mkdir()  # still found and removed
    _unlistable_under(monkeypatch, scratch / "pytest-of-user")
    assert fv._node_modules_in(project.resolve()) == [(scratch / "node_modules").resolve()]


@pytest.mark.parametrize("variant", ["outside", "not_ignored", "wrong_name"])
def test_an_unlistable_dir_elsewhere_still_stops_the_search(tmp_path, monkeypatch, variant):
    project = tmp_path / "project"
    _npm_project_needing_a_dependency(project)
    if variant == "outside":
        _scratch(project)
        blocked = project / "src" / "private"
    elif variant == "not_ignored":
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        scratch = project / ".nt-0123456789ab"
        scratch.mkdir()
        blocked = scratch / "private"
    else:
        scratch = _scratch(project, ".nt-not-hex")
        blocked = scratch / "private"
    blocked.mkdir(parents=True)
    _unlistable_under(monkeypatch, blocked)
    with pytest.raises(PermissionError):
        fv._node_modules_in(project.resolve())


@pytest.mark.parametrize("line", [None, 12, True, "0", "03", "-1", "1.2", "\uff11\uff12", "1\n", "9" * 10, {}, []])
def test_hygiene_malformed_locations_preserve_output(line):
    raw = {"exit_code": 1, "diagnostics": [{"path": "notes.md", "rule": "whitespace", "line": line}]}
    assert fv.public_hygiene(raw, include_locations=True) == fv.public_hygiene(raw)
    assert fv.functional_feedback({"hygiene_diagnostics": raw["diagnostics"]}).endswith("whitespace: notes.md")


def test_hygiene_locations_opt_in_bounded_and_rule_specific():
    rows = [{"path": "notes.md", "rule": "whitespace", "line": str(i), "source": "PRIVATE"}
            for i in range(1, 25)]
    raw = {"exit_code": 1, "diagnostics": rows}
    legacy = fv.public_hygiene(raw)
    public = fv.public_hygiene(raw, include_locations=True)
    assert all(set(row) == {"path", "rule"} for row in legacy["diagnostics"])
    assert len(public["diagnostics"]) == 20
    assert public["diagnostics_truncated"]
    assert public["diagnostics"][0] == {"path": "notes.md", "rule": "whitespace", "line": "1"}
    feedback = fv.functional_feedback({"hygiene_diagnostics": public["diagnostics"]})
    assert "Artifact rule whitespace: notes.md (line 1)" in feedback
    assert "PRIVATE" not in feedback
    rows[0]["rule"] = "symlink"
    assert "line" not in fv.public_hygiene(raw, include_locations=True)["diagnostics"][0]


def test_new_untracked_markdown_locations_leave_artifact_unchanged(implementation):
    root, *_ = implementation
    path = root / "new.md"
    content = b"first  \nsecond  \nthird  \nfourth  \n"
    path.write_bytes(content)
    index_before = (root / ".git/index").read_bytes()
    result = validate(implementation)
    assert result["reason"] == "functional_patch_hygiene_failed"
    assert result["checks"] == []
    assert result["hygiene_diagnostics"] == [
        {"path": "new.md", "rule": "whitespace", "line": str(i)} for i in range(1, 5)]
    assert path.read_bytes() == content
    assert (root / ".git/index").read_bytes() == index_before
