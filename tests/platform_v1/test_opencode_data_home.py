"""Binding OpenCode children use a Nerelan-owned data home, not the Owner's."""
import os
from types import SimpleNamespace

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
    lambda parent: oe.build_binding_child_env(parent, "{}", isolate_data_home=True),
    lambda parent: oe.build_role_child_env(parent, "{}", "coder", isolate_data_home=True),
    lambda parent: oe.build_role_child_env(parent, "{}", "planner", isolate_data_home=True),
    lambda parent: oe.build_role_child_env(parent, "{}", "reviewer", isolate_data_home=True),
])
def test_binding_child_gets_isolated_data_and_state_home(tmp_path, build):
    child = build(_parent(tmp_path))
    assert child["XDG_DATA_HOME"] == _expected(tmp_path)
    assert child["XDG_STATE_HOME"] == os.path.join(_expected(tmp_path), "state")
    assert child["XDG_DATA_HOME"] != str(tmp_path / "personal")


def test_override_location_is_used_when_absolute(tmp_path):
    target = str(tmp_path / "custom")
    child = oe.build_binding_child_env(_parent(tmp_path, REVERSE_AGENT_OPENCODE_DATA_HOME=target), "{}",
                                       isolate_data_home=True)
    assert child["XDG_DATA_HOME"] == target


@pytest.mark.parametrize("value", ["relative/dir", "bad\x00value"])
def test_unsafe_override_leaves_opencode_default(tmp_path, value):
    child = oe.build_binding_child_env(_parent(tmp_path, REVERSE_AGENT_OPENCODE_DATA_HOME=value), "{}",
                                       isolate_data_home=True)
    assert "XDG_DATA_HOME" not in child
    assert "XDG_STATE_HOME" not in child


def test_direct_account_session_keeps_personal_data_home(tmp_path):
    # The account login lives in the personal data directory.
    child = oe.build_role_child_env(_parent(tmp_path), None, "coder")
    assert child["XDG_DATA_HOME"] == str(tmp_path / "personal")
    assert "XDG_STATE_HOME" not in child


def test_no_location_means_no_override(tmp_path):
    child = oe.build_binding_child_env({"PATH": "/bin"}, "{}", isolate_data_home=True)
    assert "XDG_DATA_HOME" not in child


@pytest.mark.parametrize("auth_method, isolated", [
    ("api_key", True), ("none", True),
    # These read their login (auth.json) from the personal data directory.
    ("account_login", False), ("external_cli_session", False), ("", False),
])
def test_only_credential_independent_bindings_are_isolated(auth_method, isolated):
    resolution = SimpleNamespace(auth_method=auth_method)
    assert oe.binding_uses_isolated_data_home(resolution) is isolated
    assert oe.binding_uses_isolated_data_home(None) is False


@pytest.mark.parametrize("role", ["planner", "coder", "reviewer"])
def test_account_binding_config_keeps_the_personal_data_home(tmp_path, role):
    child = oe.build_role_child_env(_parent(tmp_path), "{}", role,
                                    isolate_data_home=oe.binding_uses_isolated_data_home(
                                        SimpleNamespace(auth_method="account_login")))
    assert "XDG_DATA_HOME" not in child  # OpenCode falls back to the personal default
    assert "XDG_STATE_HOME" not in child


def test_builders_do_not_isolate_unless_asked(tmp_path):
    assert "XDG_DATA_HOME" not in oe.build_binding_child_env(_parent(tmp_path), "{}")
    assert "XDG_DATA_HOME" not in oe.build_role_child_env(_parent(tmp_path), "{}", "coder")
