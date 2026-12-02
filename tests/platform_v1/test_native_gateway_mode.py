"""Claude Code and Codex on a keyless loopback gateway (Magpie): provider-free checks."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from reverse_agent.model_access.contracts import gateway_anthropic_root, keyless_gateway_base
from reverse_agent.model_access.resources import _executor_ready
from reverse_agent.model_access.store import ModelProfileStore
from reverse_agent.platform_v1.binding_resolver import BindingResolutionError, BindingResolver
from reverse_agent.platform_v1.claude_executor import ClaudeCodeExecutor
from reverse_agent.platform_v1.codex_executor import CodexExecutor, build_codex_argv
from reverse_agent.platform_v1.task_runtime import ExecutorRuntimeError

MAGPIE = {"connection_id": "magpie", "name": "Magpie gateway", "provider": "openai-compatible",
          "executor_provider_id": "openai-compatible", "protocol_family": "openai",
          "base_url": "http://127.0.0.1:3425/v1", "auth_method": "none", "enabled": True,
          "secret_status": "not_applicable", "external_session_status": "not_applicable"}
MODEL = "group/nerelan-glm-5-3"


def _stored(connection):
    return {k: v for k, v in connection.items() if k not in {"secret_status", "external_session_status"}}


@pytest.mark.parametrize("override, expected", [
    ({}, "http://127.0.0.1:3425/v1"),
    ({"base_url": "http://localhost:3425/v1/"}, "http://localhost:3425/v1"),
    ({"base_url": "https://models.example.test/v1"}, None),       # not on this machine
    ({"auth_method": "api_key"}, None),                            # a key belongs to the relay
    ({"executor_provider_id": "codex"}, None),                     # a native login connection
    ({"protocol_family": "anthropic"}, None),
    ({"base_url": 'http://127.0.0.1:3425/v1"x'}, None),            # never a TOML/argv breakout
    ({"base_url": "http://user@127.0.0.1:3425/v1"}, None),
])
def test_keyless_gateway_is_only_a_keyless_loopback_openai_connection(override, expected):
    assert keyless_gateway_base({**MAGPIE, **override}) == expected


def test_anthropic_root_drops_the_openai_version_segment():
    assert gateway_anthropic_root("http://127.0.0.1:3425/v1") == "http://127.0.0.1:3425"
    assert gateway_anthropic_root("http://127.0.0.1:3425") == "http://127.0.0.1:3425"


def _transport(executor_id: str, readiness: str = "managed_login_unavailable", operational: bool = False,
               connection=None, dispatch_block: str = ""):
    # The host reports its paid-subscription verdict (#1743) made with the Owner's declared groups.
    responses = {
        "/api/bindings/gw": {"binding_id": "gw", "name": "gw", "executor_id": executor_id,
                             "connection_id": "magpie", "model_id": MODEL, "enabled": True,
                             "dispatch_block": dispatch_block},
        "/api/connections/magpie": connection or MAGPIE,
        f"/api/executors/{executor_id}": {"executor_id": executor_id, "operational": operational,
                                          "readiness_status": readiness, "cli_available": True},
    }
    return lambda url, timeout, limit: (200, responses.get(urlsplit(url).path))


@pytest.mark.parametrize("executor_id, base", [
    ("claude_code", "http://127.0.0.1:3425"),
    ("codex", "http://127.0.0.1:3425/v1"),
])
def test_resolver_marks_gateway_mode_without_login_or_relay(executor_id, base):
    resolution = BindingResolver(transport=_transport(executor_id)).resolve("gw", task_executor=executor_id)
    assert resolution.gateway_mode is True
    assert resolution.relay_required is False
    assert resolution.base_url == base
    assert resolution.model_id == MODEL


def test_paid_subscription_guard_still_applies_to_gateway_bindings():
    with pytest.raises(BindingResolutionError, match="paid_subscription_gateway"):
        BindingResolver(transport=_transport("claude_code", dispatch_block="provider:claude")).resolve(
            "gw", task_executor="claude_code")


def test_resolver_refuses_gateway_when_cli_is_unavailable():
    with pytest.raises(BindingResolutionError, match="executor_not_operational"):
        BindingResolver(transport=_transport("codex", readiness="cli_unavailable")).resolve(
            "gw", task_executor="codex")


def test_resolver_keeps_remote_keyless_connections_off_native_clis():
    remote = {**MAGPIE, "base_url": "https://models.example.test/v1"}
    with pytest.raises(BindingResolutionError):
        BindingResolver(transport=_transport("codex", connection=remote)).resolve("gw", task_executor="codex")


def test_readiness_counts_the_cli_not_the_login_for_a_gateway():
    executor = {"executor_id": "codex", "operational": False, "readiness_status": "managed_login_unavailable",
                "cli_available": True}
    assert _executor_ready(executor, MAGPIE)
    assert not _executor_ready({**executor, "readiness_status": "cli_unavailable"}, MAGPIE)
    assert not _executor_ready(executor, {**MAGPIE, "base_url": "https://models.example.test/v1"})


@pytest.mark.parametrize("executor_id", ["claude_code", "codex"])
def test_store_accepts_native_bindings_on_the_gateway(executor_id):
    store = ModelProfileStore()
    store.upsert_connection(_stored(MAGPIE))
    store.upsert_binding({"binding_id": f"{executor_id}-gw", "name": "gw", "executor_id": executor_id,
                          "connection_id": "magpie", "model_id": MODEL, "enabled": True})


def test_store_still_refuses_codex_on_a_remote_api_key_connection():
    store = ModelProfileStore()
    store.upsert_connection({**_stored(MAGPIE), "connection_id": "remote", "base_url": "https://models.example.test/v1",
                             "auth_method": "api_key", "api_key": "k"})
    with pytest.raises(ValueError):
        store.upsert_binding({"binding_id": "x", "name": "x", "executor_id": "codex",
                              "connection_id": "remote", "model_id": MODEL, "enabled": True})


def _resolution(executor_id, base):
    return SimpleNamespace(binding_ref="gw", connection_id="magpie", executor_id=executor_id,
                           provider_id="openai-compatible", model_id=MODEL, base_url=base, auth_method="none",
                           external_session_status="not_applicable", relay_required=False,
                           native_endpoint="/chat/completions", gateway_mode=True)


def test_codex_gateway_argv_uses_a_responses_provider_and_no_openai_login(tmp_path):
    argv = build_codex_argv("codex", tmp_path, MODEL, "workspace-write", gateway_base="http://127.0.0.1:3425/v1")
    joined = " ".join(argv)
    assert 'model_provider="nerelan_gateway"' in joined
    assert 'model_providers.nerelan_gateway.base_url="http://127.0.0.1:3425/v1"' in joined
    assert 'model_providers.nerelan_gateway.wire_api="responses"' in joined
    assert 'model_provider="openai"' not in joined
    assert "--ignore-user-config" in argv and "--ephemeral" in argv
    assert argv[argv.index("--model") + 1] == MODEL
    with pytest.raises(ExecutorRuntimeError):
        build_codex_argv("codex", tmp_path, MODEL, "workspace-write", gateway_base="https://example.test/v1")
    with pytest.raises(ExecutorRuntimeError):  # a namespaced id still needs a gateway
        build_codex_argv("codex", tmp_path, MODEL, "workspace-write")


def test_codex_gateway_child_gets_its_own_home(tmp_path):
    parent = {"PATH": "/bin", "LOCALAPPDATA": str(tmp_path), "XDG_DATA_HOME": str(tmp_path),
              "HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / "owner-codex")}
    executor = CodexExecutor(binding_resolution=_resolution("codex", "http://127.0.0.1:3425/v1"),
                             repo_dir=str(tmp_path), base_ref="0" * 40, parent_env=parent)
    env = executor._child_env()
    assert Path(env["CODEX_HOME"]).name == "codex-home"
    assert env["CODEX_HOME"] != str(tmp_path / "owner-codex")
    assert Path(env["CODEX_HOME"]).is_dir()


def test_codex_gateway_needs_the_cli_not_the_login(tmp_path):
    executor = CodexExecutor(binding_resolution=_resolution("codex", "http://127.0.0.1:3425/v1"),
                             repo_dir=str(tmp_path), base_ref="0" * 40, parent_env={},
                             readiness_probe=lambda cli: "managed_login_unavailable")
    executor._require_ready("codex")
    executor._readiness_probe = lambda cli: "cli_incompatible"
    with pytest.raises(ExecutorRuntimeError, match="codex_cli_unavailable"):
        executor._require_ready("codex")


def test_claude_gateway_env_pins_the_model_and_hides_the_owner_login(tmp_path, monkeypatch):
    parent = {"PATH": "/bin", "LOCALAPPDATA": str(tmp_path), "XDG_DATA_HOME": str(tmp_path), "HOME": str(tmp_path),
              "CLAUDE_CONFIG_DIR": str(tmp_path / "owner-claude"), "ANTHROPIC_API_KEY": "must-not-leak"}
    executor = ClaudeCodeExecutor(binding_resolution=_resolution("claude_code", "http://127.0.0.1:3425"),
                                  repo_dir=str(tmp_path), base_ref="0" * 40, parent_env=parent)
    captured = {}

    def fake_execute(self, prepared, store, *, role_context, event_callback=None):
        captured.update(self._child_env())
        return "done"

    monkeypatch.setattr(CodexExecutor, "execute_role_prepared", fake_execute)
    assert executor.execute_role_prepared(None, None, role_context=None) == "done"
    assert captured["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:3425"
    assert captured["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == MODEL
    assert captured["ANTHROPIC_DEFAULT_OPUS_MODEL"] == MODEL
    assert Path(captured["CLAUDE_CONFIG_DIR"]).name == "claude-home"
    assert "ANTHROPIC_API_KEY" not in captured
    assert executor._child_env().get("ANTHROPIC_BASE_URL") is None  # cleared after the run


def test_claude_gateway_review_path_gets_the_same_isolation(tmp_path, monkeypatch):
    parent = {"PATH": "/bin", "LOCALAPPDATA": str(tmp_path), "XDG_DATA_HOME": str(tmp_path), "HOME": str(tmp_path),
              "CLAUDE_CONFIG_DIR": str(tmp_path / "owner-claude")}
    executor = ClaudeCodeExecutor(binding_resolution=_resolution("claude_code", "http://127.0.0.1:3425"),
                                  repo_dir=str(tmp_path), base_ref="0" * 40, parent_env=parent, sandbox="read-only")
    captured = {}

    def fake_review(self, prepared, store, *, task_id, prompt):
        captured.update(self._child_env())
        captured["argv"] = self._argv(SimpleNamespace(cli_path="claude"))
        return "reviewed"

    monkeypatch.setattr(CodexExecutor, "execute_review_prepared", fake_review)
    assert executor.execute_review_prepared(None, None, task_id="t", prompt="p") == "reviewed"
    assert captured["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:3425"
    assert Path(captured["CLAUDE_CONFIG_DIR"]).name == "claude-home"
    assert captured["ANTHROPIC_DEFAULT_SONNET_MODEL"] == MODEL
    assert "--restricted" in captured["argv"]
    assert executor._child_env().get("CLAUDE_CONFIG_DIR") == str(tmp_path / "owner-claude")  # restored after


def test_resource_view_reports_gateway_native_bindings_usable():
    from reverse_agent.model_access.resources import build_resource_view
    store = ModelProfileStore()
    store.upsert_connection(_stored(MAGPIE))
    assert store.compatible_executors("magpie") == ["opencode", "claude_code", "codex"]
    for executor_id in ("opencode", "claude_code", "codex"):
        # A plain id: an undeclared group/... id is held by the paid-subscription guard (#1743).
        store.upsert_binding({"binding_id": f"{executor_id}-gw", "name": "gw", "executor_id": executor_id,
                              "connection_id": "magpie", "model_id": "kimi-k3", "enabled": True})
    for executor_id in ("claude_code", "codex"):
        store.set_native_readiness(executor_id, "managed_login_unavailable")
    view = build_resource_view(store, lambda: {})
    rows = {}

    def collect(node):
        if isinstance(node, dict):
            if "binding_id" in node and "usable" in node:
                rows[node["binding_id"]] = node
            for value in node.values():
                collect(value)
        elif isinstance(node, list):
            for value in node:
                collect(value)

    collect(view)
    assert rows["claude_code-gw"]["usable"] is True
    assert rows["codex-gw"]["usable"] is True


def test_catalog_auto_binding_never_creates_native_gateway_bindings():
    # Routing auto-binds every discovered catalog model ("auto"); native gateway Bindings stay explicit.
    store = ModelProfileStore()
    store.upsert_connection(_stored(MAGPIE))
    result = store.bind_connection_models("magpie", ["kimi-k3", MODEL], "auto")
    assert result["executors"] == ["opencode"]
    assert {b["executor_id"] for b in store.list_bindings_public()} == {"opencode"}
