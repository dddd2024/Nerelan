"""Platform V2 governed, durable multi-Agent control plane.

The package keeps TaskStore as execution truth and adds persistent Goals,
owner-activated autonomous windows, dependency-aware coordination, capability
metadata, and allowlisted Draft publication around mature components.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

from .contracts import (
    ExecutionBinding,
    ExecutionEvidence,
    PlatformAcceptanceResult,
    PlatformWorkItem,
)
# Retain legacy package exports without loading stores and executors for every
# import of a small helper or read-only command.
if TYPE_CHECKING:
    from .control_store import PlatformControlStore
    from .goal_service import GoalService
    from .run_store import TaskStore, TaskStoreError
    from .task_runtime import DeterministicFixtureExecutor, ExecutorRouter as ExecutorRouter

_LAZY_EXPORTS = {
    "DeterministicFixtureExecutor": ".task_runtime",
    "ExecutorRouter": ".task_runtime",
    "GoalService": ".goal_service",
    "PlatformControlStore": ".control_store",
    "TaskStore": ".run_store",
    "TaskStoreError": ".run_store",
}
_LAZY_MODULES = {module[1:] for module in _LAZY_EXPORTS.values()}


def __getattr__(name: str):
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        if name in _LAZY_MODULES:
            return import_module(f".{name}", __name__)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name, __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | _LAZY_EXPORTS.keys() | _LAZY_MODULES)

__all__ = [
    "DeterministicFixtureExecutor",
    "ExecutionBinding",
    "ExecutionEvidence",
    "GoalService",
    "PlatformControlStore",
    "PlatformAcceptanceResult",
    "PlatformWorkItem",
    "TaskStore",
    "TaskStoreError",
]
