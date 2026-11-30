"""Binding OpenCode children use a Nerelan-owned data home, not the Owner's."""
import os

import pytest

from reverse_agent.platform_v1 import opencode_executor as oe


def _parent(tmp_path, **extra):
    env = {"PATH": "/bin", "LOCALAPPDATA": str(tmp_path / "local"), "HOME": str(tmp_path / "home"),
           "XDG_DATA_HOME": str(tmp_path / "personal")}
    env.update(extra)
    return env


def _expected(tmp_path):
    if os.name == "nt":
        return os.path.join(str(tmp_path / "local"), "Nerelan", "opencode-data")
    return os.path.join(str(tmp_path / "personal"), "nerelan", "opencode-data")


@pytest.mark.parametrize("build", [
    lambda parent: oe.build_binding_child_env(parent, "{}"),
    lambda parent: oe.build_role_child_env(parent, "{}", "coder"),
    lambda parent: oe.build_role_child_env(parent, "{}", "planner"),
])
def test_binding_child_gets_isolated_data_and_state_home(tmp_path, build):
    child = build(_parent(tmp_path))
    assert child["XDG_DATA_HOME"] == _expected(tmp_path)
    assert child["XDG_STATE_HOME"] == os.path.join(_expected(tmp_path), "state")
    assert child["XDG_DATA_HOME"] != str(tmp_path / "personal")


def test_override_location_is_used_when_absolute(tmp_path):
    target = str(tmp_path / "custom")
    child = oe.build_binding_child_env(_parent(tmp_path, REVERSE_AGENT_OPENCODE_DATA_HOME=target), "{}")
    assert child["XDG_DATA_HOME"] == target


@pytest.mark.parametrize("value", ["relative/dir", "bad\x00value"])
def test_unsafe_override_leaves_opencode_default(tmp_path, value):
    child = oe.build_binding_child_env(_parent(tmp_path, REVERSE_AGENT_OPENCODE_DATA_HOME=value), "{}")
    assert "XDG_DATA_HOME" not in child
    assert "XDG_STATE_HOME" not in child


def test_direct_account_session_keeps_personal_data_home(tmp_path):
    # The account login lives in the personal data directory.
    child = oe.build_role_child_env(_parent(tmp_path), None, "coder")
    assert child["XDG_DATA_HOME"] == str(tmp_path / "personal")
    assert "XDG_STATE_HOME" not in child


def test_no_location_means_no_override(tmp_path):
    child = oe.build_binding_child_env({"PATH": "/bin"}, "{}")
    assert "XDG_DATA_HOME" not in child
