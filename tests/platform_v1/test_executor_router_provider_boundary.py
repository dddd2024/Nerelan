"""Cold-process checks for the dependency boundary of the executor registry."""
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


@pytest.mark.parametrize("dispatch", ["independent", "opencode"])
def test_router_defers_builtins_and_preserves_opencode_import_closure(dispatch):
    script = textwrap.dedent("""
        import sys

        from reverse_agent.platform_v1.task_runtime import ExecutorRouter

        adapters = {
            "opencode_executor", "opencode_server_transport",
            "codex_executor", "codex_protocol", "claude_executor", "claude_protocol",
        }

        def loaded():
            return {name for name in adapters
                    if f"reverse_agent.platform_v1.{name}" in sys.modules}

        assert not loaded(), loaded()
        router = ExecutorRouter()
        assert not loaded(), loaded()

        if sys.argv[1] == "independent":
            marker = object()

            class IndependentExecutor:
                def execute(self, task_id, store, *, workspace_root, event_callback):
                    assert (task_id, store, workspace_root, event_callback) == (
                        "probe", marker, "fixture-root", None,
                    )
                    return marker

            router.register("independent-probe", IndependentExecutor)
            result = router.dispatch_execute(task_id="probe", store=marker,
                executor_kind="independent-probe", workspace_root="fixture-root")
            assert result is marker
            assert not loaded(), loaded()
        else:
            result = router.create_executor(executor_kind="opencode",
                model_id="vendor/fixture", opencode_exe="/unused/opencode")
            assert type(result).__name__ == "OpenCodeExecutor"
            assert loaded() == {"opencode_executor", "opencode_server_transport"}, loaded()
    """)
    result = subprocess.run([sys.executable, "-c", script, dispatch],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


def test_selected_builtin_missing_dependency_blocks_task(tmp_path):
    script = textwrap.dedent("""
        from pathlib import Path
        import subprocess
        import sys
        from types import SimpleNamespace

        from reverse_agent.platform_v1 import repository_workspace, task_execution
        from reverse_agent.platform_v1.run_store import TaskStore
        from reverse_agent.platform_v1.task_runtime import ExecutorRouter

        db = Path(sys.argv[1])
        source = SimpleNamespace(repo_dir=db.parent)
        task_execution.resolve_repository_workspace = lambda repository: source
        repository_workspace.resolve_repository_workspace = lambda repository: source

        class FixtureBindingResolver:
            def resolve(self, binding_ref, *, task_executor):
                assert (binding_ref, task_executor) == ("fixture-binding", "claude_code")
                return SimpleNamespace(relay_required=False)

        class MissingDependency:
            def find_spec(self, fullname, *args):
                if fullname == "reverse_agent.platform_v1.claude_protocol":
                    raise ModuleNotFoundError("fixture import detail must not be persisted")

        def no_process_start(*args, **kwargs):
            raise AssertionError("fixture must not launch the executor")

        subprocess.Popen = no_process_start
        sys.meta_path.insert(0, MissingDependency())
        store = TaskStore(str(db))
        task = store.create_task(title="Local adapter setup failure", repository="owner/fixture",
            executor_kind="claude_code", branch="1" * 40, binding_ref="fixture-binding")
        router = ExecutorRouter()
        service = task_execution.TaskExecutionService(store=store, router=router,
            binding_resolver=FixtureBindingResolver())
        try:
            result = service.execute(task.id, workspace_root=str(db.parent))
        finally:
            store._conn.close()
            reopened = TaskStore(str(db))
            final = reopened.get_task(task.id)
            assert final.id == task.id and final.execution_id == task.execution_id
            assert final.status == "BLOCKED", (final.status, final.failure_detail)
            assert final.failure_classification == "blocked"
            assert final.failure_detail == "claude_code_adapter_unavailable"
            assert final.validation_exit_code is None and not final.evidence_refs
            assert "fixture import detail" not in repr(final.events)
            reopened._conn.close()
        assert not result.success and result.failure_classification == "blocked"
        assert result.failure_detail == final.failure_detail
        assert type(router.create_executor(executor_kind="deterministic_fixture")).__name__ == "DeterministicFixtureExecutor"
    """)
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path / "router.sqlite3")],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


def test_builtin_factory_import_error_does_not_change_execute_errors(monkeypatch):
    from reverse_agent.platform_v1 import claude_executor
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter, ExecutorRuntimeError

    router = ExecutorRouter()

    def missing_during_construction(**kwargs):
        raise ImportError("fixture constructor dependency")

    monkeypatch.setattr(claude_executor, "ClaudeCodeExecutor", missing_during_construction)
    with pytest.raises(ExecutorRuntimeError, match="^claude_code_adapter_unavailable$"):
        router.create_executor(executor_kind="claude_code")

    class FixtureExecutor:
        def execute(self, *args, **kwargs):
            raise ImportError("fixture execution error")

    monkeypatch.setattr(claude_executor, "ClaudeCodeExecutor", FixtureExecutor)
    with pytest.raises(ImportError, match="^fixture execution error$"):
        router.dispatch_execute(task_id="probe", store=object(), executor_kind="claude_code")

    router.replace("claude_code", missing_during_construction)
    with pytest.raises(ImportError, match="^fixture constructor dependency$"):
        router.create_executor(executor_kind="claude_code")
