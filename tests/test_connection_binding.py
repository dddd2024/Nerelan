from __future__ import annotations

from dataclasses import fields
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import threading
from typing import Any

import pytest

from reverse_agent.model_access.contracts import (
    Binding,
    Connection,
    ExecutorDescriptor,
)
from reverse_agent.model_access.store import ModelProfileStore
from reverse_agent.model_access.service import _handler_factory


def connection_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "connection_id": "sense-api",
        "name": "SenseNova API",
        "provider": "openai-compatible",
        "base_url": "https://models.example.test/v1",
        "auth_method": "api_key",
        "enabled": True,
    }
    payload.update(overrides)
    return payload


def binding_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "binding_id": "coding-fast",
        "name": "Fast coding",
        "executor_id": "opencode",
        "connection_id": "sense-api",
        "model_id": "sense-coding-fast",
        "enabled": True,
    }
    payload.update(overrides)
    return payload


def legacy_profile_payload() -> dict[str, Any]:
    return {
        "id": "legacy-profile",
        "name": "Legacy profile",
        "provider": "litellm-proxy",
        "base_url": "http://localhost:4000/v1",
        "model_id": "legacy-model",
        "executor": "openhands",
        "enabled": True,
        "is_default": True,
    }


def test_connection_executor_and_binding_are_structurally_independent() -> None:
    connection_fields = {field.name for field in fields(Connection)}
    executor_fields = {field.name for field in fields(ExecutorDescriptor)}
    binding_fields = {field.name for field in fields(Binding)}

    assert {"connection_id", "provider", "auth_method"} <= connection_fields
    assert "executor_id" not in connection_fields
    assert {"executor_id", "capabilities"} <= executor_fields
    assert "connection_id" not in executor_fields
    assert binding_fields == {
        "binding_id",
        "name",
        "executor_id",
        "connection_id",
        "model_id",
        "enabled",
        "native_codex_catalog_binding",
    }


def test_executor_registry_exposes_only_proven_operational_executor() -> None:
    store = ModelProfileStore()

    executors = store.list_executors_public()
    assert executors[0] == {
        "executor_id": "opencode",
        "name": "OpenCode",
        "operational": True,
        "capabilities": ["model_selection", "workspace_execution"],
    }
    # Native account executors are listed but stay non-operational until their CLI probe says so.
    assert [(e["executor_id"], e["operational"], e["readiness_status"]) for e in executors[1:]] == [
        ("codex", False, "not_probed"),
        ("claude_code", False, "not_probed"),
    ]


def test_fake_api_key_is_process_local_and_public_connection_is_sanitized() -> None:
    store = ModelProfileStore()
    raw_key = "fake-api-key-not-real"

    public = store.upsert_connection(connection_payload(api_key=raw_key))

    assert public["credential_configured"] is True
    assert public["secret_status"] == "session"
    assert public["external_session_status"] == "not_applicable"
    assert raw_key not in json.dumps(public)
    assert raw_key not in json.dumps(store.list_connections_public())
    assert store.resolve_connection_secret("sense-api") == raw_key


def test_environment_secret_reference_exposes_status_not_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CONNECTION_BINDING_FAKE_KEY", "fake-env-secret")
    store = ModelProfileStore()

    public = store.upsert_connection(
        connection_payload(api_key_env="CONNECTION_BINDING_FAKE_KEY")
    )

    serialized = json.dumps(public)
    assert public["credential_configured"] is True
    assert public["secret_status"] == "environment"
    assert "CONNECTION_BINDING_FAKE_KEY" not in serialized
    assert "fake-env-secret" not in serialized
    assert store.resolve_connection_secret("sense-api") == "fake-env-secret"


@pytest.mark.parametrize("auth_method", ["account_login", "external_cli_session"])
def test_external_auth_methods_represent_status_without_accepting_token(
    auth_method: str,
) -> None:
    store = ModelProfileStore()

    public = store.upsert_connection(
        connection_payload(
            connection_id=f"{auth_method}-connection",
            auth_method=auth_method,
        )
    )

    assert public["credential_configured"] is False
    assert public["external_session_status"] == "executor_managed"
    assert public["secret_status"] == "not_applicable"
    with pytest.raises(ValueError, match="external_session_status"):
        store.upsert_connection(
            connection_payload(
                connection_id=f"{auth_method}-derived-status",
                auth_method=auth_method,
                external_session_status="available",
            )
        )
    with pytest.raises(ValueError, match="externalSessionStatus"):
        store.upsert_connection(
            connection_payload(
                connection_id=f"{auth_method}-derived-status-camel",
                auth_method=auth_method,
                externalSessionStatus="available",
            )
        )
    with pytest.raises(ValueError, match="raw session credentials"):
        store.upsert_connection(
            connection_payload(
                connection_id=f"{auth_method}-with-token",
                auth_method=auth_method,
                token="fake-token-not-real",
            )
        )


def test_changing_auth_method_requires_explicit_clear_for_configured_secret() -> None:
    store = ModelProfileStore()
    store.upsert_connection(connection_payload(api_key="fake-key-not-real"))

    with pytest.raises(ValueError, match="clear_secret"):
        store.upsert_connection(connection_payload(auth_method="account_login"))

    public = store.upsert_connection(
        connection_payload(auth_method="account_login", clear_secret=True)
    )

    assert public["credential_configured"] is False
    assert public["secret_status"] == "not_applicable"
    assert public["external_session_status"] == "executor_managed"
    assert store.resolve_connection_secret("sense-api") is None


def test_binding_contains_references_and_no_secret_fields() -> None:
    store = ModelProfileStore()
    store.upsert_connection(connection_payload())

    public = store.upsert_binding(binding_payload())

    assert public == binding_payload()
    binding_fields = {field.name.lower() for field in fields(Binding)}
    assert not binding_fields & {"secret", "password", "token", "key", "api_key"}
    with pytest.raises(ValueError, match="credentials"):
        store.upsert_binding(binding_payload(api_key="fake-key-not-real"))


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"connection_id": "missing"}, "unknown connection_id"),
        ({"executor_id": "missing"}, "unknown executor_id"),
    ],
)
def test_binding_unknown_references_fail_closed(
    overrides: dict[str, str],
    message: str,
) -> None:
    store = ModelProfileStore()
    store.upsert_connection(connection_payload())

    with pytest.raises(ValueError, match=message):
        store.upsert_binding(binding_payload(**overrides))


def test_referenced_connection_delete_fails_closed_until_binding_deleted() -> None:
    store = ModelProfileStore()
    store.upsert_connection(connection_payload())
    store.upsert_binding(binding_payload())

    with pytest.raises(ValueError, match="referenced by binding"):
        store.delete_connection("sense-api")

    store.delete_binding("coding-fast")
    store.delete_connection("sense-api")
    assert store.list_connections_public() == []


def test_legacy_model_profile_compatibility_remains_in_same_store() -> None:
    store = ModelProfileStore()
    legacy = store.upsert(legacy_profile_payload())
    store.upsert_connection(connection_payload())
    store.upsert_binding(binding_payload())

    assert store.list_public() == [legacy]
    assert store.get_profile("legacy-profile").executor == "openhands"
    assert store.get_connection_public("sense-api")["provider"] == "openai-compatible"
    assert store.get_binding_public("coding-fast")["executor_id"] == "opencode"


@pytest.fixture()
def connection_service() -> tuple[int, ModelProfileStore]:
    store = ModelProfileStore()
    handler = _handler_factory(
        store,
        live_enabled=False,
        allowed_origin="http://localhost:5173",
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1]), store
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def api_request(
    port: int,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {} if body is None else {"Content-Length": str(len(body))}
    connection = HTTPConnection("127.0.0.1", port, timeout=3)
    connection.request(method, path, body=body, headers=headers)
    response = connection.getresponse()
    response_body = json.loads(response.read().decode("utf-8"))
    connection.close()
    return response.status, response_body


def test_connection_and_executor_endpoints_return_sanitized_structures(
    connection_service: tuple[int, ModelProfileStore],
) -> None:
    port, _store = connection_service
    raw_key = "fake-http-key-not-real"

    status, created = api_request(
        port,
        "PUT",
        "/api/connections/sense-api",
        connection_payload(api_key=raw_key),
    )
    assert status == 200
    assert created["connection_id"] == "sense-api"
    assert created["credential_configured"] is True
    assert created["secret_status"] == "session"
    assert raw_key not in json.dumps(created)

    status, listed = api_request(port, "GET", "/api/connections")
    assert status == 200
    assert listed == [created]
    status, fetched = api_request(port, "GET", "/api/connections/sense-api")
    assert status == 200
    assert fetched == created

    status, executors = api_request(port, "GET", "/api/executors")
    assert status == 200
    assert [executor["executor_id"] for executor in executors] == ["opencode", "codex", "claude_code"]
    assert [executor["executor_id"] for executor in executors if executor["operational"]] == ["opencode"]
    assert "openhands" not in json.dumps(executors).lower()


def test_binding_endpoints_validate_references_and_never_accept_credentials(
    connection_service: tuple[int, ModelProfileStore],
) -> None:
    port, store = connection_service
    store.upsert_connection(connection_payload())

    status, created = api_request(
        port,
        "PUT",
        "/api/bindings/coding-fast",
        binding_payload(),
    )
    assert status == 200
    assert created == binding_payload()
    # Reads include current dispatch metadata; the write receipt does not.
    expected_read = binding_payload(dispatch_block="", native_endpoint="/chat/completions", free_status="unknown")
    status, listed = api_request(port, "GET", "/api/bindings")
    assert status == 200
    assert listed == [expected_read]
    status, fetched = api_request(port, "GET", "/api/bindings/coding-fast")
    assert status == 200
    assert fetched == expected_read

    status, error = api_request(
        port,
        "PUT",
        "/api/bindings/unknown-connection",
        binding_payload(binding_id="unknown-connection", connection_id="missing"),
    )
    assert status == 400
    assert "unknown connection_id" in error["error"]
    status, error = api_request(
        port,
        "PUT",
        "/api/bindings/unknown-executor",
        binding_payload(binding_id="unknown-executor", executor_id="missing"),
    )
    assert status == 400
    assert "unknown executor_id" in error["error"]
    status, error = api_request(
        port,
        "PUT",
        "/api/bindings/with-secret",
        binding_payload(binding_id="with-secret", token="fake-key-not-real"),
    )
    assert status == 400
    assert "credentials" in error["error"]
    assert "fake-key-not-real" not in json.dumps(error)
    assert store.list_bindings_public() == [expected_read]


def test_connection_delete_endpoint_fails_closed_while_referenced(
    connection_service: tuple[int, ModelProfileStore],
) -> None:
    port, store = connection_service
    store.upsert_connection(connection_payload())
    store.upsert_binding(binding_payload())

    status, error = api_request(port, "DELETE", "/api/connections/sense-api")
    assert status == 400
    assert "referenced by binding" in error["error"]

    assert api_request(port, "DELETE", "/api/bindings/coding-fast") == (
        200,
        {"deleted": True},
    )
    assert api_request(port, "DELETE", "/api/connections/sense-api") == (
        200,
        {"deleted": True},
    )


def test_legacy_model_profile_http_contract_remains_compatible(
    connection_service: tuple[int, ModelProfileStore],
) -> None:
    port, _store = connection_service

    status, created = api_request(
        port,
        "PUT",
        "/api/model-profiles/legacy-profile",
        legacy_profile_payload(),
    )
    assert status == 200
    assert created["id"] == "legacy-profile"
    status, listed = api_request(port, "GET", "/api/model-profiles")
    assert status == 200
    assert listed == [created]


# ---------------------------------------------------------------------------
# ISSUE183 R2 V1 - Saved Connection probe HTTP contract
# ---------------------------------------------------------------------------

def test_connection_test_endpoint_rejects_non_empty_body(
    connection_service: tuple[int, ModelProfileStore],
) -> None:
    port, store = connection_service
    store.upsert_connection(connection_payload(api_key="http-test-key"))

    status, error = api_request(
        port,
        "POST",
        "/api/connections/sense-api/test",
        {"api_key": "injected-api-key"},
    )
    assert status == 400
    assert "configuration overrides" in error["error"]


def test_connection_test_endpoint_rejects_generic_non_empty_body(
    connection_service: tuple[int, ModelProfileStore],
) -> None:
    port, store = connection_service
    store.upsert_connection(connection_payload(api_key="http-test-key"))

    status, error = api_request(
        port,
        "POST",
        "/api/connections/sense-api/test",
        {"custom": "value"},
    )
    assert status == 400
    assert "empty JSON object" in error["error"]


def test_connection_test_endpoint_disabled_no_probe_body(
    connection_service: tuple[int, ModelProfileStore],
) -> None:
    port, store = connection_service
    store.upsert_connection(connection_payload(api_key="http-test-key", enabled=False))

    status, result = api_request(
        port,
        "POST",
        "/api/connections/sense-api/test",
        None,
    )
    assert status == 200
    assert result["ok"] is False
    assert result["status"] == "disabled"
    assert "http-test-key" not in json.dumps(result)


def test_connection_test_endpoint_missing_secret_no_probe(
    connection_service: tuple[int, ModelProfileStore],
) -> None:
    port, store = connection_service
    store.upsert_connection(connection_payload())

    status, result = api_request(
        port,
        "POST",
        "/api/connections/sense-api/test",
        None,
    )
    assert status == 200
    assert result["ok"] is False
    assert result["status"] == "credential_missing"


def test_connection_test_endpoint_live_disabled_fails_closed(
    connection_service: tuple[int, ModelProfileStore],
) -> None:
    port, store = connection_service
    store.upsert_connection(connection_payload(api_key="http-test-key"))

    status, result = api_request(
        port,
        "POST",
        "/api/connections/sense-api/test",
        None,
    )
    assert status == 200
    assert result["ok"] is False
    assert result["status"] == "live_probe_disabled"
    assert "http-test-key" not in json.dumps(result)


def test_connection_test_endpoint_unsupported_auth_no_probe(
    connection_service: tuple[int, ModelProfileStore],
) -> None:
    port, store = connection_service
    store.upsert_connection(
        connection_payload(
            connection_id="account-login-conn",
            auth_method="account_login",
        )
    )

    status, result = api_request(
        port,
        "POST",
        "/api/connections/account-login-conn/test",
        None,
    )
    assert status == 200
    assert result["ok"] is False
    assert result["status"] == "unsupported_auth_method"


# ===================================================================
# ISSUE210 R2 V1 — Durable sanitized product setup persistence
# ===================================================================

import json as _json_mod
import errno as _errno_mod
import os as _os_mod
from pathlib import Path as _Path

import reverse_agent.model_access.store as _store_mod
from reverse_agent.model_access.store import StoreError as _StoreError


def _state_path(tmp_path: _Path, name: str = "state.json") -> str:
    return str(tmp_path / name)


def _fail_directory_durability(
    monkeypatch: pytest.MonkeyPatch,
    exc: OSError,
) -> None:
    # Inject after replacement on every host. Directory-fsync capability and
    # errno handling are exercised separately with fake descriptors below.
    def _failure(parent):
        raise exc

    monkeypatch.setattr(_store_mod, "_fsync_parent_directory", _failure)


def test_persistence_restores_connection_and_binding_metadata(tmp_path) -> None:
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(connection_payload())
    store.upsert_binding(binding_payload())

    fresh = ModelProfileStore(state_path=sp)
    listed = fresh.list_connections_public()
    assert len(listed) == 1
    conn = listed[0]
    assert conn["connection_id"] == "sense-api"
    assert conn["provider"] == "openai-compatible"
    assert conn["base_url"] == "https://models.example.test/v1"
    assert conn["auth_method"] == "api_key"
    assert conn["enabled"] is True

    bindings = fresh.list_bindings_public()
    assert len(bindings) == 1
    b = bindings[0]
    assert b["binding_id"] == "coding-fast"
    assert b["executor_id"] == "opencode"
    assert b["connection_id"] == "sense-api"
    assert b["model_id"] == "sense-coding-fast"
    assert b["enabled"] is True


def test_raw_api_key_never_persisted_and_missing_after_restart(tmp_path) -> None:
    sp = _state_path(tmp_path)
    raw_secret = "RAW-SENTINEL-SECRET-DO-NOT-LEAK"
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(connection_payload(api_key=raw_secret))

    raw_bytes = _Path(sp).read_bytes()
    assert raw_secret.encode("utf-8") not in raw_bytes
    assert b"RAW-SENTINEL" not in raw_bytes

    fresh = ModelProfileStore(state_path=sp)
    listed = fresh.list_connections_public()
    assert listed[0]["credential_configured"] is False
    assert listed[0]["secret_status"] == "missing"
    assert fresh.resolve_connection_secret("sense-api") is None


def test_api_key_env_only_persists_name_never_value(tmp_path, monkeypatch) -> None:
    sp = _state_path(tmp_path)
    env_name = "TEST_ISSUE210_ENV_KEY"
    env_value = "ENV-SENTINEL-SECRET-VALUE"
    monkeypatch.setenv(env_name, env_value)

    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(connection_payload(api_key_env=env_name))

    raw_bytes = _Path(sp).read_bytes()
    assert env_name.encode("utf-8") in raw_bytes
    assert env_value.encode("utf-8") not in raw_bytes
    assert b"ENV-SENTINEL" not in raw_bytes

    monkeypatch.setenv(env_name, "FRESH-ENV-VALUE")
    fresh = ModelProfileStore(state_path=sp)
    assert fresh.list_connections_public()[0]["credential_configured"] is True
    assert fresh.list_connections_public()[0]["secret_status"] == "environment"
    assert fresh.resolve_connection_secret("sense-api") == "FRESH-ENV-VALUE"

    monkeypatch.delenv(env_name)
    fresh2 = ModelProfileStore(state_path=sp)
    assert fresh2.list_connections_public()[0]["credential_configured"] is True
    assert fresh2.list_connections_public()[0]["secret_status"] == "missing"
    assert fresh2.resolve_connection_secret("sense-api") is None


def test_binding_metadata_fully_restored_after_restart(tmp_path) -> None:
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(connection_payload())
    store.upsert_binding(binding_payload(binding_id="my-binding",
                                          name="My Binding",
                                          model_id="gpt-5",
                                          enabled=False))

    fresh = ModelProfileStore(state_path=sp)
    bindings = fresh.list_bindings_public()
    assert len(bindings) == 1
    b = bindings[0]
    assert b["binding_id"] == "my-binding"
    assert b["name"] == "My Binding"
    assert b["executor_id"] == "opencode"
    assert b["connection_id"] == "sense-api"
    assert b["model_id"] == "gpt-5"
    assert b["enabled"] is False


def test_persistence_fails_closed_on_dangling_binding(tmp_path) -> None:
    doc = {
        "schema_version": 1,
        "connections": [],
        "bindings": [
            {
                "binding_id": "orphan",
                "name": "Orphan",
                "executor_id": "opencode",
                "connection_id": "no-such-conn",
                "model_id": "model-x",
                "enabled": True,
            }
        ],
    }
    sp = _state_path(tmp_path)
    _Path(sp).write_text(_json_mod.dumps(doc), encoding="utf-8")

    with pytest.raises(_StoreError, match="dangling"):
        ModelProfileStore(state_path=sp)


def test_persistence_fails_closed_on_duplicate_ids(tmp_path) -> None:
    doc = {
        "schema_version": 1,
        "connections": [
            {
                "connection_id": "dup",
                "name": "Dup1",
                "provider": "openai-compatible",
                "base_url": "https://a.example.test/v1",
                "auth_method": "none",
                "enabled": True,
            },
            {
                "connection_id": "dup",
                "name": "Dup2",
                "provider": "openai-compatible",
                "base_url": "https://b.example.test/v1",
                "auth_method": "none",
                "enabled": True,
            },
        ],
        "bindings": [],
    }
    sp = _state_path(tmp_path)
    _Path(sp).write_text(_json_mod.dumps(doc), encoding="utf-8")

    with pytest.raises(_StoreError, match="duplicate"):
        ModelProfileStore(state_path=sp)


def test_persistence_fails_closed_on_unknown_schema_version(tmp_path) -> None:
    doc = {
        "schema_version": 999,
        "connections": [],
        "bindings": [],
    }
    sp = _state_path(tmp_path)
    _Path(sp).write_text(_json_mod.dumps(doc), encoding="utf-8")

    with pytest.raises(_StoreError, match="schema_version"):
        ModelProfileStore(state_path=sp)


def test_persistence_fails_closed_on_corrupt_json(tmp_path) -> None:
    sp = _state_path(tmp_path)
    _Path(sp).write_bytes(b"{not valid json at all!!!")

    with pytest.raises(_StoreError):
        ModelProfileStore(state_path=sp)


def test_persistence_fails_closed_on_forbidden_fields_in_file(tmp_path) -> None:
    doc = {
        "schema_version": 1,
        "connections": [
            {
                "connection_id": "sense-api",
                "name": "Leaky",
                "provider": "openai-compatible",
                "base_url": "https://a.example.test/v1",
                "auth_method": "api_key",
                "enabled": True,
                "api_key": "NEVER-PERSIST-THIS",
            }
        ],
        "bindings": [],
    }
    sp = _state_path(tmp_path)
    _Path(sp).write_text(_json_mod.dumps(doc), encoding="utf-8")

    with pytest.raises(_StoreError, match="forbidden"):
        ModelProfileStore(state_path=sp)


def test_atomic_write_interruption_preserves_last_valid_state(tmp_path, monkeypatch) -> None:
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(connection_payload())
    store.upsert_binding(binding_payload())

    first_content = _Path(sp).read_bytes()
    assert len(first_content) > 0

    call_count = {"fsync": 0}
    original_fsync = _os_mod.fsync

    def _fsync_interrupt(fd):
        call_count["fsync"] += 1
        raise OSError("simulated disk failure")

    monkeypatch.setattr(_os_mod, "fsync", _fsync_interrupt)

    with pytest.raises(_StoreError, match="persistence"):
        store.upsert_connection(
            connection_payload(connection_id="new-conn", name="New Conn")
        )

    memory_after = store.list_connections_public()
    assert len(memory_after) == 1
    assert memory_after[0]["connection_id"] == "sense-api"

    restored = _Path(sp).read_bytes()
    assert restored == first_content

    fresh = ModelProfileStore(state_path=sp)
    listed = fresh.list_connections_public()
    assert len(listed) == 1
    assert listed[0]["connection_id"] == "sense-api"
    assert "new-conn" not in [c["connection_id"] for c in listed]

    monkeypatch.setattr(_os_mod, "fsync", original_fsync)


def test_persistence_failure_rolls_back_memory_mutation(tmp_path, monkeypatch) -> None:
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(connection_payload())
    store.upsert_binding(binding_payload())

    before_connections = store.list_connections_public()
    before_bindings = store.list_bindings_public()
    before_bytes = _Path(sp).read_bytes()
    assert len(before_connections) == 1
    assert len(before_bindings) == 1

    call_count = {"replace": 0}
    original_replace = _os_mod.replace

    def _replace_interrupt(src, dst):
        call_count["replace"] += 1
        raise OSError("simulated rename failure")

    monkeypatch.setattr(_os_mod, "replace", _replace_interrupt)

    with pytest.raises(_StoreError, match="persistence"):
        store.upsert_connection(
            connection_payload(connection_id="another-conn", name="Another")
        )

    after_connections = store.list_connections_public()
    after_bindings = store.list_bindings_public()
    assert after_connections == before_connections
    assert after_bindings == before_bindings
    assert len(after_connections) == 1
    assert after_connections[0]["connection_id"] == "sense-api"
    assert len(after_bindings) == 1
    assert after_bindings[0]["binding_id"] == "coding-fast"
    assert _Path(sp).read_bytes() == before_bytes

    monkeypatch.setattr(_os_mod, "replace", original_replace)


@pytest.mark.parametrize("directory_fsync_errno", [_errno_mod.EIO, _errno_mod.EBADF])
def test_connection_post_replace_uncertainty_reconciles_to_installed_state(
    tmp_path,
    monkeypatch,
    directory_fsync_errno,
) -> None:
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(connection_payload())
    store.upsert_binding(binding_payload())
    new_secret = "NEW-SENTINEL-SECRET-DO-NOT-PERSIST"
    _fail_directory_durability(
        monkeypatch,
        OSError(directory_fsync_errno, "simulated parent directory durability failure"),
    )

    if directory_fsync_errno == _errno_mod.EBADF:
        assert _errno_mod.EBADF not in _store_mod._KNOWN_UNSUPPORTED_DIR_FSYNC_ERRNOS

    with pytest.raises(_StoreError, match="POST_REPLACE_DURABILITY_UNCERTAIN"):
        store.upsert_connection(
            connection_payload(
                name="SenseNova API Updated",
                api_key=new_secret,
            )
        )

    current = store.get_connection_public("sense-api")
    assert current["name"] == "SenseNova API Updated"
    raw_bytes = _Path(sp).read_bytes()
    assert new_secret.encode("utf-8") not in raw_bytes
    assert b"SENTINEL-SECRET" not in raw_bytes

    fresh = ModelProfileStore(state_path=sp)
    assert fresh.get_connection_public("sense-api")["name"] == "SenseNova API Updated"


def test_binding_post_replace_uncertainty_reconciles_to_installed_state(
    tmp_path,
    monkeypatch,
) -> None:
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(connection_payload())
    store.upsert_binding(binding_payload())
    _fail_directory_durability(
        monkeypatch,
        OSError(_errno_mod.EIO, "simulated parent directory durability failure"),
    )

    with pytest.raises(_StoreError, match="POST_REPLACE_DURABILITY_UNCERTAIN"):
        store.upsert_binding(binding_payload(model_id="sense-coding-updated"))

    assert store.get_binding_public("coding-fast")["model_id"] == "sense-coding-updated"
    fresh = ModelProfileStore(state_path=sp)
    assert fresh.get_binding_public("coding-fast")["model_id"] == "sense-coding-updated"


def test_post_replace_reconciliation_failure_poison_fails_closed(
    tmp_path,
    monkeypatch,
) -> None:
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(connection_payload())
    store.upsert_binding(binding_payload())

    _fail_directory_durability(
        monkeypatch,
        OSError(_errno_mod.EIO, "simulated parent directory durability failure"),
    )

    def _reconcile_failure():
        raise _StoreError("simulated load failure")

    monkeypatch.setattr(store, "_load_from_disk", _reconcile_failure)
    with pytest.raises(_StoreError, match="PERSISTENCE_RECONCILIATION_FAILED"):
        store.upsert_connection(connection_payload(name="Poisoned update"))

    with pytest.raises(_StoreError, match="PERSISTENCE_RECONCILIATION_FAILED"):
        store.list_connections_public()
    with pytest.raises(_StoreError, match="PERSISTENCE_RECONCILIATION_FAILED"):
        store.list_bindings_public()
    with pytest.raises(_StoreError, match="PERSISTENCE_RECONCILIATION_FAILED"):
        store.upsert_binding(binding_payload(model_id="must-fail-closed"))


def test_stale_atomic_temp_file_is_ignored_on_restart(tmp_path) -> None:
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(connection_payload())
    store.upsert_binding(binding_payload())
    stale_tmp = tmp_path / ".model_setup_stale.tmp"
    stale_tmp.write_text(
        _json_mod.dumps(
            {
                "schema_version": 2,
                "connections": [
                    connection_payload(connection_id="stale", name="stale")
                ],
                "bindings": [],
            }
        ),
        encoding="utf-8",
    )

    fresh = ModelProfileStore(state_path=sp)
    listed = fresh.list_connections_public()
    assert len(listed) == 1
    assert listed[0]["connection_id"] == "sense-api"


@pytest.mark.parametrize(
    "directory_fsync_errno,unsupported",
    [(_errno_mod.EINVAL, True), (_errno_mod.EIO, False), (_errno_mod.EBADF, False)],
)
def test_directory_fsync_errno_policy_and_descriptor_closure(
    tmp_path, monkeypatch, directory_fsync_errno, unsupported,
) -> None:
    calls = []
    descriptor = 123456

    def _open(path, flags):
        calls.append(("open", path, flags))
        return descriptor

    def _fsync(fd):
        calls.append(("fsync", fd))
        raise OSError(directory_fsync_errno, "injected directory fsync error")

    def _close(fd):
        calls.append(("close", fd))

    # Fake descriptors exercise the production POSIX policy without asking
    # Windows to perform unsupported real directory operations. Confine the
    # os monkeypatches to the direct helper call, away from pytest internals.
    with monkeypatch.context() as patch:
        patch.setattr(_store_mod, "_is_windows_platform", lambda: False)
        patch.setattr(_store_mod.os, "open", _open)
        patch.setattr(_store_mod.os, "fsync", _fsync)
        patch.setattr(_store_mod.os, "close", _close)
        if unsupported:
            _store_mod._fsync_parent_directory(tmp_path)
        else:
            with pytest.raises(OSError) as caught:
                _store_mod._fsync_parent_directory(tmp_path)
            assert caught.value.errno == directory_fsync_errno

    assert [call[0] for call in calls] == ["open", "fsync", "close"]
    assert calls[0][1] == str(tmp_path)
    assert calls[1:] == [("fsync", descriptor), ("close", descriptor)]


def test_windows_path_skips_posix_directory_open_and_fsync(tmp_path, monkeypatch) -> None:
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(connection_payload())
    monkeypatch.setattr(_store_mod, "_is_windows_platform", lambda: True)
    fsync_calls: list[int] = []
    original_fsync = _store_mod.os.fsync

    def _record_fsync(fd):
        fsync_calls.append(fd)
        return original_fsync(fd)

    monkeypatch.setattr(_store_mod.os, "fsync", _record_fsync)
    updated = store.upsert_connection(connection_payload(name="Windows-path"))
    assert updated["name"] == "Windows-path"
    assert len(fsync_calls) == 1


def test_process_local_store_still_works_without_state_path(tmp_path) -> None:
    store = ModelProfileStore()
    store.upsert_connection(connection_payload(api_key="local-only-key"))
    store.upsert_binding(binding_payload())

    public = store.list_connections_public()
    assert public[0]["credential_configured"] is True
    assert public[0]["secret_status"] == "session"
    assert store.resolve_connection_secret("sense-api") == "local-only-key"

    bindings = store.list_bindings_public()
    assert len(bindings) == 1

    assert not _Path(str(tmp_path / "state.json")).exists()


# ===================================================================
# ISSUE216 OPENCODE_CREDENTIAL_REUSE_ADAPTER_V3 REGRESSIONS
# ===================================================================

def test_external_session_becomes_available_from_sanitized_auth_metadata() -> None:
    store = ModelProfileStore()
    store.upsert_connection(
        connection_payload(
            connection_id="external-cli-conn",
            auth_method="external_cli_session",
            provider="sensetime",
        ),
    )
    assert store.get_connection_public("external-cli-conn")["external_session_status"] == "executor_managed"
    refreshed = store.refresh_external_session_status({"sensetime": "api"})
    assert refreshed == 1
    assert store.get_connection_public("external-cli-conn")["external_session_status"] == "available"


def test_external_session_missing_when_provider_not_in_auth_metadata() -> None:
    store = ModelProfileStore()
    store.upsert_connection(
        connection_payload(
            connection_id="external-cli-conn",
            auth_method="external_cli_session",
            provider="sensetime",
        ),
    )
    assert store.get_connection_public("external-cli-conn")["external_session_status"] == "executor_managed"
    store.refresh_external_session_status({"other-provider": "api"})
    assert store.get_connection_public("external-cli-conn")["external_session_status"] == "missing"


def test_executor_managed_external_session_survives_authority_unchanged_upsert(tmp_path) -> None:
    """Authority-unchanged external auth upsert preserves existing runtime status."""
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(
        connection_payload(
            connection_id="persisted-external-conn",
            auth_method="external_cli_session",
            provider="sensetime",
        ),
    )
    assert store.get_connection_public("persisted-external-conn")["external_session_status"] == "executor_managed"

    refresh = store.refresh_external_session_status({"sensetime": "api"})
    assert refresh == 1
    assert store.get_connection_public("persisted-external-conn")["external_session_status"] == "available"

    store.upsert_connection(
        connection_payload(
            connection_id="persisted-external-conn",
            auth_method="external_cli_session",
            provider="sensetime",
        ),
    )
    assert store.get_connection_public("persisted-external-conn")["external_session_status"] == "available"


def test_available_external_session_survives_authority_unchanged_upsert(tmp_path) -> None:
    """After refresh sets external-session status to 'available', a name-only
    upsert with no authority-bearing change must preserve 'available'."""
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(
        connection_payload(
            connection_id="persisted-external-conn",
            auth_method="external_cli_session",
            provider="sensetime",
        ),
    )
    assert store.get_connection_public("persisted-external-conn")["external_session_status"] == "executor_managed"

    store.refresh_external_session_status({"sensetime": "api"})
    before = store.get_connection_public("persisted-external-conn")["external_session_status"]
    assert before == "available"

    store.upsert_connection(
        connection_payload(
            connection_id="persisted-external-conn",
            auth_method="external_cli_session",
            provider="sensetime",
            name="Renamed Connection",
        ),
    )
    after = store.get_connection_public("persisted-external-conn")["external_session_status"]
    assert after == "available"


def test_missing_external_session_survives_authority_unchanged_upsert(tmp_path) -> None:
    """After refresh sets external-session status to 'missing', a name-only
    upsert with no authority-bearing change must preserve 'missing'."""
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(
        connection_payload(
            connection_id="persisted-external-conn",
            auth_method="external_cli_session",
            provider="sensetime",
        ),
    )
    assert store.get_connection_public("persisted-external-conn")["external_session_status"] == "executor_managed"

    store.refresh_external_session_status({"other-provider": "api"})
    before = store.get_connection_public("persisted-external-conn")["external_session_status"]
    assert before == "missing"

    store.upsert_connection(
        connection_payload(
            connection_id="persisted-external-conn",
            auth_method="external_cli_session",
            provider="sensetime",
            name="Renamed Connection",
        ),
    )
    after = store.get_connection_public("persisted-external-conn")["external_session_status"]
    assert after == "missing"


def test_executor_managed_external_session_resets_when_authority_changes(tmp_path) -> None:
    """Authority-bearing field change resets external-session status to executor_managed."""
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(
        connection_payload(
            connection_id="persisted-external-conn",
            auth_method="external_cli_session",
            provider="sensetime",
        ),
    )
    store.refresh_external_session_status({"sensetime": "api"})
    assert store.get_connection_public("persisted-external-conn")["external_session_status"] == "available"

    store.upsert_connection(
        connection_payload(
            connection_id="persisted-external-conn",
            auth_method="external_cli_session",
            provider="sensetime-v2",
        ),
    )
    assert store.get_connection_public("persisted-external-conn")["external_session_status"] == "executor_managed"
    assert store.get_connection_public("persisted-external-conn")["provider"] == "sensetime-v2"


def test_executor_managed_external_session_resets_from_api_key_to_external(tmp_path) -> None:
    """Switching an existing api_key connection to external auth requires explicit clear."""
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(
        connection_payload(
            connection_id="sense-api",
            auth_method="api_key",
            api_key="fake-key-not-real",
        ),
    )
    assert store.get_connection_public("sense-api")["external_session_status"] == "not_applicable"

    with pytest.raises(ValueError, match="clear_secret"):
        store.upsert_connection(
            connection_payload(
                connection_id="sense-api",
                auth_method="external_cli_session",
                provider="sensetime",
            ),
        )

    store.upsert_connection(
        connection_payload(
            connection_id="sense-api",
            auth_method="external_cli_session",
            provider="sensetime",
            clear_secret=True,
        ),
    )
    assert store.get_connection_public("sense-api")["credential_configured"] is False
    assert store.get_connection_public("sense-api")["external_session_status"] == "executor_managed"
    assert store.get_connection_public("sense-api")["secret_status"] == "not_applicable"
    assert store.resolve_connection_secret("sense-api") is None


def test_executor_managed_external_session_resets_from_external_to_api_key(tmp_path) -> None:
    """Switching an external connection back to api_key stays not_applicable."""
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(
        connection_payload(
            connection_id="persisted-external-conn",
            auth_method="external_cli_session",
            provider="sensetime",
        ),
    )
    assert store.get_connection_public("persisted-external-conn")["external_session_status"] == "executor_managed"

    store.upsert_connection(
        connection_payload(
            connection_id="persisted-external-conn",
            auth_method="api_key",
            api_key="fake-key-not-real",
        ),
    )
    assert store.get_connection_public("persisted-external-conn")["credential_configured"] is True
    assert store.get_connection_public("persisted-external-conn")["external_session_status"] == "not_applicable"
    assert store.get_connection_public("persisted-external-conn")["secret_status"] == "session"


def test_executor_managed_external_session_reload_from_sanitized_persisted_state(tmp_path) -> None:
    """Reloaded external-session Connection starts executor_managed; persisted JSON
    must never contain the runtime status or the executor_managed sentinel."""
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(
        connection_payload(
            connection_id="persisted-external-conn",
            auth_method="external_cli_session",
            provider="sensetime",
        ),
    )
    assert store.get_connection_public("persisted-external-conn")["external_session_status"] == "executor_managed"

    raw_bytes = _Path(sp).read_bytes()
    assert b"external_session_status" not in raw_bytes
    assert b"externalSessionStatus" not in raw_bytes
    assert b"executor_managed" not in raw_bytes

    fresh = ModelProfileStore(state_path=sp)
    listed = fresh.list_connections_public()
    assert listed[0]["external_session_status"] == "executor_managed"

    fresh.refresh_external_session_status({"sensetime": "api"})
    assert fresh.get_connection_public("persisted-external-conn")["external_session_status"] == "available"

    fresh_second = ModelProfileStore(state_path=sp)
    assert fresh_second.get_connection_public("persisted-external-conn")["external_session_status"] == "executor_managed"

    fresh_second.refresh_external_session_status({})
    assert fresh_second.get_connection_public("persisted-external-conn")["external_session_status"] == "missing"


def test_refresh_external_session_status_does_not_mutate_api_key_status(tmp_path) -> None:
    sp = _state_path(tmp_path)
    store = ModelProfileStore(state_path=sp)
    store.upsert_connection(connection_payload(api_key="fresh-in-memory-key"))

    store.refresh_external_session_status({"sensetime": "api"})
    conn = store.get_connection_public("sense-api")
    assert conn["credential_configured"] is True
    assert conn["external_session_status"] == "not_applicable"
    assert conn["secret_status"] == "session"
    assert store.resolve_connection_secret("sense-api") == "fresh-in-memory-key"

    raw_bytes = _Path(sp).read_bytes()
    assert b"external_session_status" not in raw_bytes


# ===================================================================
# ISSUE684 R1 — Three-axis Connection identity + sanitized state v2
# ===================================================================

@pytest.mark.parametrize(
    ("provider", "upstream", "protocol"),
    [
        ("sensetime", "sensetime", "openai"),
        ("deepseek", "deepseek", "openai"),
        ("openrouter", "openrouter", "openai"),
        ("openai-compatible", None, "openai"),
        ("custom-provider", None, None),
    ],
)
def test_connection_legacy_provider_normalizes_three_axes(
    provider: str,
    upstream: str | None,
    protocol: str | None,
) -> None:
    connection = Connection.from_mapping(connection_payload(provider=provider))

    assert connection.provider == provider
    assert connection.executor_provider_id == provider
    assert connection.upstream_provider_id == upstream
    assert connection.protocol_family == protocol


def test_connection_explicit_identity_is_independent_and_conflict_fails_closed() -> None:
    connection = Connection.from_mapping(
        connection_payload(
            provider="openai-compatible",
            upstream_provider_id="sensetime",
            protocol_family="openai",
            executor_provider_id="openai-compatible",
        )
    )
    assert connection.provider == "openai-compatible"
    assert connection.upstream_provider_id == "sensetime"
    assert connection.protocol_family == "openai"
    assert connection.executor_provider_id == "openai-compatible"

    with pytest.raises(ValueError, match="must match executor_provider_id"):
        Connection.from_mapping(
            connection_payload(
                provider="sensetime",
                upstream_provider_id="sensetime",
                protocol_family="openai",
                executor_provider_id="openai-compatible",
            )
        )

    with pytest.raises(ValueError, match="executor_provider_id is required"):
        Connection.from_mapping(
            connection_payload(
                upstream_provider_id="sensetime",
                protocol_family="openai",
            )
        )


def test_connection_public_shape_exposes_axes_without_secret_material() -> None:
    store = ModelProfileStore()
    public = store.upsert_connection(
        connection_payload(
            provider="openai-compatible",
            upstream_provider_id="sensetime",
            protocol_family="openai",
            executor_provider_id="openai-compatible",
            api_key="issue684-secret-sentinel",
        )
    )

    assert public["provider"] == "openai-compatible"
    assert public["upstream_provider_id"] == "sensetime"
    assert public["protocol_family"] == "openai"
    assert public["executor_provider_id"] == "openai-compatible"
    serialized = json.dumps(public)
    assert "issue684-secret-sentinel" not in serialized
    assert "credential_ref" not in serialized


def test_schema_v1_load_is_read_only_then_next_persistence_writes_v2(tmp_path) -> None:
    sp = _Path(_state_path(tmp_path))
    v1 = {
        "schema_version": 1,
        "connections": [
            {
                "connection_id": "sense-api",
                "name": "SenseNova API",
                "provider": "sensetime",
                "base_url": "https://models.example.test/v1",
                "auth_method": "none",
                "enabled": True,
            }
        ],
        "bindings": [],
    }
    original = _json_mod.dumps(v1, sort_keys=True).encode("utf-8")
    sp.write_bytes(original)

    store = ModelProfileStore(state_path=str(sp))
    assert sp.read_bytes() == original
    public = store.get_connection_public("sense-api")
    assert public["upstream_provider_id"] == "sensetime"
    assert public["protocol_family"] == "openai"
    assert public["executor_provider_id"] == "sensetime"

    store.upsert_connection(
        {
            "connection_id": "sense-api",
            "name": "SenseNova API renamed",
            "provider": "sensetime",
            "base_url": "https://models.example.test/v1",
            "auth_method": "none",
            "enabled": True,
        }
    )
    v2 = _json_mod.loads(sp.read_text(encoding="utf-8"))
    assert v2["schema_version"] == 2
    record = v2["connections"][0]
    assert "provider" not in record
    assert record["upstream_provider_id"] == "sensetime"
    assert record["protocol_family"] == "openai"
    assert record["executor_provider_id"] == "sensetime"

    reloaded = ModelProfileStore(state_path=str(sp))
    assert reloaded.list_connections_public() == store.list_connections_public()
    before = sp.read_bytes()
    ModelProfileStore(state_path=str(sp))
    assert sp.read_bytes() == before


def test_v1_credential_ref_is_preserved_byte_for_byte_during_v2_persistence(tmp_path) -> None:
    sp = _Path(_state_path(tmp_path))
    credential_ref = "nerelan:conn:v1:sense-api:0123456789abcdef"
    v1 = {
        "schema_version": 1,
        "connections": [
            {
                "connection_id": "sense-api",
                "name": "SenseNova API",
                "provider": "sensetime",
                "base_url": "https://models.example.test/v1",
                "auth_method": "api_key",
                "enabled": True,
                "credential_ref": credential_ref,
            }
        ],
        "bindings": [],
    }
    sp.write_text(_json_mod.dumps(v1), encoding="utf-8")

    store = ModelProfileStore(state_path=str(sp))
    assert store.get_connection_public("sense-api")["secret_status"] == "store_locked"
    store.upsert_connection(
        {
            "connection_id": "sense-api",
            "name": "SenseNova API renamed",
            "provider": "sensetime",
            "base_url": "https://models.example.test/v1",
            "auth_method": "api_key",
            "enabled": True,
        }
    )

    persisted = _json_mod.loads(sp.read_text(encoding="utf-8"))
    assert persisted["schema_version"] == 2
    assert persisted["connections"][0]["credential_ref"] == credential_ref


def test_identity_axis_change_cannot_silently_reuse_configured_credential() -> None:
    store = ModelProfileStore()
    store.upsert_connection(
        connection_payload(
            provider="openai-compatible",
            upstream_provider_id=None,
            protocol_family="openai",
            executor_provider_id="openai-compatible",
            api_key="old-secret",
        )
    )

    with pytest.raises(ValueError, match="authority-bearing"):
        store.upsert_connection(
            connection_payload(
                provider="openai-compatible",
                upstream_provider_id="openai",
                protocol_family="openai",
                executor_provider_id="openai-compatible",
            )
        )
    assert store.resolve_connection_secret("sense-api") == "old-secret"


def test_external_session_matching_uses_executor_provider_id_not_upstream() -> None:
    store = ModelProfileStore()
    store.upsert_connection(
        connection_payload(
            connection_id="three-axis-external",
            provider="openai-compatible",
            upstream_provider_id="sensetime",
            protocol_family="openai",
            executor_provider_id="openai-compatible",
            auth_method="external_cli_session",
        )
    )

    store.refresh_external_session_status({"sensetime": "api"})
    assert store.get_connection_public("three-axis-external")["external_session_status"] == "missing"
    store.refresh_external_session_status({"openai-compatible": "api"})
    assert store.get_connection_public("three-axis-external")["external_session_status"] == "available"


def test_execution_snapshot_carries_three_identity_axes() -> None:
    store = ModelProfileStore()
    store.upsert_connection(
        connection_payload(
            provider="openai-compatible",
            upstream_provider_id="sensetime",
            protocol_family="openai",
            executor_provider_id="openai-compatible",
            api_key="snapshot-secret",
        )
    )
    store.upsert_binding(binding_payload())

    snapshot = store.resolve_execution_snapshot("coding-fast")
    assert snapshot.provider == "openai-compatible"
    assert snapshot.upstream_provider_id == "sensetime"
    assert snapshot.protocol_family == "openai"
    assert snapshot.executor_provider_id == "openai-compatible"
    assert snapshot.resolved_api_key == "snapshot-secret"


def test_schema_v2_rejects_legacy_provider_authority_field(tmp_path) -> None:
    sp = _Path(_state_path(tmp_path))
    invalid = {
        "schema_version": 2,
        "connections": [
            {
                "connection_id": "sense-api",
                "name": "SenseNova API",
                "provider": "sensetime",
                "upstream_provider_id": "sensetime",
                "protocol_family": "openai",
                "executor_provider_id": "sensetime",
                "base_url": "https://models.example.test/v1",
                "auth_method": "none",
                "enabled": True,
            }
        ],
        "bindings": [],
    }
    raw = _json_mod.dumps(invalid).encode("utf-8")
    sp.write_bytes(raw)

    with pytest.raises(_StoreError, match="unknown field"):
        ModelProfileStore(state_path=str(sp))
    assert sp.read_bytes() == raw


@pytest.mark.parametrize("schema_version", [True, False, 1.0, 2.0])
def test_persisted_schema_version_requires_exact_integer(
    tmp_path,
    schema_version: object,
) -> None:
    sp = _Path(_state_path(tmp_path))
    invalid = {
        "schema_version": schema_version,
        "connections": [],
        "bindings": [],
    }
    raw = _json_mod.dumps(invalid).encode("utf-8")
    sp.write_bytes(raw)

    with pytest.raises(_StoreError, match="unsupported schema_version"):
        ModelProfileStore(state_path=str(sp))
    assert sp.read_bytes() == raw
