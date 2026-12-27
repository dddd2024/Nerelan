"""Cold imports and existing exports of the model-access package."""

from pathlib import Path
import subprocess
import sys

import pytest


_ROOT = Path(__file__).resolve().parents[2]


def _cold_python(source, *args):
    completed = subprocess.run(
        [sys.executable, "-B", "-c", source, *args],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("entry", [
    "reverse_agent.model_access.contracts",
    "reverse_agent.platform_v1.model_router",
    "reverse_agent.platform_v1.opencode_executor",
    "reverse_agent.platform_v1.codex_executor",
    "reverse_agent.platform_v1.claude_executor",
])
def test_import_without_mutable_profile_store(entry):
    _cold_python(
        """
from importlib import import_module
import sys

entry = sys.argv[1]
import_module(entry)
package = sys.modules["reverse_agent.model_access"]
heavy = {"magpie", "os_vault", "profile_ownership", "store"}
assert heavy <= set(dir(package))
loaded = {name for name in heavy if f"{package.__name__}.{name}" in sys.modules}
assert not loaded, sorted(loaded)
""",
        entry,
    )


def test_profile_ownership_is_available_before_store_or_star_import():
    _cold_python(
        """
from importlib import import_module
import sys
import reverse_agent.model_access as package

name = f"{package.__name__}.profile_ownership"
assert name not in sys.modules
visible = dir(package)
assert name not in sys.modules
assert getattr(package, "profile_ownership") is import_module(name)
assert "profile_ownership" in visible
assert not any(f"{package.__name__}.{module}" in sys.modules for module in ("store", "magpie", "os_vault"))
"""
    )


def test_public_and_previously_visible_imports_keep_identity():
    _cold_python(
        """
from importlib import import_module
import reverse_agent.model_access as package

expected = [
    "Binding", "Connection", "ExecutorDescriptor", "ModelProfile",
    "ModelProfileStore", "ProbeResult",
]
submodules = ("contracts", "http_safe", "magpie", "os_vault", "provider_identity", "store")
assert package.__all__ == expected
assert set(expected + list(submodules)) <= set(dir(package))
assert not hasattr(package, "__missing_export__")
namespace = {}
exec("from reverse_agent.model_access import *", namespace)
from reverse_agent.model_access import ModelProfileStore
from reverse_agent.model_access.store import ModelProfileStore as direct
assert package.ModelProfileStore is ModelProfileStore is direct
for name in submodules:
    assert getattr(package, name) is import_module(f"{package.__name__}.{name}")
assert set(namespace) - {"__builtins__"} == set(expected)
for name in expected:
    owner = package.store if name == "ModelProfileStore" else package.contracts
    assert namespace[name] is getattr(owner, name)
""",
    )
