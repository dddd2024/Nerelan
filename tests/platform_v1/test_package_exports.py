"""Compatibility and cold-load contract for the platform package."""

import subprocess
import sys
from pathlib import Path


def test_platform_helpers_do_not_initialize_platform_services() -> None:
    check = """
import importlib
import sys
from reverse_agent.platform_v1 import history_pagination
assert history_pagination.__name__.endswith(".history_pagination")
for name in ("control_store", "goal_service", "run_store", "task_runtime"):
    assert f"reverse_agent.platform_v1.{name}" not in sys.modules, name
import reverse_agent.platform_v1 as pkg
for name in ("run_store", "goal_service", "task_runtime", "control_store"):
    assert name in dir(pkg)
    assert getattr(pkg, name) is importlib.import_module(f"reverse_agent.platform_v1.{name}")
"""
    subprocess.run(
        [sys.executable, "-c", check],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
        capture_output=True,
        text=True,
    )


def test_platform_package_keeps_legacy_exports() -> None:
    import reverse_agent.platform_v1 as pkg
    from reverse_agent.platform_v1 import ExecutorRouter
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.goal_service import GoalService
    from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError
    from reverse_agent.platform_v1.task_runtime import (
        DeterministicFixtureExecutor,
    )
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter as ConcreteRouter

    namespace: dict = {}
    exec("from reverse_agent.platform_v1 import *", namespace)
    assert set(namespace) - {"__builtins__"} == {
        "DeterministicFixtureExecutor", "ExecutionBinding", "ExecutionEvidence",
        "GoalService", "PlatformControlStore", "PlatformAcceptanceResult",
        "PlatformWorkItem", "TaskStore", "TaskStoreError",
    }
    assert "ExecutorRouter" in dir(pkg)
    assert ExecutorRouter is ConcreteRouter
    for symbol in (PlatformControlStore, GoalService, TaskStore, TaskStoreError,
                   DeterministicFixtureExecutor):
        assert namespace[symbol.__name__] is symbol
    assert not hasattr(pkg, "UnavailablePlatformAttribute")


def test_durable_mixin_can_be_the_first_platform_store_module() -> None:
    check = """
import importlib
import inspect
import sys
from reverse_agent.platform_v1.run_store_durable import TaskStoreDurableMixin
assert "reverse_agent.platform_v1.run_store" not in sys.modules
from reverse_agent.platform_v1 import TaskStore
from reverse_agent.platform_v1.run_store import _with_store_lock
from reverse_agent.platform_v1.run_store_locking import _with_store_lock as shared_lock
assert _with_store_lock is shared_lock
assert TaskStoreDurableMixin in TaskStore.__mro__
wrapped = [member for member in vars(TaskStoreDurableMixin).values()
           if inspect.isfunction(member) and hasattr(member, "__wrapped__")]
assert len(wrapped) == 11, len(wrapped)
assert all(callable(member.__wrapped__) for member in wrapped)
"""
    subprocess.run(
        [sys.executable, "-c", check],
        cwd=Path(__file__).resolve().parents[2],
        check=True, capture_output=True, text=True,
    )


def test_platform_direct_import_orders_remain_compatible() -> None:
    first_modules = (
        "run_store", "run_store_schema", "run_store_durable",
        "control_store", "goal_service", "task_runtime",
        "durable_execution", "durable_execution_resume",
    )
    for first in first_modules:
        check = f"""
import importlib
pkg = importlib.import_module("reverse_agent.platform_v1")
importlib.import_module("reverse_agent.platform_v1.{first}")
from reverse_agent.platform_v1 import TaskStore, GoalService, ExecutionBinding, ExecutorRouter
from reverse_agent.platform_v1.run_store_durable import TaskStoreDurableMixin
assert TaskStoreDurableMixin in TaskStore.__mro__
assert TaskStore is pkg.run_store.TaskStore
assert GoalService is pkg.goal_service.GoalService
assert ExecutorRouter is pkg.task_runtime.ExecutorRouter
assert ExecutionBinding is importlib.import_module("reverse_agent.platform_v1.contracts").ExecutionBinding
"""
        subprocess.run(
            [sys.executable, "-c", check],
            cwd=Path(__file__).resolve().parents[2],
            check=True, capture_output=True, text=True,
        )
