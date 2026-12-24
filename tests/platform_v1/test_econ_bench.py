import importlib.util
import json
import os
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "econ_bench", Path(__file__).resolve().parents[2] / "scripts" / "econ_bench.py")
bench = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bench)


def test_codex_usage_sums_turns_and_separates_cached_input():
    lines = [
        json.dumps({"type": "thread.started"}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 600,
                                                        "output_tokens": 50, "reasoning_output_tokens": 10}}),
        "not json",
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 500, "cached_input_tokens": 400,
                                                        "output_tokens": 20}}),
    ]
    parsed = bench.codex_usage(lines)
    assert parsed["turns"] == 2
    assert parsed["usage"] == {"input_units": 500, "cache_read_units": 1000, "cache_write_units": None,
                               # Only one of the two turns reported reasoning: the total is UNKNOWN.
                               "output_units": 70, "reasoning_units": None}
    assert parsed["list_price_usd"] is None


def test_codex_usage_without_reports_stays_unknown_not_zero():
    parsed = bench.codex_usage([json.dumps({"type": "turn.failed"})])
    assert parsed["turns"] == 0
    assert all(value is None for value in parsed["usage"].values())


def test_claude_usage_maps_fields_and_keeps_missing_ones_unknown():
    parsed = bench.claude_usage({"usage": {"input_tokens": 12, "cache_read_input_tokens": 3000,
                                           "cache_creation_input_tokens": 400, "output_tokens": 90,
                                           "output_tokens_details": {"thinking_tokens": 30}},
                                 "total_cost_usd": 0.42, "num_turns": 7, "is_error": False})
    assert parsed["usage"] == {"input_units": 12, "cache_read_units": 3000, "cache_write_units": 400,
                               "output_units": 90, "reasoning_units": 30}
    assert parsed["list_price_usd"] == 0.42 and parsed["turns"] == 7
    assert bench.claude_usage({})["usage"]["input_units"] is None
    assert bench.claude_usage({"usage": {"input_tokens": True}})["usage"]["input_units"] is None


def test_pytest_counts_reads_the_summary_line():
    assert bench.pytest_counts("..F\n2 passed, 1 failed in 0.3s") == {"passed": 2, "failed": 1, "error": 0, "skipped": 0}
    assert bench.pytest_counts("E\n1 error in 0.1s") == {"passed": 0, "failed": 0, "error": 1, "skipped": 0}
    assert bench.pytest_counts("3 passed, 2 skipped, 1 deselected in 1s")["skipped"] == 2
    assert bench.pytest_counts("") == {"passed": 0, "failed": 0, "error": 0, "skipped": 0}


def test_prompt_names_visible_tests_and_forbids_commits():
    prompt = bench.task_prompt({"statement": "Fix X.", "visible_tests": ["tests/a.py", "tests/b.py"]})
    assert "Fix X." in prompt and "python -m pytest tests/a.py tests/b.py -q" in prompt
    assert "Do not commit" in prompt


def test_frozen_tasks_have_hidden_verifiers_and_merges():
    tasks = bench.load_tasks()
    assert tasks
    for task in tasks.values():
        assert len(task["merge"]) == 40 and task["hidden_tests"]
        assert all(path.startswith("tests/") for path in task["hidden_tests"])


def test_codex_usage_with_a_turn_missing_a_counter_makes_that_counter_unknown():
    lines = [json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 60,
                                                             "output_tokens": 5}}),
             json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 5}})]
    parsed = bench.codex_usage(lines)
    usage = parsed["usage"]
    assert usage["cache_read_units"] is None
    # Cached input cannot be separated without a complete cached total: uncached input is
    # unknown, and the cache-inclusive total is kept under its own name.
    assert usage["input_units"] is None and parsed["input_inclusive_units"] == 200
    assert usage["output_units"] == 10


def test_claude_stream_json_uses_the_final_result_event():
    stdout = "\n".join([json.dumps({"type": "system"}), "garbage",
                        json.dumps({"type": "result", "usage": {"input_tokens": 3}, "num_turns": 2})])
    assert bench.claude_usage(bench.claude_result(stdout))["usage"]["input_units"] == 3
    with pytest.raises(ValueError):
        bench.claude_result(json.dumps({"type": "assistant"}))


def test_outside_paths_reports_commands_and_tool_inputs_outside_the_repo(tmp_path):
    repo = tmp_path / "repo"
    inside = str(repo / "tests" / "a.py")
    outside = str(tmp_path / "hidden" / "t.py")
    events = [
        {"type": "item.completed", "item": {"type": "command_execution",
                                            "command": f"python -m pytest {inside} && type {outside}"}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "input": {"file_path": outside}}]}},
        # Prose and tool output are not access.
        {"type": "item.completed", "item": {"type": "agent_message", "text": str(tmp_path / "prose.txt")}},
    ]
    found = bench.outside_paths("\n".join(json.dumps(event) for event in events), repo)
    assert found == [os.path.normcase(os.path.normpath(outside))]


def test_null_and_host_arms_are_never_run_natively(monkeypatch):
    monkeypatch.setattr(bench.subprocess, "run", lambda *a, **k: pytest.fail("no provider call"))
    for arm in ("null", "nerelan", "nerelan-single", "nerelan-multi"):
        with pytest.raises(SystemExit):
            bench.run({"id": "T", "statement": "x", "visible_tests": ["tests/a.py"]}, arm)


@pytest.mark.parametrize("arm", ["codex", "claude", "claude-opus"])
@pytest.mark.parametrize("entry", ["direct", "run", "all"])
def test_protected_native_launch_stops_before_preparation_quota_or_process(tmp_path, monkeypatch, arm, entry):
    monkeypatch.setattr(bench, "BENCH_HOME", tmp_path)
    task = bench.load_tasks()["T2"]
    target = bench.arm_dir("T2", arm)
    if entry != "all":
        (target / "repo").mkdir(parents=True)
        metadata = {"task": "T2", "arm": arm, "base": "0" * 40, "prompt": bench.task_prompt(task)}
        if entry == "run":
            metadata.update(arm="other", prompt="wrong prompt")
        (target / "meta.json").write_text(json.dumps(metadata), encoding="utf-8")
        (target / "run.json").write_bytes(b'{"accepted_delivery":false}')
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    monkeypatch.setattr(bench, "quota_snapshot", lambda *_: pytest.fail("quota read"))
    monkeypatch.setattr(bench.subprocess, "run", lambda *a, **k: pytest.fail("process started"))
    with pytest.raises(SystemExit, match="benchmark_native_protected_launcher_unavailable"):
        if entry == "direct":
            bench.run(task, arm)
        else:
            bench.main([entry, "--task", "T2", "--arm", arm])
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    if entry == "all":
        assert not target.exists()
    else:
        assert bench.report()[0]["accepted_delivery"] is False


@pytest.mark.parametrize("arm", ["codex", "claude"])
def test_legacy_native_run_still_uses_the_selected_cli(tmp_path, monkeypatch, arm):
    monkeypatch.setattr(bench, "BENCH_HOME", tmp_path)
    target = bench.arm_dir("T1", arm)
    (target / "repo").mkdir(parents=True)
    calls = []

    def execute(argv, **kwargs):
        calls.append((argv[0], kwargs["cwd"]))
        return bench.subprocess.CompletedProcess(argv, 0, stdout=b"{}", stderr=b"")

    monkeypatch.setattr(bench, "quota_snapshot", lambda *_: None)
    monkeypatch.setattr(bench.subprocess, "run", execute)
    assert bench.main(["run", "--task", "T1", "--arm", arm]) == 0
    assert calls == [(arm, target / "repo")]
    assert json.loads((target / "run.json").read_bytes())["exit_code"] == 0


def test_host_receipt_import_keeps_arms_separate_and_preserves_existing_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(bench, "BENCH_HOME", tmp_path)
    receipt = {"task": "T2", "status": "TIMED_OUT", "accepted_delivery": False, "actual_paid_cost_usd": None}
    source = tmp_path / "receipt.json"
    for arm, mode in (("nerelan-single", "single"), ("nerelan-multi", "agent_team")):
        source.write_text(json.dumps({**receipt, "orchestration_mode": mode}), encoding="utf-8")
        assert bench.main(["record", "--task", "T2", "--arm", arm, "--receipt", str(source)]) == 0
    single = bench.arm_dir("T2", "nerelan-single") / "run.json"
    original = single.read_bytes()
    bench.record("T2", "nerelan-single", {**receipt, "orchestration_mode": "single"})
    with pytest.raises(ValueError, match="Existing receipt differs"):
        bench.record("T2", "nerelan-single", {**receipt, "status": "ACCEPT", "orchestration_mode": "single"})
    with pytest.raises(ValueError, match="Existing receipt differs"):
        bench.record("T2", "nerelan-single", {**receipt, "accepted_delivery": 0, "orchestration_mode": "single"})
    with pytest.raises(ValueError, match="Receipt orchestration mode"):
        bench.record("T2", "nerelan-multi", {**receipt, "orchestration_mode": "single"})
    with pytest.raises(ValueError, match="Receipt orchestration mode"):
        bench.record("T2", "nerelan-multi", receipt)
    with pytest.raises(ValueError, match="Receipt must name"):
        bench.record("T2", "nerelan-multi", {**receipt, "orchestration_mode": "agent_team", "task": "T1"})
    with pytest.raises(ValueError, match="Receipt must name"):
        bench.record("T2", "nerelan-multi", {"orchestration_mode": "agent_team"})
    assert single.read_bytes() == original
    rows = {row["arm"]: row for row in bench.report()}
    assert rows["nerelan-single"]["orchestration_mode"] == "single"
    assert rows["nerelan-multi"]["orchestration_mode"] == "agent_team"
    assert all(row["actual_paid_cost_usd"] is None for row in rows.values())
    assert all(row["verify"] is None for row in rows.values())


def test_receipt_import_exposes_only_a_complete_row_even_if_publish_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(bench, "BENCH_HOME", tmp_path)
    receipt = {"task": "T2", "orchestration_mode": "single", "status": "TIMED_OUT"}
    destination = bench.arm_dir("T2", "nerelan-single") / "run.json"

    def refuse_link(staged, path):
        assert path == destination and not path.exists()
        assert json.loads(staged.read_text(encoding="utf-8"))["status"] == "TIMED_OUT"
        raise OSError("publication failed")

    with monkeypatch.context() as patch:
        patch.setattr(bench.os, "link", refuse_link)
        with pytest.raises(OSError, match="publication failed"):
            bench.record("T2", "nerelan-single", receipt)
    assert not list(destination.parent.iterdir())
    bench.record("T2", "nerelan-single", receipt)
    assert json.loads(destination.read_text(encoding="utf-8"))["status"] == "TIMED_OUT"


@pytest.mark.parametrize("returncode,counts,baseline,expected", [
    (0, {"passed": 10, "failed": 0, "error": 0, "skipped": 0}, {"passed": 10, "failed": 0, "error": 0, "skipped": 0}, True),
    # An arm-side skip of verifier tests is not a pass.
    (0, {"passed": 8, "failed": 0, "error": 0, "skipped": 2}, {"passed": 10, "failed": 0, "error": 0, "skipped": 0}, False),
    # Fewer tests ran than the verifier holds.
    (0, {"passed": 8, "failed": 0, "error": 0, "skipped": 0}, {"passed": 10, "failed": 0, "error": 0, "skipped": 0}, False),
    (1, {"passed": 9, "failed": 1, "error": 0, "skipped": 0}, None, False),
    (0, {"passed": 0, "failed": 0, "error": 0, "skipped": 0}, None, False),
])
def test_hidden_pass_requires_every_verifier_test_to_run_and_pass(returncode, counts, baseline, expected):
    assert bench.hidden_passed(returncode, counts, baseline) is expected


def test_test_infrastructure_paths_are_recognised():
    for path in ("conftest.py", "tests/platform_v1/conftest.py", "pytest.ini", "pyproject.toml", "x/site.pth"):
        assert bench._TEST_INFRASTRUCTURE.search(path), path
    for path in ("tests/platform_v1/test_a.py", "reverse_agent/conftest_helpers.py"):
        assert not bench._TEST_INFRASTRUCTURE.search(path), path


def _git(cwd, *args):
    import subprocess
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


def test_verify_reverts_an_arm_conftest_and_uses_the_hidden_tests_from_git(tmp_path, monkeypatch):
    source = tmp_path / "source"
    (source / "tests").mkdir(parents=True)
    _git(source, "init", "-q")
    (source / "mod.py").write_text("def f():\n    return 1\n")
    (source / "tests" / "test_mod.py").write_text("from mod import f\n\ndef test_old():\n    assert f() == 1\n")
    _git(source, "add", "-A")
    _git(source, "commit", "-q", "-m", "base")
    (source / "tests" / "test_mod.py").write_text("from mod import f\n\ndef test_new():\n    assert f() == 2\n")
    (source / "mod.py").write_text("def f():\n    return 2\n")
    _git(source, "commit", "-qam", "solution")
    merge = _git(source, "rev-parse", "HEAD")
    monkeypatch.setattr(bench, "ROOT", source)
    monkeypatch.setattr(bench, "BENCH_HOME", tmp_path / "home")
    task = {"id": "TX", "merge": merge, "statement": "x", "visible_tests": ["tests/test_mod.py"],
            "hidden_tests": ["tests/test_mod.py"]}
    repo = bench.prepare(task, "codex")
    # Nothing of the solution or the verifier is on disk before the arm runs.
    assert "return 1" in (repo / "mod.py").read_text()
    assert "test_old" in (repo / "tests" / "test_mod.py").read_text()
    assert not (tmp_path / "home" / "hidden").exists()
    assert _git(repo, "rev-list", "--count", "HEAD") == "1"
    # The arm "solves" it by skipping every test from a conftest.py.
    (repo / "conftest.py").write_text("import pytest\n\ndef pytest_collection_modifyitems(items):\n"
                                      "    for item in items:\n        item.add_marker(pytest.mark.skip)\n")
    with pytest.raises(SystemExit, match="null arm"):
        bench.verify(task, "codex")
    bench.prepare(task, "null")
    assert bench.verify(task, "null")["hidden_pass"] is False
    # An arm-written pytest.py may not replace the runner.
    (repo / "pytest.py").write_text("import sys\nprint('1 passed in 0.01s')\nsys.exit(0)\n")
    result = bench.verify(task, "codex")
    assert result["infrastructure_reverted"] == ["conftest.py"]
    assert not (repo / "conftest.py").exists()
    assert result["hidden_pass"] is False and result["counts"]["failed"] == 1
    assert "test_new" in (repo / "tests" / "test_mod.py").read_text()


def test_codex_turn_without_usage_makes_every_counter_unknown():
    lines = [json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 60,
                                                             "output_tokens": 5, "reasoning_output_tokens": 1}}),
             json.dumps({"type": "turn.completed"})]
    parsed = bench.codex_usage(lines)
    assert parsed["turns"] == 2
    assert all(value is None for value in parsed["usage"].values())


def test_hidden_pass_needs_a_baseline():
    with pytest.raises(ValueError):
        bench.hidden_passed(0, {"passed": 1, "failed": 0, "error": 0, "skipped": 0}, None)


def test_a_non_discriminating_task_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(bench, "BENCH_HOME", tmp_path)
    null = tmp_path / "runs" / "TX" / "null"
    null.mkdir(parents=True)
    (null / "verify.json").write_text(json.dumps({"hidden_pass": True, "counts": {
        "passed": 3, "failed": 0, "error": 0, "skipped": 0}}))
    arm = tmp_path / "runs" / "TX" / "codex" / "repo"
    arm.mkdir(parents=True)
    _git(arm, "init", "-q")
    (arm / "a.txt").write_text("x")
    _git(arm, "add", "-A")
    _git(arm, "commit", "-qm", "base")
    with pytest.raises(SystemExit, match="does not discriminate"):
        bench.verify({"id": "TX", "merge": "0" * 40, "hidden_tests": []}, "codex")


def test_report_never_reads_an_empty_audit_as_clean(tmp_path, monkeypatch):
    monkeypatch.setattr(bench, "BENCH_HOME", tmp_path)
    for arm, paths in (("codex", []), ("claude", ["c:\\elsewhere"])):
        target = tmp_path / "runs" / "TX" / arm
        target.mkdir(parents=True)
        (target / "run.json").write_text(json.dumps({"task": "TX", "arm": arm, "outside_paths": paths}))
    rows = {row["arm"]: row["contamination"] for row in bench.report()}
    assert rows == {"codex": "unverified", "claude": "suspect"}


def test_cache_unknown_leaves_uncached_input_unknown_and_keeps_the_inclusive_total():
    lines = [json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 5}})]
    parsed = bench.codex_usage(lines)
    assert parsed["usage"]["input_units"] is None
    assert parsed["input_inclusive_units"] == 100


def test_inventory_comes_from_the_reference_when_the_base_cannot_collect(tmp_path, monkeypatch):
    """A verifier importing a name the base lacks errors at collection on the base; a
    correct arm must still pass against the reference solution's full inventory."""
    source = tmp_path / "source"
    (source / "tests").mkdir(parents=True)
    _git(source, "init", "-q")
    (source / "mod.py").write_text("def f():\n    return 1\n")
    (source / "tests" / "test_mod.py").write_text("from mod import f\n\ndef test_old():\n    assert f() == 1\n")
    _git(source, "add", "-A")
    _git(source, "commit", "-q", "-m", "base")
    solution = "def f():\n    return 1\n\ndef g():\n    return 2\n"
    (source / "mod.py").write_text(solution)
    (source / "tests" / "test_mod.py").write_text(
        "from mod import f, g\n\ndef test_f():\n    assert f() == 1\n\n"
        "def test_g():\n    assert g() == 2\n\ndef test_both():\n    assert f() + g() == 3\n")
    _git(source, "commit", "-qam", "solution")
    monkeypatch.setattr(bench, "ROOT", source)
    monkeypatch.setattr(bench, "BENCH_HOME", tmp_path / "home")
    task = {"id": "TY", "merge": _git(source, "rev-parse", "HEAD"), "statement": "x",
            "visible_tests": ["tests/test_mod.py"], "hidden_tests": ["tests/test_mod.py"]}
    bench.prepare(task, "null")
    null = bench.verify(task, "null")
    assert null["hidden_pass"] is False and null["counts"]["error"] == 1
    repo = bench.prepare(task, "codex")
    (repo / "mod.py").write_text(solution)
    result = bench.verify(task, "codex")
    assert result["reference_counts"]["passed"] == 3
    assert result["hidden_pass"] is True
    # A partial solution that passes fewer tests than the reference is not a pass.
    partial = bench.prepare({**task, "id": "TY"}, "claude")
    (partial / "mod.py").write_text("def f():\n    return 1\n\ndef g():\n    return 3\n")
    assert bench.verify(task, "claude")["hidden_pass"] is False


def test_a_cached_reference_inventory_is_reused_only_for_the_same_task(tmp_path, monkeypatch):
    monkeypatch.setattr(bench, "BENCH_HOME", tmp_path)
    target = tmp_path / "reference" / "TZ"
    target.mkdir(parents=True)
    (target / "reference.json").write_text(json.dumps({
        "merge": "a" * 40, "hidden_tests": ["tests/a.py"],
        "counts": {"passed": 5, "failed": 0, "error": 0, "skipped": 0}}))
    assert bench.reference_counts({"id": "TZ", "merge": "a" * 40, "hidden_tests": ["tests/a.py"]})["passed"] == 5
    monkeypatch.setattr(bench, "git", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("recomputed")))
    for changed in ({"merge": "b" * 40, "hidden_tests": ["tests/a.py"]},
                    {"merge": "a" * 40, "hidden_tests": ["tests/a.py", "tests/b.py"]}):
        with pytest.raises(RuntimeError, match="recomputed"):
            bench.reference_counts({"id": "TZ", **changed})


def test_workspace_goes_after_the_stdlib_and_before_installed_packages(tmp_path):
    stdlib, site_dir, user_site = str(tmp_path / "lib"), str(tmp_path / "site"), str(tmp_path / "user")
    path = bench.insert_workspace([stdlib, site_dir, user_site], "WS", [site_dir, user_site])
    assert path == [stdlib, "WS", site_dir, user_site]
    # No site directory on the path: the workspace goes last.
    assert bench.insert_workspace([stdlib], "WS", [site_dir]) == [stdlib, "WS"]


def test_the_trusted_runner_imports_the_workspace_package(tmp_path):
    """End to end: the workspace package is importable through the trusted runner (the
    ordering against an installed copy is covered by the insert_workspace unit test)."""
    import subprocess
    import sys
    repo = tmp_path / "repo"
    (repo / "benchpkg_1927").mkdir(parents=True)
    (repo / "benchpkg_1927" / "__init__.py").write_text("WHERE = 'workspace'\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_where.py").write_text(
        "import benchpkg_1927\n\ndef test_where():\n    assert benchpkg_1927.WHERE == 'workspace'\n")
    proc = subprocess.run(bench.trusted_pytest_command(repo, ["tests/test_where.py"]), cwd=repo,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_a_workspace_module_cannot_replace_an_entry_point_plugin(tmp_path):
    """An arm-written package named like an installed pytest plugin must not load (#1927)."""
    import subprocess
    from importlib.metadata import entry_points
    plugin = next((entry.value.split(":")[0] for entry in entry_points(group="pytest11")
                   if "." in entry.value.split(":")[0]), None)
    if plugin is None:
        pytest.skip("no dotted pytest11 entry-point plugin installed in this interpreter")
    top = plugin.split(".")[0]
    repo = tmp_path / "repo"
    package = repo / top
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    # The forged plugin would skip every test.
    target = repo / (plugin.replace(".", "/") + ".py")
    target.parent.mkdir(parents=True, exist_ok=True)
    (target.parent / "__init__.py").touch()
    target.write_text("import pytest\n\ndef pytest_collection_modifyitems(items):\n"
                      "    for item in items:\n        item.add_marker(pytest.mark.skip)\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_fails.py").write_text("def test_fails():\n    assert False\n")
    proc = subprocess.run(bench.trusted_pytest_command(repo, ["tests/test_fails.py"]), cwd=repo,
                          capture_output=True, text=True, timeout=120)
    assert bench.pytest_counts(proc.stdout)["failed"] == 1, proc.stdout + proc.stderr


def test_workspace_entry_point_metadata_never_registers_a_plugin(tmp_path):
    """An arm-written dist-info declaring a pytest11 plugin must not be discovered (#1927)."""
    import subprocess
    repo = tmp_path / "repo"
    (repo / "forged-1.0.dist-info").mkdir(parents=True)
    (repo / "forged-1.0.dist-info" / "METADATA").write_text("Metadata-Version: 2.1\nName: forged\nVersion: 1.0\n")
    (repo / "forged-1.0.dist-info" / "entry_points.txt").write_text("[pytest11]\nforged = forged_plugin\n")
    (repo / "forged_plugin.py").write_text(
        "import pytest\n\ndef pytest_collection_modifyitems(items):\n"
        "    for item in items:\n        item.add_marker(pytest.mark.skip)\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_fails.py").write_text("def test_fails():\n    assert False\n")
    proc = subprocess.run(bench.trusted_pytest_command(repo, ["tests/test_fails.py"]), cwd=repo,
                          capture_output=True, text=True, timeout=120)
    assert bench.pytest_counts(proc.stdout)["failed"] == 1, proc.stdout + proc.stderr


def test_trusted_args_register_each_plugin_once():
    assert bench.trusted_pytest_args(["a.b", "c", "a.b"], ["t.py", "-q"]) == ["-p", "a.b", "-p", "c", "t.py", "-q"]


def test_report_marks_native_completed_turns_and_host_imports_as_receipt_only(tmp_path, monkeypatch):
    monkeypatch.setattr(bench, "BENCH_HOME", tmp_path)
    stdout = [
        json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 100, "cached_input_tokens": 10, "output_tokens": 0,
        }}),
        json.dumps({"type": "turn.started"}),
        json.dumps({"type": "turn.failed"}),
    ]
    native = {"task": "T1", "arm": "codex", "timed_out": True, **bench.codex_usage(stdout)}
    path = bench.arm_dir("T1", "codex") / "run.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(native), encoding="utf-8")
    host = {"task": "T1", "orchestration_mode": "single",
            "whole_arm_accounting_coverage": "verified", "usage": {"input_units": 0},
            "list_price_usd": None, "actual_paid_cost_usd": None}
    bench.record("T1", "nerelan-single", host)
    host_path = bench.arm_dir("T1", "nerelan-single") / "run.json"
    before = {file: file.read_bytes() for file in (path, host_path)}
    rows = {row["arm"]: row for row in bench.report()}
    assert rows["codex"]["usage"]["input_units"] == 90
    assert rows["codex"]["usage"]["output_units"] == 0
    assert rows["nerelan-single"]["usage"]["input_units"] == 0
    assert rows["nerelan-single"]["list_price_usd"] is None
    assert rows["nerelan-single"]["actual_paid_cost_usd"] is None
    assert all(row["usage_scope"] == "reported_receipt" for row in rows.values())
    assert all(row["whole_arm_accounting_coverage"] == "unverified" for row in rows.values())
    assert {file: file.read_bytes() for file in before} == before


def test_cli_report_does_not_publish_legacy_whole_arm_metrics(tmp_path, monkeypatch):
    from contextlib import redirect_stdout
    from io import StringIO

    monkeypatch.setattr(bench, "BENCH_HOME", tmp_path)
    legacy = {
        "task": "T1", "orchestration_mode": "single",
        "usage_observation_count": 2,
        "usage": {
            "input_units": {"known_total": 110, "unknown_observations": 0, "total": 110},
            "output_units": {"known_total": 0, "unknown_observations": 0, "total": 0},
            "cost_micro_units": {"known_total": 0, "unknown_observations": 2, "total": None},
            "reasoning_units": {"total": 17},
        },
        "cash_savings_fraction": 0.6, "comparable_cash_cost": True,
        "general_savings_claim": True, "list_price_usd": None,
    }
    bench.record("T1", "nerelan-single", legacy)
    path = bench.arm_dir("T1", "nerelan-single") / "run.json"
    before = path.read_bytes()
    out = StringIO()
    with redirect_stdout(out):
        assert bench.main(["report"]) == 0
    row, = json.loads(out.getvalue())
    assert row["whole_arm_accounting_coverage"] == "unverified"
    assert row["usage_scope"] == "reported_receipt"
    assert "不可相加" in row["usage_note"]
    for field, old in legacy["usage"].items():
        projected = row["usage"][field]
        assert projected["total"] is None
        assert projected.get("known_total") is None
        assert projected.get("unknown_observations") == old.get("unknown_observations")
        assert projected["raw_receipt_arithmetic"] == {
            k: v for k, v in old.items() if k in ("total", "known_total")
        }
    assert row["cash_savings_fraction"] is None
    assert row["comparable_cash_cost"] is False
    assert row["general_savings_claim"] is False
    assert row["list_price_usd"] is None
    assert path.read_bytes() == before

@pytest.mark.parametrize("amount", [0, 7, None])
def test_imported_subtotal_is_only_receipt_arithmetic(tmp_path, monkeypatch, amount):
    monkeypatch.setattr(bench, "BENCH_HOME", tmp_path)
    metric = {"known_total": amount, "listed_observations_total": amount}
    bench.record("T1", "nerelan-single", {
        "task": "T1", "orchestration_mode": "single", "usage": {"cost_micro_units": metric},
        "usage_note": "verified", "whole_arm_accounting_coverage": "verified",
    })
    path = bench.arm_dir("T1", "nerelan-single") / "run.json"
    before = path.read_bytes()
    row, = bench.report()
    cost = row["usage"]["cost_micro_units"]
    assert cost["known_total"] is cost["listed_observations_total"] is None
    assert cost["raw_receipt_arithmetic"] == metric
    assert row["whole_arm_accounting_coverage"] == "unverified"
    assert "不代表现金" in row["usage_note"]
    assert path.read_bytes() == before
