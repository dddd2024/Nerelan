"""Trusted-host model profile control for reverse-agent."""

from importlib import import_module as _import_module
from typing import TYPE_CHECKING as _TYPE_CHECKING

from .contracts import Binding, Connection, ExecutorDescriptor, ModelProfile, ProbeResult

if _TYPE_CHECKING:
    from .store import ModelProfileStore

__all__ = [
    "Binding",
    "Connection",
    "ExecutorDescriptor",
    "ModelProfile",
    "ModelProfileStore",
    "ProbeResult",
]


# Preserve attributes previously populated by importing the profile store.
_STORE_SUBMODULES = frozenset({"http_safe", "magpie", "os_vault", "profile_ownership", "store"})


def __getattr__(name: str):
    if name == "ModelProfileStore":
        cls = _import_module(".store", __name__).ModelProfileStore
        globals()[name] = cls
        return cls
    if name in _STORE_SUBMODULES:
        return _import_module(f".{name}", __name__)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(globals().keys() | set(__all__) | _STORE_SUBMODULES)
