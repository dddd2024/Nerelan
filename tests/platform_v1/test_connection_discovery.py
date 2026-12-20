"""One Connection, every model: discovery and bulk binding (provider-free)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import sys
from threading import Event, Thread
import time
from typing import Any

import pytest

from reverse_agent.model_access.contracts import NATIVE_CODEX_CATALOG_BLOCKED
from reverse_agent.model_access.service import discover_connection_models
from reverse_agent.model_access.store import ModelProfileStore


def _connection(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "connection_id": "sense-api", "name": "SenseNova API", "provider": "openai-compatible",
        "base_url": "https://models.example.test/v1", "auth_method": "api_key", "enabled": True,
        "api_key": "connection-master-key",
    }
    payload.update(overrides)
    return payload


def _listing(*ids: str) -> bytes:
    return json.dumps({"data": [{"id": model_id} for model_id in ids]}).encode()


def test_discovery_lists_models_server_side_and_marks_bound_ones():
    store = ModelProfileStore()
    store.upsert_connection(_connection())
    store.upsert_binding({"binding_id": "glm", "name": "GLM", "executor_id": "opencode",
                          "connection_id": "sense-api", "model_id": "glm-5.2", "enabled": True})
    calls = []

    def transport(url, headers, timeout):
        calls.append((url, headers))
        return 200, _listing("glm-5.2", "kimi-k3", "bad id with spaces", "glm-5.2")

    result = discover_connection_models(store=store, connection_id="sense-api", live_enabled=True,
                                        transport=transport)
    assert result["status"] == "discovered"
    assert result["models"] == ["glm-5.2", "kimi-k3"]
    assert result["bound"] == {"glm-5.2": [{"binding_id": "glm", "executor_id": "opencode"}]}
    assert calls == [("https://models.example.test/v1/models",
                      {"Accept": "application/json", "Authorization": "Bearer connection-master-key"})]
    assert "connection-master-key" not in json.dumps(result)


@pytest.mark.parametrize("live,body,status", [
    (False, _listing("x"), "live_probe_disabled"),
    (True, b"not json", "invalid_upstream_response"),
    (True, b'{"object":"list"}', "invalid_upstream_response"),
])
def test_discovery_fails_closed(live, body, status):
    store = ModelProfileStore()
    store.upsert_connection(_connection())
    result = discover_connection_models(store=store, connection_id="sense-api", live_enabled=live,
                                        transport=lambda url, headers, timeout: (200, body))
    assert (result["ok"], result["status"], result["models"]) == (False, status, [])


def test_unknown_or_disabled_connection():
    store = ModelProfileStore()
    assert discover_connection_models(store=store, connection_id="nope", live_enabled=True)["status"] == "not_found"
    store.upsert_connection(_connection(enabled=False))
    assert discover_connection_models(store=store, connection_id="sense-api", live_enabled=True)["status"] == "disabled"


def test_codex_discovery_uses_live_catalog_without_binding_or_claiming_availability():
    store = ModelProfileStore()
    account = store.upsert_connection({
        "connection_id": "chatgpt-account", "name": "Codex", "provider": "codex",
        "base_url": "https://example.invalid", "auth_method": "external_cli_session", "enabled": True,
    })
    assert account["executor_provider_id"] == "codex"
    before = store.list_bindings_public()
    seen = []

    def listing():
        seen.append(True)
        return ["gpt-6.3-astra"]

    disabled = discover_connection_models(store=store, connection_id="chatgpt-account", live_enabled=False,
                                          native_codex_listing=listing)
    assert disabled["status"] == "live_probe_disabled"
    assert seen == []
    live = discover_connection_models(store=store, connection_id="chatgpt-account", live_enabled=True,
                                      native_codex_listing=listing)
    assert seen == [True]
    assert live["models"] == ["gpt-6.3-astra"]
    assert store._routing_catalogs["chatgpt-account"]["models"] == live["models"]
    assert store.list_bindings_public() == before


def test_unavailable_native_catalog_does_not_replace_a_known_observation():
    store = ModelProfileStore()
    store.upsert_connection({
        "connection_id": "chatgpt-account", "name": "Codex", "provider": "codex",
        "base_url": "https://example.invalid", "auth_method": "external_cli_session", "enabled": True,
    })
    store.record_model_catalog("chatgpt-account", ["gpt-6.2-astra"], {})
    result = discover_connection_models(store=store, connection_id="chatgpt-account", live_enabled=True,
                                        native_codex_listing=lambda: None)
    assert result["status"] == "native_catalog_unavailable"
    assert store._routing_catalogs["chatgpt-account"]["models"] == ["gpt-6.2-astra"]


@pytest.mark.parametrize("change", ["second_connection", "changed_identity"])
def test_codex_catalog_ignores_membership_or_identity_changes_during_listing(change):
    store = ModelProfileStore()
    connection = {
        "connection_id": "chatgpt-account", "name": "Codex", "provider": "codex",
        "base_url": "https://example.invalid", "auth_method": "external_cli_session",
        "enabled": True, "account_ref": "codex-first",
    }
    store.upsert_connection(connection)
    store.record_model_catalog(connection["connection_id"], ["gpt-6.2-astra"], {})
    update = {"connection_id": "other-codex"} if change == "second_connection" else {"account_ref": "codex-other"}
    with ThreadPoolExecutor(max_workers=1) as writer:
        def listing():
            # The model store must stay writable while the CLI is running.
            writer.submit(store.upsert_connection, {**connection, **update}).result(timeout=3)
            return ["gpt-6.3-astra"]

        result = discover_connection_models(store=store, connection_id=connection["connection_id"],
                                            live_enabled=True, native_codex_listing=listing)
    assert result["status"] == "native_account_ambiguous"
    assert store._routing_catalogs[connection["connection_id"]]["models"] == ["gpt-6.2-astra"]


@pytest.mark.parametrize("change", ["same", "second_connection", "changed_identity", "repurposed"])
def test_saved_native_catalog_auto_binds_only_for_the_same_sole_account_after_reopen(tmp_path, change):
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    state_path = tmp_path / "model-state.json"
    store = ModelProfileStore(state_path=state_path)
    connection = {"connection_id": "chatgpt-account", "name": "Codex", "provider": "codex",
                  "base_url": "https://example.invalid", "auth_method": "external_cli_session",
                  "enabled": True, "account_ref": "codex-first"}
    store.upsert_connection(connection)
    result = discover_connection_models(store=store, connection_id=connection["connection_id"],
                                        live_enabled=True, native_codex_listing=lambda: ["gpt-6.3-astra"])
    assert result["status"] == "discovered"
    assert not store.list_bindings_public()
    if change == "repurposed":
        store.upsert_connection({**connection, "provider": "openai-compatible", "auth_method": "none"})
    else:
        approved = {"binding_id": "approved", "name": "Approved", "executor_id": "codex",
                    "connection_id": connection["connection_id"], "model_id": "gpt-6.2-astra", "enabled": True}
        store.upsert_binding(approved)
        if change == "second_connection":
            store.upsert_connection({**connection, "connection_id": "other-codex"})
        if change == "changed_identity":
            store.upsert_connection({**connection, "account_ref": "codex-other"})

    host = object.__new__(CombinedTrustedHost)
    host._store = ModelProfileStore(state_path=state_path)
    host._routing_bind_discovered()
    if change == "same":
        [astra] = [row for row in host._store.list_bindings_public() if row["model_id"] == "gpt-6.3-astra"]
        assert (astra["executor_id"], astra["connection_id"], astra["enabled"]) == (
            "codex", connection["connection_id"], True,
        )
        host._routing_bind_discovered()
        assert len(host._store.list_bindings_public()) == 2
    else:
        assert all(row["model_id"] != "gpt-6.3-astra" for row in host._store.list_bindings_public())
        assert "gpt-6.3-astra" not in host._routing_model_metadata()
    if change != "repurposed":
        assert host._store.get_binding_public("approved")["enabled"] is True
    if change == "changed_identity":
        fresh = discover_connection_models(store=host._store, connection_id=connection["connection_id"],
                                           live_enabled=True, native_codex_listing=lambda: ["gpt-6.2-sol"])
        assert fresh["status"] == "discovered"
        host._routing_bind_discovered()
        assert {row["model_id"] for row in host._store.list_bindings_public()} == {"gpt-6.2-astra", "gpt-6.2-sol"}


@pytest.mark.parametrize("transition", ["unchanged", "repurposed", "deleted"])
def test_legacy_native_catalog_never_auto_binds_even_if_the_id_is_reused(tmp_path, transition):
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    state_path = tmp_path / "model-state.json"
    store = ModelProfileStore(state_path=state_path)
    connection = {"connection_id": "chatgpt-account", "name": "Codex", "provider": "codex",
                  "base_url": "https://example.invalid", "auth_method": "external_cli_session"}
    store.upsert_connection(connection)
    state_path.with_name("model_catalog_observations.json").write_text(json.dumps({
        "chatgpt-account": {"status": "discovered", "models": ["gpt-6.3-astra"], "metadata": {}},
    }), encoding="utf-8")
    store = ModelProfileStore(state_path=state_path)
    if transition != "unchanged":
        if transition == "deleted":
            store.delete_connection("chatgpt-account")
            store = ModelProfileStore(state_path=state_path)
        store.upsert_connection({**connection, "provider": "openai-compatible", "auth_method": "none"})
    host = object.__new__(CombinedTrustedHost)
    host._store = ModelProfileStore(state_path=state_path)
    host._routing_bind_discovered()
    assert host._store.list_bindings_public() == []


def test_native_catalog_consumption_locks_connection_authority_through_binding(monkeypatch):
    import threading

    store = ModelProfileStore()
    connection = {"connection_id": "chatgpt-account", "name": "Codex", "provider": "codex",
                  "base_url": "https://example.invalid", "auth_method": "external_cli_session",
                  "account_ref": "codex-first"}
    store.upsert_connection(connection)
    result = discover_connection_models(store=store, connection_id="chatgpt-account", live_enabled=True,
                                        native_codex_listing=lambda: ["gpt-6.3-astra"])
    assert result["status"] == "discovered"
    bind = store.bind_connection_models
    writer_reached = threading.Event()
    writer_done = threading.Event()

    def remap():
        writer_reached.set()
        store.upsert_connection({**connection, "account_ref": "codex-other"})
        writer_done.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        def bind_during_remap(connection_id, models, executor_id, **kwargs):
            if kwargs.get("_native_codex_catalog_binding"):
                executor.submit(remap)
                assert writer_reached.wait(2)
                assert not writer_done.wait(.05)
                assert store.get_connection_public(connection_id)["account_ref"] == "codex-first"
            return bind(connection_id, models, executor_id, **kwargs)

        monkeypatch.setattr(store, "bind_connection_models", bind_during_remap)
        store.bind_discovered_catalog("chatgpt-account")
        assert writer_done.wait(2)
    [created] = store.list_bindings_public()
    assert created["model_id"] == "gpt-6.3-astra" and created["enabled"]
    assert created["dispatch_block"] == NATIVE_CODEX_CATALOG_BLOCKED


@pytest.mark.parametrize("change", ["remap", "second_member", "remap_back"])
def test_auto_codex_binding_needs_fresh_account_catalog_after_authority_changes(tmp_path, change):
    from reverse_agent.platform_v1.binding_resolver import BindingResolutionError, BindingResolver
    from reverse_agent.platform_v1.owner_window import OwnerWindowAdmission, _store_transport, resolve_pool
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    path = tmp_path / "model-state.json"
    connection = {"connection_id": "native", "name": "Native", "provider": "codex",
                  "base_url": "https://example.invalid", "auth_method": "external_cli_session",
                  "account_ref": "account-first"}
    approved = {"binding_id": "approved", "name": "Approved", "executor_id": "codex",
                "connection_id": "native", "model_id": "gpt-6.2-sol", "enabled": True}
    host = object.__new__(CombinedTrustedHost)
    host._store = ModelProfileStore(state_path=path)
    host._store.upsert_connection(connection)
    host._store.upsert_binding(approved)

    def discover(*models):
        result = discover_connection_models(store=host._store, connection_id="native", live_enabled=True,
                                            native_codex_listing=lambda: list(models))
        assert result["status"] == "discovered"
        host._routing_bind_discovered()

    def reopen():
        host._store = ModelProfileStore(state_path=path, executor_detector=lambda: {"codex": "fixture-codex"})
        host._store.set_native_readiness("codex", "managed_login_ready")

    def assert_routes(expected):
        pool, _, skipped = resolve_pool(host._store, {})
        assert {route["binding_ref"] for route in pool} == expected
        assert set(OwnerWindowAdmission(host)._window_bindings()) == expected
        if auto_id not in expected:
            assert f"{auto_id} ({NATIVE_CODEX_CATALOG_BLOCKED})" in skipped
            resolver = BindingResolver(transport=_store_transport(host._store))
            with pytest.raises(BindingResolutionError, match=NATIVE_CODEX_CATALOG_BLOCKED):
                resolver.resolve(auto_id, task_executor="codex")
            with pytest.raises(BindingResolutionError, match=NATIVE_CODEX_CATALOG_BLOCKED):
                host._store.resolve_execution_snapshot(auto_id)

    discover("gpt-6.3-astra", "gpt-6.2-sol")
    auto_id, = (entry["binding_id"] for entry in host._store.list_bindings_public()
                if entry["model_id"] == "gpt-6.3-astra")
    reopen()
    assert_routes({"approved", auto_id})
    if change == "second_member":
        host._store.upsert_connection({**connection, "connection_id": "second", "account_ref": "account-second"})
        reopen()
        assert_routes({"approved"})
        host._store.delete_connection("second")
    else:
        host._store.upsert_connection({**connection, "account_ref": "account-second"})
        reopen()
        assert_routes({"approved"})
        if change == "remap_back":
            host._store.upsert_connection(connection)
    reopen()
    host._routing_bind_discovered()
    assert_routes({"approved"})
    discover("gpt-6.2-sol")
    assert_routes({"approved"})
    discover("gpt-6.3-astra")
    reopen()
    old_id = auto_id
    auto_id, = (entry["binding_id"] for entry in host._store.list_bindings_public()
                if entry["model_id"] == "gpt-6.3-astra")
    assert auto_id != old_id
    with pytest.raises(BindingResolutionError, match="binding_not_found"):
        BindingResolver(transport=_store_transport(host._store)).resolve(old_id, task_executor="codex")
    assert_routes({"approved", auto_id})
    assert len(host._store.list_bindings_public()) == 2
    assert "native_codex_catalog_authority" not in host._store.get_binding_public("approved")


@pytest.mark.parametrize("source", ["cache", "history"])
def test_native_availability_follows_only_the_listed_generation(tmp_path, source):
    import sqlite3
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from reverse_agent.platform_v1.model_availability import AvailabilityCache
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    host = object.__new__(CombinedTrustedHost)
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE tasks(id, execution_id, binding_ref, status, failure_classification, "
               "failure_detail, failure_at, updated_at)")
    host._task_store = SimpleNamespace(_conn=db)
    path = tmp_path / "profiles.json"
    connection = {"connection_id": "native", "name": "Native", "provider": "codex",
                  "base_url": "https://example.invalid", "auth_method": "external_cli_session"}
    model = "gpt-6.3-astra"

    def reopen_and_list():
        host._store = ModelProfileStore(state_path=path)
        host._availability_cache = AvailabilityCache(tmp_path / "cache.json" if source == "cache" else None)
        discover_connection_models(store=host._store, connection_id="native", live_enabled=True,
                                   native_codex_listing=lambda: [model])
        host._routing_bind_discovered()
        return next(b for b in host._store.list_bindings_public() if b["model_id"] == model)

    def availability(binding, *, replay=True):
        return host._routing_availability(binding, host._store.get_connection_public("native"),
                                          allow_paid=False, cost_class="subscription", probe_allowed=False,
                                          runnable=False, history=None if replay else ())

    def complete(binding):
        stamp = datetime.now(timezone.utc)
        db.execute("INSERT INTO tasks VALUES (?, '', ?, 'COMPLETED', '', '', '', ?)",
                   (stamp.isoformat(), binding["binding_id"], stamp.isoformat()))
        result = availability(binding)
        assert (result["state"], result["reason"], result["observed_at"]) == (
            "AVAILABLE", "verified_request", stamp.timestamp())
        return result

    host._store = ModelProfileStore(state_path=path)
    host._store.upsert_connection({**connection, "account_ref": "first"})
    first = reopen_and_list()
    evidence = complete(first)
    host._store.upsert_connection({**connection, "account_ref": "first", "name": "Renamed"})
    same = reopen_and_list()
    assert same["binding_id"] == first["binding_id"]
    assert availability(same, replay=source == "history") == evidence

    old_history = host._routing_availability_history()[first["binding_id"]]
    host._store.upsert_connection({**connection, "account_ref": "second"})
    assert availability(first)["state"] == "UNKNOWN"
    assert availability(host._store.get_binding_public(first["binding_id"]))["state"] == "UNKNOWN"
    second = reopen_and_list()
    result = availability(second, replay=source == "history")
    assert (result["state"], result["reason"]) == ("UNKNOWN", "unverified")
    assert second["binding_id"] != first["binding_id"]
    assert host._routing_availability(
        second, host._store.get_connection_public("native"), allow_paid=False, cost_class="subscription",
        probe_allowed=False, runnable=False, history=old_history,
    )["state"] == "UNKNOWN"
    evidence = complete(second)
    assert availability(reopen_and_list(), replay=source == "history") == evidence
    host._store.upsert_binding({**second, "enabled": False})
    host._store.upsert_connection({**connection, "account_ref": "first"})
    returned = reopen_and_list()
    assert returned["binding_id"] not in {first["binding_id"], second["binding_id"]}
    assert not returned["enabled"]
    assert availability(returned)["state"] == "UNKNOWN"
    db.close()


def test_auto_codex_binding_resolution_rechecks_scope_after_connection_read():
    from reverse_agent.platform_v1.binding_resolver import BindingResolutionError, BindingResolver
    from reverse_agent.platform_v1.owner_window import _store_transport

    store = ModelProfileStore(executor_detector=lambda: {"codex": "fixture-codex"})
    store.set_native_readiness("codex", "managed_login_ready")
    connection = {"connection_id": "native", "name": "Native", "provider": "codex",
                  "base_url": "https://example.invalid", "auth_method": "external_cli_session",
                  "account_ref": "account-first"}
    store.upsert_connection(connection)

    def list_for_current_account():
        result = discover_connection_models(store=store, connection_id="native", live_enabled=True,
                                            native_codex_listing=lambda: ["gpt-6.3-astra"])
        assert result["status"] == "discovered"
        store.bind_discovered_catalog("native")

    list_for_current_account()
    [binding] = store.list_bindings_public()
    transport = _store_transport(store)
    reads = []

    def remap_during_resolution(url, timeout, limit):
        reads.append(url)
        if "/api/connections/" in url:
            store.upsert_connection({**connection, "account_ref": "account-second"})
            list_for_current_account()
        return transport(url, timeout, limit)

    resolver = BindingResolver(transport=remap_during_resolution)
    with pytest.raises(BindingResolutionError, match="binding_not_found"):
        resolver.resolve(binding["binding_id"], task_executor="codex")
    assert sum("/api/bindings/" in url for url in reads) == 2
    [fresh] = store.list_bindings_public()
    assert fresh["binding_id"] != binding["binding_id"]
    assert BindingResolver(transport=transport).resolve(
        fresh["binding_id"], task_executor="codex",
    ).model_id == "gpt-6.3-astra"


def test_codex_catalog_poll_reuses_routing_observation(monkeypatch, tmp_path):
    from reverse_agent.model_access import codex_catalog
    from reverse_agent.platform_v1.run_store import TaskStore
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    store = ModelProfileStore()
    store.upsert_connection({
        "connection_id": "chatgpt-account", "name": "Codex", "provider": "codex",
        "base_url": "https://example.invalid", "auth_method": "external_cli_session", "enabled": True,
    })
    store.set_native_readiness("codex", "managed_login_ready")
    seen = []

    def listing(*, timeout, prefer_default=False):
        seen.append((timeout, prefer_default))
        return ["gpt-6.3-astra"]

    task_store = TaskStore(db_path=str(tmp_path / "tasks.sqlite3"))
    host = CombinedTrustedHost(store=store, task_store=task_store)
    monkeypatch.setattr(codex_catalog, "list_chatgpt_models", listing)
    monkeypatch.delenv("REVERSE_AGENT_CODEX_ENABLED", raising=False)
    monkeypatch.delenv("REVERSE_AGENT_MODEL_CONTROL_LIVE", raising=False)
    host._refresh_native_codex_catalog()
    assert seen == []
    monkeypatch.setenv("REVERSE_AGENT_CODEX_ENABLED", "1")
    host._refresh_native_codex_catalog()
    host._refresh_native_codex_catalog()
    assert seen == [(8, True)]
    host._routing_bind_discovered()
    assert any(b["model_id"] == "gpt-6.3-astra" and b["executor_id"] == "codex"
               for b in store.list_bindings_public())
    task_store._conn.close()


@pytest.mark.parametrize("account_type,expected", [("chatgpt", ["gpt-6.3-astra", "gpt-6.2-sol"]), ("apiKey", None)])
def test_codex_catalog_uses_read_only_app_server_protocol(monkeypatch, tmp_path, account_type, expected):
    from reverse_agent.model_access import codex_catalog

    (tmp_path / "app-server").write_text(f"""
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    method = msg["method"]
    if method == "initialized":
        continue
    params = msg.get("params") or {{}}
    if method == "initialize":
        result = {{}}
    elif method == "account/read" and params == {{"refreshToken": False}}:
        result = {{"account": {{"type": {account_type!r}}}}}
    elif method == "model/list" and {account_type!r} == "chatgpt":
        assert params["includeHidden"] is False
        if "cursor" not in params:
            result = {{"data": [{{"model": "gpt-6.3-astra"}}, {{"model": "hidden", "hidden": True}}],
                       "nextCursor": "next"}}
        else:
            assert params["cursor"] == "next"
            result = {{"data": [{{"model": "gpt-6.2-sol"}}, {{"model": "bad model"}}]}}
    else:
        raise SystemExit("unexpected method")
    print(json.dumps({{"id": msg["id"], "result": result}}), flush=True)
""", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(codex_catalog, "resolve_codex_cli", lambda exe: sys.executable)
    assert codex_catalog.list_chatgpt_models() == expected


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object regression")
def test_codex_catalog_timeout_reaps_a_descendant_holding_stdout(monkeypatch, tmp_path):
    from reverse_agent.model_access import codex_catalog

    child = "from pathlib import Path; import time; Path('child-started').touch(); time.sleep(7)"
    (tmp_path / "app-server").write_text(
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}], stdin=subprocess.DEVNULL, close_fds=False)\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(codex_catalog, "resolve_codex_cli", lambda exe: sys.executable)
    stop = codex_catalog.stop_and_confirm
    confirmed = []

    def record_cleanup(proc, job):
        assert job is not None
        confirmed.append(stop(proc, job))
        return confirmed[-1]

    monkeypatch.setattr(codex_catalog, "stop_and_confirm", record_cleanup)
    started = time.monotonic()
    assert codex_catalog.list_chatgpt_models(timeout=2) is None
    assert (tmp_path / "child-started").exists()
    assert confirmed == [True]
    assert time.monotonic() - started < 5


def test_bind_all_creates_once_and_reuses_existing():
    store = ModelProfileStore()
    store.upsert_connection(_connection())
    first = store.bind_connection_models("sense-api", ["glm-5.2", "kimi-k3", "glm-5.2"], "opencode")
    assert first["reused"] == [] and len(first["created"]) == 2
    bindings = {b["binding_id"]: b for b in store.list_bindings_public()}
    assert {bindings[b]["model_id"] for b in first["created"]} == {"glm-5.2", "kimi-k3"}
    assert all(bindings[b]["enabled"] and bindings[b]["executor_id"] == "opencode" for b in first["created"])
    again = store.bind_connection_models("sense-api", ["kimi-k3", "deepseek-v4"], "opencode")
    assert again["reused"] == [b for b in first["created"] if bindings[b]["model_id"] == "kimi-k3"]
    assert len(again["created"]) == 1


@pytest.mark.parametrize("model_ids,executor,error", [
    ([], "opencode", "bind_models_model_ids_invalid"),
    ("glm", "opencode", "bind_models_model_ids_invalid"),
    (["glm"], "", "bind_models_executor_required"),
])
def test_bind_all_validates_input(model_ids, executor, error):
    store = ModelProfileStore()
    store.upsert_connection(_connection())
    with pytest.raises(ValueError, match=error):
        store.bind_connection_models("sense-api", model_ids, executor)


def test_bind_all_keeps_native_connection_rules():
    store = ModelProfileStore()
    store.upsert_connection(_connection())
    with pytest.raises(ValueError):
        store.bind_connection_models("sense-api", ["sonnet"], "claude_code")  # API key cannot feed a native CLI


def test_anthropic_connections_list_models_under_v1():
    store = ModelProfileStore()
    store.upsert_connection(_connection(connection_id="sense-anthropic", provider="anthropic-compatible",
                                        base_url="https://token.sensenova.cn"))
    calls = []

    def transport(url, headers, timeout):
        calls.append(url)
        return 200, _listing("glm-5.2")

    result = discover_connection_models(store=store, connection_id="sense-anthropic", live_enabled=True,
                                        transport=transport)
    assert calls == ["https://token.sensenova.cn/v1/models"] and result["models"] == ["glm-5.2"]


def test_one_key_binds_every_compatible_executor_automatically():
    store = ModelProfileStore()
    store.upsert_connection(_connection(connection_id="sense", provider="litellm-proxy",
                                        base_url="https://token.sensenova.cn/v1"))
    connection = store.get_connection_public("sense")
    assert connection["protocol_family"] == "openai"
    assert connection["anthropic_base_url"] == "https://token.sensenova.cn"  # known host: filled in automatically
    assert store.compatible_executors("sense") == ["opencode", "claude_code"]
    result = store.bind_connection_models("sense", ["glm-5.2"], "auto")
    assert result["executors"] == ["opencode", "claude_code"]
    assert sorted(result["created"]) == ["sense-glm-5.2", "sense-glm-5.2-claude_code"]
    snapshot = store.resolve_execution_snapshot("sense-glm-5.2-claude_code")
    assert (snapshot.base_url, snapshot.protocol_family) == ("https://token.sensenova.cn", "anthropic")
    opencode = store.resolve_execution_snapshot("sense-glm-5.2")
    assert (opencode.base_url, opencode.protocol_family) == ("https://token.sensenova.cn/v1", "openai")


def test_unknown_hosts_get_no_implicit_anthropic_endpoint_but_accept_an_explicit_one():
    store = ModelProfileStore()
    store.upsert_connection(_connection())
    assert store.get_connection_public("sense-api")["anthropic_base_url"] is None
    assert store.compatible_executors("sense-api") == ["opencode"]
    store.upsert_connection(_connection(anthropic_base_url="https://models.example.test/anthropic"))
    assert store.compatible_executors("sense-api") == ["opencode", "claude_code"]


def test_a_new_anthropic_endpoint_cannot_reuse_the_stored_key():
    store = ModelProfileStore()
    store.upsert_connection(_connection())
    without_key = {k: v for k, v in _connection().items() if k != "api_key"}
    with pytest.raises(ValueError, match="authority-bearing"):
        store.upsert_connection({**without_key, "anthropic_base_url": "https://elsewhere.example.test/anthropic"})
    assert store.get_connection_public("sense-api")["anthropic_base_url"] is None
    store.upsert_connection(_connection(anthropic_base_url="https://models.example.test/anthropic",
                                        api_key="replacement-key"))
    # Re-saving the same endpoint, or a known host's derived one, keeps the stored key.
    store.upsert_connection({**without_key, "name": "Renamed",
                             "anthropic_base_url": "https://models.example.test/anthropic"})
    assert store.get_connection_public("sense-api")["credential_configured"] is True
    store.upsert_connection(_connection(connection_id="sense", base_url="https://token.sensenova.cn/v1"))
    store.upsert_connection({**without_key, "connection_id": "sense", "base_url": "https://token.sensenova.cn/v1",
                             "name": "Renamed"})
    assert store.get_connection_public("sense")["anthropic_base_url"] == "https://token.sensenova.cn"


def test_collection_create_serializes_duplicate_ids_and_preserves_existing_bindings(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from reverse_agent.model_access.service import _ModelControlHandler

    path = tmp_path / "profiles.json"
    store = ModelProfileStore(state_path=path)
    cid = "openai-compatible-example.invalid-team-a"
    barrier = Barrier(2)

    def request(endpoint, *, compete=False, edit=False):
        handler = _ModelControlHandler.__new__(_ModelControlHandler)
        handler.store = store
        handler.headers = {}
        handler.path = "/api/connections" + (f"/{cid}" if edit else "")
        handler._read_json = lambda: dict(connection_id=cid, name="Demo", provider="openai-compatible",
                                          base_url=f"https://example.invalid/{endpoint}", auth_method="none")
        responses = []
        handler._send_json = lambda status, body: responses.append((status, body))
        if compete:
            barrier.wait(timeout=5)
        (handler.do_PUT if edit else handler.do_POST)()
        return responses[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda endpoint: request(endpoint, compete=True), ["team-a", "team/a"]))
    assert sorted(status for status, _ in results) == [201, 409]
    original, = (body for status, body in results if status == 201)
    store.bind_connection_models(cid, ["demo"], "opencode")
    bindings = store.list_bindings_public()
    assert len(bindings) == 1
    assert request("another") == (409, {"error": "connection_id_already_exists"})
    reopened = ModelProfileStore(state_path=path)
    assert reopened.get_connection_public(cid) == original
    assert reopened.list_bindings_public() == bindings
    assert request("edited", edit=True)[0] == 200
    assert store.get_connection_public(cid)["base_url"] == "https://example.invalid/edited"


@pytest.mark.parametrize("scenario", [
    "current", "stale", "stale_rediscovered", "between_reads", "mid_read", "rediscovered", "explicit",
    "before_sql", "after_staging", "after_staging_full", "final_permit", "competing_writer",
    "valid_hold_then_remap", "legacy_hold_then_remap", "aba", "pool_hold", "pool_remap",
])
def test_coordinator_claim_respects_native_catalog_account(tmp_path, monkeypatch, scenario):
    from reverse_agent.platform_v1.autonomy import AutonomyService
    from reverse_agent.platform_v1.binding_resolver import BindingResolutionError
    from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.run_store import TaskStore
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost
    from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator

    host = object.__new__(CombinedTrustedHost)
    host._store = profiles = ModelProfileStore(state_path=tmp_path / "profiles.json")
    host._task_store = store = TaskStore(tmp_path / "tasks.sqlite3")
    host._control_store = control = PlatformControlStore(store, catalog_hold_current=profiles.native_codex_hold_current)
    connection = {"connection_id": "native", "name": "Native", "provider": "codex",
                  "base_url": "https://example.invalid", "auth_method": "external_cli_session",
                  "account_ref": "account-first"}
    model = "gpt-6.3-astra"

    def discover():
        catalog = discover_connection_models(store=profiles, connection_id="native", live_enabled=True,
                                              native_codex_listing=lambda: [model])
        assert catalog["status"] == "discovered"
        profiles.bind_discovered_catalog("native")
        return next(b["binding_id"] for b in profiles.list_bindings_public() if b["model_id"] == model)

    def remap():
        profiles.upsert_connection({**connection, "account_ref": "account-second"})

    profiles.upsert_connection(connection)
    old_ref = discover()
    binding_ref = old_ref
    if scenario in {"stale", "stale_rediscovered", "rediscovered", "explicit"}:
        remap()
    if scenario in {"stale_rediscovered", "rediscovered"}:
        new_ref = discover()
        assert new_ref != old_ref
        if scenario == "rediscovered":
            binding_ref = new_ref
    elif scenario == "explicit":
        binding_ref = "explicit"
        profiles.upsert_binding({"binding_id": binding_ref, "name": "Approved",
                                 "connection_id": "native", "executor_id": "codex",
                                 "model_id": "gpt-6.2-sol", "enabled": True})

    if scenario == "between_reads":
        list_bindings = profiles.list_bindings_public

        def list_before_remap():
            bindings = list_bindings()
            remap()
            return bindings

        monkeypatch.setattr(profiles, "list_bindings_public", list_before_remap)

    now = time.time()
    readings = {account: {"account_ref": account, "source": "official", "observed_at": now,
                          "windows": [{"window": name, "used_percent": used, "resets_at": now + 3600,
                                       "capacity_units": {"low": 100_000_000}}
                                      for name in ("five_hour", "weekly")]}
                for account, used in (("account-first", 5), ("account-second", 15))}
    full = scenario in {"after_staging_full", "valid_hold_then_remap", "legacy_hold_then_remap"}
    if full:
        for quota_window in readings["account-first"]["windows"]:
            quota_window["used_percent"] = 100
    quota_reads = []

    def read_quota():
        assert not profiles._lock._is_owned()
        assert not store._lock._is_owned()
        quota_reads.append(True)
        if scenario == "mid_read":
            # Use a second writer thread so reentrant acquisition cannot hide
            # accidentally holding the profile lock across telemetry.
            editor = Thread(target=remap, daemon=True)
            editor.start()
            editor.join(timeout=3)
            assert not editor.is_alive()
        return readings

    monkeypatch.setattr(host, "_subscription_quotas", read_quota)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = autonomy.activate({
        "policy_id": "catalog-scope", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60)),
        "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 3600)),
        "repositories": ["example/project"], "capabilities": ["execute_task"],
        "max_concurrent_tasks": 1, "max_tasks": 1, "max_retries": 1, "confirmation": "ACTIVATE",
    })
    goal = control.create_goal(title="Catalog claim", objective="Test quota attribution", repository="example/project",
                               idempotency_key="catalog-claim", executor_kind="codex", orchestration_mode="single",
                               binding_ref=binding_ref)
    control.save_goal_plan(goal.id, expected_revision=1, spec_markdown="Scope", plan_markdown="Plan",
        tasks=[{"id": "T1", "title": "Task", "instruction": "Do work", "difficulty": 3}], acceptance_criteria=[])
    control.approve_goal(goal.id, expected_revision=1)
    task = store.create_task(title="Task", repository=goal.repository, executor_kind="codex", binding_ref=binding_ref,
                             permission_profile="AUTONOMOUS_WINDOW", policy_ref=window.policy_id)
    control.link_goal_task(goal.id, goal_revision=1, plan_task_id="T1", task_id=task.id, dependencies=(), seq=0)
    control.mark_goal_running(goal.id, revision=1, window_id=window.id)

    coordinator = UnattendedCoordinator(store=store, control_store=control, autonomy=autonomy,
        router=ExecutorRouter(), workspace_root=tmp_path, quota_preparer=host._prepare_task_quota,
        dispatch_settler=host._settle_task_dispatch)
    if scenario in {"pool_hold", "pool_remap"}:
        monkeypatch.setattr(host, "_binding_pool_entries",
                            lambda *_a, **_kw: [("fixture-pool", {"max_in_flight": 1})])

        def pool_use(*_a, **_kw):
            if scenario == "pool_remap":
                remap()
            return {"fixture-pool": 1}

        monkeypatch.setattr(host, "_in_flight_by_upstream", pool_use)
    editor = None
    if scenario in {"before_sql", "aba"}:
        claim = control.claim_task

        def claim_after_remap(**kwargs):
            remap()
            if scenario == "aba":
                profiles.upsert_connection(connection)
                assert discover() != old_ref
            return claim(**kwargs)

        monkeypatch.setattr(control, "claim_task", claim_after_remap)
    if scenario in {"after_staging", "after_staging_full"}:
        write = control._write_quota_admission

        def write_before_remap(**kwargs):
            write(**kwargs)
            assert store._conn.in_transaction
            remap()

        monkeypatch.setattr(control, "_write_quota_admission", write_before_remap)
    if scenario == "final_permit":
        def permit():
            # Only the final permit sees the tentative reservation. Same-thread
            # remapping must be caught even if profile uses a reentrant lock.
            if store._conn.in_transaction and control.quota_reservations():
                remap()
            return True

        coordinator.dispatch_permit = permit
    if scenario == "competing_writer":
        from contextlib import contextmanager

        original_authority = profiles.native_codex_admission_authority
        order = []
        contested = Event()

        def writer():
            obtained = profiles._lock.acquire(blocking=False)
            if obtained:
                profiles._lock.release()
            order.append(("other writer could obtain lock", obtained))
            contested.set()
            remap()

        @contextmanager
        def watch_authority(*args):
            nonlocal editor
            order.append(("SQL first", store._lock._is_owned() and store._conn.in_transaction
                          and not profiles._lock._is_owned()))
            with original_authority(*args) as valid:
                editor = Thread(target=writer, daemon=True)
                editor.start()
                assert contested.wait(timeout=3)
                yield valid
                order.append(("COMMIT under profile", profiles._lock._is_owned() and not store._conn.in_transaction))

        monkeypatch.setattr(profiles, "native_codex_admission_authority", watch_authority)

    claims = list(coordinator._claim_ready(window, held=[], disk_waiting=[]))
    if editor is not None:
        editor.join(timeout=3)
        assert not editor.is_alive() and profiles.get_connection_public("native")["account_ref"] == "account-second"
        assert order == [("SQL first", True), ("other writer could obtain lock", False), ("COMMIT under profile", True)]
    row = store._conn.execute(
        "SELECT binding_ref, account_ref, quota_state, state FROM platform_budget_reservations WHERE task_id=?",
        (task.id,),
    ).fetchone()
    reservation = tuple(row) if row else None
    tasks_started = control.get_window(window.id).tasks_started
    observations = host._forecast_evidence()
    if scenario in {"pool_hold", "pool_remap"}:
        assert (claims, reservation, tasks_started, list(observations), quota_reads) == ([], None, 0, [], [])
        assert store._conn.execute("SELECT COUNT(*) FROM platform_quota_admissions").fetchone()[0] == 0
        if scenario == "pool_hold":
            assert control.quota_hold(task.id)["reason"] == "pool_concurrency_limit"
            remap()
        assert control.quota_hold(task.id) is None
    elif scenario in {"valid_hold_then_remap", "legacy_hold_then_remap"}:
        assert (claims, reservation, tasks_started, list(observations)) == ([], None, 0, ["account-first"])
        assert control.quota_hold(task.id)["reason"] == "quota_capacity"
        assert list(coordinator._claim_ready(window, held=[], disk_waiting=[])) == []
        assert quota_reads == [True], "a current hold must reuse its existing timer"
        if scenario == "legacy_hold_then_remap":
            store._conn.execute("UPDATE platform_quota_admissions SET verdict_json=json_remove(verdict_json, '$._catalog_scoped')")
        remap()
        assert control.quota_hold(task.id) is None
        assert list(coordinator._claim_ready(window, held=[], disk_waiting=[])) == []
        assert coordinator.status()["held"][0]["reason"] == NATIVE_CODEX_CATALOG_BLOCKED
        assert host._forecast_evidence() == observations
        assert quota_reads == [True]
    elif scenario in {"current", "rediscovered", "explicit", "competing_writer"}:
        account = "account-first" if scenario in {"current", "competing_writer"} else "account-second"
        assert (claims, tasks_started, list(observations)) == ([(task.id, 1)], 1, [account])
        assert reservation == (binding_ref, account, "OBSERVED", "ACTIVE")
        assert quota_reads == [True]
    else:
        assert (claims, reservation, tasks_started, list(observations)) == ([], None, 0, [])
        assert store._conn.execute("SELECT COUNT(*) FROM platform_quota_admissions").fetchone()[0] == 0
        assert quota_reads == ([] if scenario in {"stale", "stale_rediscovered", "between_reads"} else [True])
        assert coordinator.status()["held"][0]["reason"] == (
            "QUOTA_WAIT:binding_unknown" if scenario == "stale_rediscovered" else NATIVE_CODEX_CATALOG_BLOCKED)
        assert (store.get_task(task.id).status, store.get_task(task.id).binding_ref) == ("QUEUED", old_ref)
        if scenario not in {"stale_rediscovered", "aba"}:
            with pytest.raises(BindingResolutionError, match=NATIVE_CODEX_CATALOG_BLOCKED):
                profiles.resolve_execution_snapshot(old_ref)


def test_classify_model_free_status_is_conservative():
    from reverse_agent.model_access.service import classify_model_free_status

    # Explicit free / zero rate / zero pricing
    assert classify_model_free_status({"id": "m/a", "free": True}) == "free"
    assert classify_model_free_status({"id": "m/b", "rate": 0}) == "free"
    assert classify_model_free_status({"id": "m/c", "pricing": {"prompt": "0", "completion": "0"}}) == "free"
    # Explicit paid / positive rate / positive pricing (including cache read)
    assert classify_model_free_status({"id": "m/free", "free": False}) == "paid"
    assert classify_model_free_status({"id": "m/free", "rate": 0.15}) == "paid"
    assert classify_model_free_status({"id": "m/d", "pricing": {"prompt": "0.000001", "completion": "0"}}) == "paid"
    assert classify_model_free_status(
        {"id": "m/e", "pricing": {"prompt": "0", "completion": "0", "input_cache_read": "0.000001"}}
    ) == "paid"
    # Name-only hint never marked as confirmed free
    assert classify_model_free_status({"id": "vendor/demo-free"}) == "unconfirmed_free"
    # Missing pricing / free fields MUST be unknown (never assumed free)
    assert classify_model_free_status({"id": "vendor/demo-pro"}) == "unknown"
    assert classify_model_free_status({"id": "vendor/demo", "pricing": {}}) == "unknown"


def test_sync_connection_models_incremental_bind_preserves_existing_and_skips_blocked(monkeypatch):
    from reverse_agent.model_access.service import sync_connection_models

    store = ModelProfileStore()
    store.upsert_connection({
        "connection_id": "magpie-local",
        "name": "Magpie",
        "executor_provider_id": "openai-compatible",
        "upstream_provider_id": "custom",
        "base_url": "http://127.0.0.1:3425/v1",
        "auth_method": "none",
        "protocol_family": "openai",
        "enabled": True,
    })
    store.upsert_binding({
        "binding_id": "user-custom-binding",
        "name": "我的自定义绑定",
        "connection_id": "magpie-local",
        "executor_id": "opencode",
        "model_id": "vendor/existing",
        "enabled": False,
    })

    monkeypatch.setattr(
        "reverse_agent.platform_v1.subscription_gateway.block_cause",
        lambda model_id, *_args, **_kwargs: "blocked_by_policy" if model_id == "vendor/blocked" else "",
    )

    payload = {
        "object": "list",
        "data": [
            {"id": "vendor/existing", "free": True, "rate": 0},
            {"id": "vendor/new-free", "pricing": {"prompt": "0", "completion": "0"}},
            {"id": "vendor/new-unknown"},
            {"id": "vendor/name-free"},
            {"id": "vendor/blocked", "free": True},
        ],
    }
    result = sync_connection_models(
        store=store,
        connection_id="magpie-local",
        live_enabled=True,
        transport=lambda *_args: (200, json.dumps(payload).encode("utf-8")),
        auto_bind=True,
    )
    assert result["ok"] is True
    assert result["free_status"] == {
        "vendor/existing": "free",
        "vendor/new-free": "free",
        "vendor/new-unknown": "unknown",
        "vendor/name-free": "unconfirmed_free",
        "vendor/blocked": "free",
    }
    assert result["auto_bound"]["reused"] == ["user-custom-binding"]
    assert result["auto_bound"]["skipped_blocked"] == ["vendor/blocked"]
    assert len(result["auto_bound"]["created"]) == 3

    by_model = {b["model_id"]: b for b in store.list_bindings_public()}
    # Existing binding was neither overwritten nor re-enabled
    assert by_model["vendor/existing"]["binding_id"] == "user-custom-binding"
    assert by_model["vendor/existing"]["name"] == "我的自定义绑定"
    assert by_model["vendor/existing"]["enabled"] is False
    assert by_model["vendor/existing"]["free_status"] == "free"
    # Newly auto-bound models carry conservative free_status
    assert by_model["vendor/new-free"]["free_status"] == "free"
    assert by_model["vendor/new-unknown"]["free_status"] == "unknown"
    assert by_model["vendor/name-free"]["free_status"] == "unconfirmed_free"
    assert "vendor/blocked" not in by_model


def test_handler_auto_sync_debounces_gateway_refresh(monkeypatch):
    from reverse_agent.model_access.service import _handler_factory

    store = ModelProfileStore()
    store.upsert_connection({
        "connection_id": "magpie-local",
        "name": "Magpie",
        "executor_provider_id": "openai-compatible",
        "upstream_provider_id": "custom",
        "base_url": "http://127.0.0.1:3425/v1",
        "auth_method": "none",
        "protocol_family": "openai",
        "enabled": True,
    })
    calls: list[str] = []

    def fake_sync(**kwargs):
        calls.append(kwargs["connection_id"])
        return {"ok": True, "models": []}

    monkeypatch.setattr("reverse_agent.model_access.service.sync_connection_models", fake_sync)
    handler_cls = _handler_factory(store, live_enabled=True, allowed_origin="http://127.0.0.1:4173")
    handler = object.__new__(handler_cls)
    handler._maybe_auto_sync_gateways()
    handler._maybe_auto_sync_gateways()
    deadline = time.time() + 2.0
    while not calls and time.time() < deadline:
        time.sleep(0.02)
    assert calls == ["magpie-local"]


def test_sync_connection_models_managed_codex_binds_all_without_overwriting():
    from reverse_agent.model_access.service import sync_connection_models

    store = ModelProfileStore()
    store.upsert_connection({
        "connection_id": "chatgpt-account",
        "name": "ChatGPT",
        "provider": "codex",
        "base_url": "https://chatgpt.com",
        "auth_method": "external_cli_session",
        "account_ref": "acct-1",
        "enabled": True,
    })
    store.upsert_binding({
        "binding_id": "chatgpt-gpt",
        "name": "ChatGPT · gpt-6.1-sol",
        "connection_id": "chatgpt-account",
        "executor_id": "codex",
        "model_id": "gpt-6.1-sol",
        "enabled": True,
    })

    result = sync_connection_models(
        store=store,
        connection_id="chatgpt-account",
        live_enabled=True,
        native_codex_listing=lambda: ["gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-luna"],
        auto_bind=True,
    )
    assert result["ok"] is True
    assert result["auto_bound"]["reused"] == ["chatgpt-gpt"]
    assert len(result["auto_bound"]["created"]) == 2
    by_model = {b["model_id"]: b for b in store.list_bindings_public()}
    assert by_model["gpt-6.1-sol"]["binding_id"] == "chatgpt-gpt"
    assert by_model["gpt-6.1-sol"]["name"] == "ChatGPT · gpt-6.1-sol"
    assert by_model["gpt-6.1-terra"]["free_status"] == "unknown"
    assert by_model["gpt-6-luna"]["free_status"] == "unknown"
