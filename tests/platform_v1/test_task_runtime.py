"""Task runtime tests: ExecutorRouter, DeterministicFixtureExecutor, validation."""

import hashlib
import os
import subprocess
import tempfile

import pytest

from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.task_runtime import (
    _APPROVED_VALIDATION_COMMANDS,
    _sanitize_output,
    DeterministicFixtureExecutor,
    ExecutorRuntimeError,
    ExecutorRouter,
    LocalValidationRunner,
    VALIDATION_SURFACE_PATCH_HYGIENE,
    VALIDATION_SURFACE_UNKNOWN,
    validation_command_surface,
)


def test_router_dispatches_fixture_executor() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = TaskStore(":memory:")
        router = ExecutorRouter()
        result = router.dispatch_execute(
            task_id="task-r1",
            store=store,
            executor_kind="deterministic_fixture",
            workspace_root=td,
        )
        assert result.success is True
        assert result.validation_exit_code == 0
        assert result.validation_command_id == "git_diff_check"
        assert result.changed_files
        assert result.workspace
        assert result.execution_id == "exec-task-r1"


def test_disposable_fixture_commits_with_long_git_object_paths_and_lf_content(tmp_path):
    from pathlib import Path
    task_id = "long-object-path-fixture"
    component = "w" * max(20, 226 - len(str(tmp_path)) - len(task_id) - 2)
    workspace = tmp_path / component
    result = DeterministicFixtureExecutor().execute(task_id, TaskStore(":memory:"), workspace_root=str(workspace))
    assert result.success and result.validation_exit_code == 0
    worktree = Path(result.workspace)
    commit = subprocess.check_output(["git", "-C", str(worktree), "rev-parse", "--verify", "HEAD"], text=True).strip()
    assert subprocess.check_output(["git", "-C", str(worktree), "cat-file", "-t", commit], text=True).strip() == "commit"
    object_path = worktree / ".git" / "objects" / commit[:2] / commit[2:]
    assert len(str(object_path)) > 260
    observed_path = Path("\\\\?\\" + str(object_path)) if os.name == "nt" else object_path
    assert observed_path.is_file()
    assert (worktree / "fixture.txt").read_bytes() == (
        b"provider-free task plane fixture\ndeterministic mutation applied\n")
    for name, expected in (("core.longpaths", "true"), ("core.autocrlf", "false"),
                           ("core.hooksPath", os.devnull), ("commit.gpgsign", "false")):
        observed = subprocess.check_output(["git", "-C", str(worktree), "config", "--local", "--get", name], text=True)
        assert observed.strip() == expected


def test_executor_router_create_executor_opencode_returns_open_code_executor() -> None:
    from reverse_agent.platform_v1.opencode_executor import OpenCodeExecutor

    router = ExecutorRouter()
    executor = router.create_executor(
        executor_kind="opencode",
        model_id="sensetime/sensenova-6.7-flash-lite",
        opencode_exe="/fake/opencode",
    )
    assert isinstance(executor, OpenCodeExecutor)
    assert executor._model_id == "sensetime/sensenova-6.7-flash-lite"


def test_router_rejects_unknown_executor_kind() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = TaskStore(":memory:")
        router = ExecutorRouter()
        with pytest.raises(ExecutorRuntimeError):
            router.dispatch_execute(
                task_id="task-r2",
                store=store,
                executor_kind="unknown",
                workspace_root=td,
            )


def test_executor_requires_workspace_root() -> None:
    executor = DeterministicFixtureExecutor()
    with pytest.raises(ExecutorRuntimeError):
        executor.execute("task-r3", TaskStore(":memory:"))


def test_executor_emits_events_via_callback() -> None:
    with tempfile.TemporaryDirectory() as td:
        received: list[dict] = []

        def cb(task_id: str, event: dict) -> None:
            received.append({"task_id": task_id, **event})

        executor = DeterministicFixtureExecutor()
        executor.execute(
            "task-r4",
            TaskStore(":memory:"),
            workspace_root=td,
            event_callback=cb,
        )
        types = [e["type"] for e in received]
        assert "WORKSPACE_READY" in types
        assert "EXECUTOR_FINISHED" in types
        assert "LOCAL_VALIDATED" in types
        assert "VALIDATED" in types


def test_executor_changes_file() -> None:
    with tempfile.TemporaryDirectory() as td:
        executor = DeterministicFixtureExecutor()
        result = executor.execute("task-r5", TaskStore(":memory:"), workspace_root=td)
        paths = [f["path"] for f in result.changed_files]
        assert "fixture.txt" in paths
        modified = next(f for f in result.changed_files if f["path"] == "fixture.txt")
        assert modified["additions"] >= 1


@pytest.mark.parametrize(
    ("text", "budget", "expected"),
    [
        ("", 0, ""),
        ("abc", 0, ""),
        ("abc", 2, "ab"),
        ("abc", 3, "abc"),
        ("abc", 4, "abc"),
        ("中文", 2, ""),
        ("中文", 3, "中"),
        ("中文", 5, "中"),
        ("中文", 6, "中文"),
        ("😀x", 3, ""),
        ("😀x", 4, "😀"),
        ("😀x", 5, "😀x"),
        ("a中😀z", 7, "a中"),
        ("a中😀z", 8, "a中😀"),
        ("\x00a\x00中\x00😀z", 8, "a中😀"),
        ("\x00\x00", 1, ""),
    ],
)
def test_sanitize_output_respects_utf8_byte_budget(text, budget, expected) -> None:
    output = _sanitize_output(text, budget)
    assert output == expected
    assert len(output.encode("utf-8")) <= budget
    assert "\x00" not in output


def test_validation_runner_digests_sanitized_multibyte_output(monkeypatch, tmp_path) -> None:
    stdout = "\x00" + "中" * 1364
    stderr = "😀error"
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 1, stdout, stderr),
    )
    exit_code, output, digest = LocalValidationRunner().run(
        task_id="utf8-budget", command_id="git_diff_check", cwd=str(tmp_path),
    )
    assert exit_code == 1
    assert output == "中" * 1364 + "\n"
    assert len(output.encode("utf-8")) <= 4096
    assert digest == hashlib.sha256(output.encode("utf-8")).hexdigest()


def test_validation_runner_rejects_unknown_command() -> None:
    with tempfile.TemporaryDirectory() as td:
        runner = LocalValidationRunner()
        with pytest.raises(ExecutorRuntimeError):
            runner.run(task_id="t", command_id="not_approved", cwd=td)


def test_validation_runner_runs_git_diff_check() -> None:
    with tempfile.TemporaryDirectory() as td:
        git_init = subprocess.run(
            ["git", "init", "-q"],
            cwd=td,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        assert git_init.returncode == 0
        runner = LocalValidationRunner()
        exit_code, output, digest = runner.run(
            task_id="t",
            command_id="git_diff_check",
            cwd=td,
        )
        assert exit_code == 0
        assert digest
        assert len(digest) == 64


def test_validation_command_surfaces_are_hygiene_only_and_fail_closed() -> None:
    assert set(_APPROVED_VALIDATION_COMMANDS) == {
        "git_diff_check",
        "git_status_porcelain",
    }
    for command_id in _APPROVED_VALIDATION_COMMANDS:
        assert validation_command_surface(command_id) == VALIDATION_SURFACE_PATCH_HYGIENE

    assert validation_command_surface("not_approved") == VALIDATION_SURFACE_UNKNOWN
    assert validation_command_surface(" git_diff_check ") == VALIDATION_SURFACE_UNKNOWN
    assert validation_command_surface(None) == VALIDATION_SURFACE_UNKNOWN


def test_registration_allows_new_executor_kind() -> None:
    router = ExecutorRouter()

    class DummyExecutor:
        def execute(self, task_id, store, *, workspace_root="", event_callback=None):
            from reverse_agent.platform_v1.task_runtime import FixtureExecutorResult

            return FixtureExecutorResult(
                success=True,
                validation_exit_code=0,
                validation_command_id="noop",
                validation_output_digest="x",
                validation_output_summary="",
                changed_files=[],
                workspace="",
                execution_id="exec-dummy",
            )

    router.register("dummy", lambda: DummyExecutor())
    with tempfile.TemporaryDirectory() as td:
        result = router.dispatch_execute(
            task_id="task-r6",
            store=TaskStore(":memory:"),
            executor_kind="dummy",
            workspace_root=td,
        )
        assert result.validation_command_id == "noop"

def test_registration_rejects_duplicate_normalized_kind_and_preserves_factory() -> None:
    router = ExecutorRouter()
    first_factory = lambda: object()
    router.register(" Custom ", first_factory)
    with pytest.raises(ExecutorRuntimeError, match=r"^duplicate_executor_kind:custom$"):
        router.register("CUSTOM", lambda: object())
    assert router._registry["custom"] is first_factory


def test_registration_cannot_shadow_builtin_executor_aliases() -> None:
    router = ExecutorRouter()
    fixture_factory = router._registry["deterministic_fixture"]
    opencode_factory = router._registry["opencode"]
    with pytest.raises(ExecutorRuntimeError, match=r"^duplicate_executor_kind:deterministic_fixture$"):
        router.register(" DETERMINISTIC_FIXTURE ", lambda: object())
    with pytest.raises(ExecutorRuntimeError, match=r"^duplicate_executor_kind:opencode$"):
        router.register(" OpenCode ", lambda: object())
    assert router._registry["deterministic_fixture"] is fixture_factory
    assert router._registry["opencode"] is opencode_factory


def test_explicit_replace_normalizes_existing_kind() -> None:
    router = ExecutorRouter()
    replacement = lambda: object()
    router.replace(" DETERMINISTIC_FIXTURE ", replacement)
    assert router._registry["deterministic_fixture"] is replacement


def test_explicit_replace_rejects_unknown_kind() -> None:
    router = ExecutorRouter()
    with pytest.raises(ExecutorRuntimeError, match=r"^unknown_executor_kind:missing$"):
        router.replace(" Missing ", lambda: object())


def test_normalized_dispatch_lookup_preserves_builtin_fixture() -> None:
    with tempfile.TemporaryDirectory() as td:
        router = ExecutorRouter()
        result = router.dispatch_execute(
            task_id="task-normalized-fixture",
            store=TaskStore(":memory:"),
            executor_kind=" DETERMINISTIC_FIXTURE ",
            workspace_root=td,
        )
    assert result.success is True


def test_normalized_create_executor_lookup_preserves_opencode() -> None:
    from reverse_agent.platform_v1.opencode_executor import OpenCodeExecutor
    router = ExecutorRouter()
    executor = router.create_executor(
        executor_kind=" OpenCode ",
        model_id="sensetime/sensenova-6.7-flash-lite",
        opencode_exe="/fake/opencode",
    )
    assert isinstance(executor, OpenCodeExecutor)


def test_registration_and_replace_reject_empty_kind() -> None:
    router = ExecutorRouter()
    with pytest.raises(ExecutorRuntimeError, match=r"^executor_kind_must_be_non_empty$"):
        router.register("   ", lambda: object())
    with pytest.raises(ExecutorRuntimeError, match=r"^executor_kind_must_be_non_empty$"):
        router.replace("   ", lambda: object())
