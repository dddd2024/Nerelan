"""Cold-process checks for the dependency boundary of the executor registry."""
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


@pytest.mark.parametrize("dispatch", ["independent", "opencode"])
def test_router_loads_only_the_selected_builtin_executor(dispatch):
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
