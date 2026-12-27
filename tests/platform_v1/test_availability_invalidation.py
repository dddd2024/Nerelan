"""Tests for dynamic invalidation of cached probe holds on recovery or config change."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from reverse_agent.platform_v1.model_availability import AvailabilityCache, NO_CREDITS, observation
from reverse_agent.platform_v1.pool_verifier import PoolVerifier


def _binding(binding_id: str = "opencode:m1", model_id: str = "claude-sonnet", updated_at: str = "2027-01-01T00:00:00Z"):
    return {
        "binding_id": binding_id,
        "model_id": model_id,
        "executor_id": "opencode",
        "connection_id": "conn-1",
        "enabled": True,
        "cost_class": "subscription",
        "native_endpoint": None,
        "updated_at": updated_at,
    }


def _connection(base_url: str = "https://relay.example/v1", updated_at: str = "2027-01-01T00:00:00Z"):
    return {
        "connection_id": "conn-1",
        "base_url": base_url,
        "auth_method": "api_key",
        "account_ref": "codex:1",
        "enabled": True,
        "updated_at": updated_at,
    }

@pytest.fixture
def signed_in_host(monkeypatch):
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    host = object.__new__(CombinedTrustedHost)
    host._availability_cache = AvailabilityCache()
    host._availability_invalidation = lambda *args, **kwargs: (None, None, None)
    host._store = SimpleNamespace(get_executor_public=lambda _: {"readiness_status": "managed_login_ready"})
    host._availability_probe = lambda *_: pytest.fail("readiness must not cause a probe")
    monkeypatch.setenv("REVERSE_AGENT_MAGPIE_URL", "http://127.0.0.1:3425")
    return host


@pytest.mark.parametrize("executor,provider", [("codex", "codex"), ("claude_code", "claude-code")])
@pytest.mark.parametrize("method", ["none", "api_key"])
def test_signed_in_cli_does_not_promote_a_relay(signed_in_host, executor, provider, method, monkeypatch):
    host = signed_in_host
    now = 1_800_000_000
    monkeypatch.setattr("reverse_agent.platform_v1.model_availability.time.time", lambda: now)
    binding = dict(_binding(), executor_id=executor)
    relay = dict(_connection(), auth_method=method, executor_provider_id="openai-compatible")
    if method == "none":
        relay["base_url"] = "http://127.0.0.1:3425/v1"
    options = dict(allow_paid=False, cost_class="subscription", history=[], probe_allowed=True)

    def read(connection, runnable=True):
        return host._routing_availability(binding, connection, runnable=runnable, **options)

    assert read(relay)["state"] == "UNKNOWN"
    for entry in (observation(now=now - 30, error="transient"), observation(now=now - 10, success=True)):
        host._availability_cache.remember(binding, relay, entry)
        assert read(relay) == entry
    native = dict(_connection(), auth_method="external_cli_session", executor_provider_id=provider)
    assert read(native, runnable=False)["state"] == "UNKNOWN"
    assert read(native) == {"state": "READY", "reason": "managed_login_ready"}
    assert read(dict(native, executor_provider_id="other"))["state"] == "UNKNOWN"


def test_cli_login_does_not_prove_recovery_after_a_gateway_refusal(signed_in_host, monkeypatch):
    from reverse_agent.platform_v1.model_availability import codex_pool_no_match_classification

    group = dict(_binding("route", "group/alpha"), executor_id="codex")
    relay = dict(_connection("http://127.0.0.1:3425/v1"), auth_method="none")
    reason = codex_pool_no_match_classification(binding_ref="route", model_id=group["model_id"],
        connection_id=relay["connection_id"], base_url=relay["base_url"], auth_method="none")
    assert reason
    failed_at = 1_800_000_000
    failure = {"status": "FAILED", "failure_classification": reason, "failure_detail": "",
               "updated_at": datetime.fromtimestamp(failed_at, timezone.utc).isoformat()}
    host = signed_in_host
    options = dict(allow_paid=False, cost_class="free", runnable=True, probe_allowed=True)
    for elapsed, expected in [(600, "UNAVAILABLE"), (1801, "UNKNOWN")]:
        monkeypatch.setattr("reverse_agent.platform_v1.model_availability.time.time", lambda: failed_at + elapsed)
        actual = host._routing_availability(group, relay, history=[failure], **options)
        assert actual["state"] == expected
    external = dict(_connection(), auth_method="external_cli_session", executor_provider_id="opencode")
    assert host._routing_availability(_binding(), external, history=[], **options) == {
        "state": "READY", "reason": "external_session_ready"}


def test_group_no_matching_binding_holds_only_verified_gateway_route(monkeypatch):
    from reverse_agent.platform_v1.model_availability import codex_pool_no_match_classification
    from reverse_agent.platform_v1.run_store import TaskStore
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    host = object.__new__(CombinedTrustedHost)
    host._availability_cache = AvailabilityCache()
    monkeypatch.setattr(host, "_availability_invalidation", lambda *args, **kwargs: (None, None, None))
    now = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    detail = 'codex_turn_failed: Terminal: {"error":{"type":"invalid_request_error","message":"ResourcePoolNoMatchingBinding"}}'
    group = _binding(binding_id="codex:group", model_id="group/glm")
    group.update(executor_id="codex", connection_id="magpie-alias")
    connection = {**_connection(base_url="http://127.0.0.1:3425/v1"), "connection_id": "magpie-alias",
                  "auth_method": "none"}
    monkeypatch.setenv("REVERSE_AGENT_MAGPIE_URL", "http://127.0.0.1:3425")
    classification = codex_pool_no_match_classification(
        binding_ref=group["binding_id"], model_id="group/glm", connection_id=connection["connection_id"],
        base_url=connection["base_url"], auth_method=connection["auth_method"],
    )
    assert classification
    failure = {"status": "FAILED", "failure_classification": classification,
               "failure_detail": detail, "updated_at": now}
    options = {"allow_paid": False, "cost_class": "subscription", "runnable": False, "probe_allowed": False}
    generic_same_second = {"status": "READY_FOR_REVIEW", "failure_classification": "",
                           "failure_detail": "", "updated_at": now}
    assert host._routing_availability(group, connection, history=[generic_same_second], **options)["state"] == "AVAILABLE"
    held = host._routing_availability(group, connection, history=[failure], **options)
    assert (held["state"], held["reason"]) == ("UNAVAILABLE", "resource_pool_no_matching_binding")

    sibling = {**group, "binding_id": "opencode:group", "executor_id": "opencode"}
    assert host._routing_availability(sibling, connection, history=[], **options)["state"] == "UNKNOWN"
    for other_binding, other_connection, evidence in (
        ({**group, "binding_id": "codex:other", "connection_id": "other"},
         {**connection, "connection_id": "other"}, failure),
        ({**group, "model_id": "group/beta"}, connection, failure),
        ({**group, "model_id": "openrouter/group/glm"}, connection, failure),
        ({**group, "connection_id": "magpie"},
         {**connection, "connection_id": "magpie", "base_url": "https://outside.example/v1"}, failure),
        ({**group, "binding_id": "codex:direct", "model_id": "magpie/minimax/model"}, connection, failure),
        (sibling, connection, {**failure, "failure_classification": "codex_turn_failed"}),
        (sibling, connection, {**failure, "failure_classification": "model_review_rejected"}),
    ):
        assert host._routing_availability(
            other_binding, other_connection, history=[evidence], **options,
        )["state"] == "UNKNOWN"

    success = {"status": "READY_FOR_REVIEW", "failure_classification": "", "failure_detail": "",
               "updated_at": datetime.now(timezone.utc).isoformat()}
    late_generic_failure = {**success, "status": "FAILED", "failure_classification": "network_provider_failure",
                            "failure_detail": "Earlier route disconnected"}
    assert host._routing_availability(group, connection, history=[late_generic_failure], **options)["state"] == "UNAVAILABLE"
    host._availability_cache = AvailabilityCache()
    assert host._routing_availability(group, connection, history=[late_generic_failure, success, failure],
                                      **options)["state"] == "UNAVAILABLE"
    store = TaskStore(":memory:")
    try:
        host._task_store = store
        task = store.create_task(title="Provider-free route success", executor_kind="codex", binding_ref=group["binding_id"])
        other_route = codex_pool_no_match_classification(
            binding_ref=group["binding_id"], model_id="group/previous", connection_id=connection["connection_id"],
            base_url=connection["base_url"], auth_method=connection["auth_method"],
        )
        assert other_route and other_route != classification
        store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="Codex response",
                        metadata={"executor_kind": "codex", "execution_id": task.execution_id,
                                  "codex_pool_route": other_route})
        success.update(task_id=task.id, execution_id=task.execution_id)
        assert host._routing_availability(group, connection, history=[success, failure], **options)["state"] == "UNAVAILABLE"
        store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="Codex response",
                        metadata={"executor_kind": "codex", "execution_id": task.execution_id,
                                  "codex_pool_route": classification})
        assert host._routing_availability(group, connection, history=[success, failure], **options)["state"] == "AVAILABLE"
    finally:
        store._conn.close()


def test_routing_history_does_not_extend_a_typed_pool_hold_when_the_attempt_is_touched(monkeypatch):
    from reverse_agent.platform_v1.model_availability import codex_pool_no_match_classification
    from reverse_agent.platform_v1.run_store import TaskStore
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    monkeypatch.setenv("REVERSE_AGENT_MAGPIE_URL", "http://127.0.0.1:3425")
    group = {**_binding(binding_id="codex:group", model_id="group/glm"), "executor_id": "codex",
             "connection_id": "magpie-alias"}
    conn = {**_connection(base_url="http://127.0.0.1:3425/v1"), "connection_id": "magpie-alias",
            "auth_method": "none"}
    failure = codex_pool_no_match_classification(
        binding_ref=group["binding_id"], model_id=group["model_id"], connection_id=conn["connection_id"],
        base_url=conn["base_url"], auth_method=conn["auth_method"],
    )
    assert failure
    failed_at = (datetime.now(timezone.utc) - timedelta(seconds=60)).replace(microsecond=0)
    updated_at = failed_at + timedelta(seconds=32)
    store = TaskStore(":memory:")
    try:
        task = store.create_task(title="Read-only route hold fixture", executor_kind="codex",
                                 binding_ref=group["binding_id"])
        store._conn.execute("UPDATE tasks SET status='FAILED', failure_classification=?, failure_at=?, "
                            "updated_at=? WHERE id=?", (failure, failed_at.isoformat(), updated_at.isoformat(), task.id))
        store._conn.commit()
        host = object.__new__(CombinedTrustedHost)
        host._task_store = store
        host._availability_cache = AvailabilityCache()
        monkeypatch.setattr(host, "_availability_invalidation", lambda *args, **kwargs: (None, None, None))
        assert host._routing_availability_history()[group["binding_id"]][0]["updated_at"] == failed_at.isoformat()
        held = host._routing_availability(group, conn, allow_paid=False, cost_class="subscription",
                                          runnable=False, probe_allowed=False)
        assert held["reason"] == "resource_pool_no_matching_binding"
        assert held["observed_at"] == failed_at.timestamp()
        assert held["expires_at"] == failed_at.timestamp() + 1800
        later = host._availability_cache.check(group, conn, allow_probe=False, now=failed_at.timestamp() + 1801)
        assert later["state"] != "UNAVAILABLE"
    finally:
        store._conn.close()


def test_availability_cache_clears_no_credits_only_on_credit_recovery():
    cache = AvailabilityCache()
    b, c = _binding(), _connection()
    t0 = 1_700_000_000.0
    cache.remember(b, c, observation(now=t0, state="UNAVAILABLE", reason=NO_CREDITS, ttl_seconds=7 * 86400),
                   config_version="v1")

    held = cache.check(b, c, allow_probe=False, now=t0 + 60, recovered_at=t0 + 30, config_version="v1")
    assert held["state"] == "UNAVAILABLE" and held["reason"] == NO_CREDITS

    probes = []
    recovered = cache.check(
        b, c,
        probe=lambda item: (probes.append(item["binding_id"]), {"ok": True})[1],
        allow_probe=True,
        now=t0 + 120,
        credit_recovered_at=t0 + 90,
        config_version="v1",
    )
    assert probes == ["opencode:m1"]
    assert recovered["state"] == "AVAILABLE"
    assert recovered["config_version"] == "v1"


def test_availability_cache_clears_quota_exhausted_on_window_recovery():
    cache = AvailabilityCache()
    b, c = _binding(), _connection()
    t0 = 1_700_000_000.0
    cache.remember(b, c, observation(now=t0, state="UNAVAILABLE", reason="quota_exhausted", ttl_seconds=86400),
                   config_version="v1")

    probes = []
    recovered = cache.check(
        b, c,
        probe=lambda item: (probes.append(item["binding_id"]), {"ok": True})[1],
        allow_probe=True,
        now=t0 + 120,
        recovered_at=t0 + 90,
        config_version="v1",
    )
    assert probes == ["opencode:m1"]
    assert recovered["state"] == "AVAILABLE"


def test_availability_cache_does_not_clear_rate_limit_on_quota_or_credit_recovery():
    cache = AvailabilityCache()
    b, c = _binding(), _connection()
    t0 = 1_700_000_000.0
    cache.remember(b, c, observation(now=t0, state="TRANSIENT", reason="rate_limited", ttl_seconds=1800),
                   config_version="v1")

    still_held = cache.check(
        b, c,
        allow_probe=False,
        now=t0 + 120,
        recovered_at=t0 + 90,
        credit_recovered_at=t0 + 90,
        config_version="v1",
    )
    assert still_held["state"] == "TRANSIENT" and still_held["reason"] == "rate_limited"


def test_availability_cache_does_not_clear_model_not_found_on_quota_recovery():
    cache = AvailabilityCache()
    b, c = _binding(), _connection()
    t0 = 1_700_000_000.0
    cache.remember(b, c, observation(now=t0, state="UNAVAILABLE", reason="model_not_found", ttl_seconds=86400),
                   config_version="v1")

    still_held = cache.check(
        b, c,
        allow_probe=False,
        now=t0 + 120,
        recovered_at=t0 + 90,
        credit_recovered_at=t0 + 90,
        config_version="v1",
    )
    assert still_held["state"] == "UNAVAILABLE" and still_held["reason"] == "model_not_found"


def test_availability_cache_clears_any_hold_on_config_change():
    cache = AvailabilityCache()
    b, c = _binding(), _connection()
    t0 = 1_700_000_000.0
    cache.remember(b, c, observation(now=t0, state="UNAVAILABLE", reason="model_not_found", ttl_seconds=86400),
                   config_version="v1")

    probes = []
    reprobed = cache.check(
        b, c,
        probe=lambda item: (probes.append(item["binding_id"]), {"ok": True})[1],
        allow_probe=True,
        now=t0 + 120,
        config_version="v2",
    )
    assert probes == ["opencode:m1"]
    assert reprobed["state"] == "AVAILABLE"
    assert reprobed["config_version"] == "v2"


def test_availability_cache_returns_invalidation_reason_when_probe_deferred():
    cache = AvailabilityCache()
    b, c = _binding(), _connection()
    t0 = 1_700_000_000.0
    cache.remember(b, c, observation(now=t0, state="UNAVAILABLE", reason="http_401", ttl_seconds=86400),
                   config_version="v1")

    res = cache.check(b, c, allow_probe=False, now=t0 + 120, config_version="v2")
    assert res == {"state": "UNKNOWN", "reason": "config_changed"}


def test_trusted_host_invalidation_distinguishes_5h_window_from_credits_and_rate_limit(tmp_path):
    from reverse_agent.model_access.store import ModelProfileStore
    from reverse_agent.platform_v1.run_store import TaskStore
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    task_store = TaskStore(db_path=str(tmp_path / "tasks.sqlite3"))
    host = CombinedTrustedHost(store=ModelProfileStore(), task_store=task_store, auth_list_probe=lambda: {})
    try:
        b = _binding()
        c = _connection()
        cfg1 = host._availability_config_version(b, c)
        cfg2 = host._availability_config_version(b, _connection(updated_at="2027-01-02T00:00:00Z"))
        assert cfg1 != cfg2

        cache = AvailabilityCache()
        host._availability_cache = cache
        t0 = 1_700_000_000.0
        obs_iso = datetime.fromtimestamp(t0 + 60, tz=timezone.utc).isoformat()
        host._magpie_provider_accounts = {"codex": ["codex:1"]}
        # A 5-hour time window does NOT invalidate a billing `no_credits` hold.
        host._magpie_account_readings = {
            "codex:1": {
                "account_ref": "codex:1",
                "provider": "codex",
                "state": "FRESH",
                "observed_at": obs_iso,
                "windows": [{"name": "5 hours", "used_percent": 15.0, "unlimited": False}],
            }
        }
        cache.remember(b, c, observation(now=t0, state="UNAVAILABLE", reason=NO_CREDITS, ttl_seconds=7 * 86400),
                       config_version=cfg1)
        rec_at, cred_at, cfg = host._availability_invalidation(
            b, c, cached_entry=cache.entries[cache.key(b, c)],
        )
        assert rec_at is None and cred_at is None and cfg == cfg1

        # A FRESH `Credits` window with headroom DOES clear `no_credits`.
        host._magpie_account_readings["codex:1"]["windows"] = [
            {"name": "Credits", "used_percent": 15.0, "unlimited": False}
        ]
        rec_at, cred_at, cfg = host._availability_invalidation(
            b, c, cached_entry=cache.entries[cache.key(b, c)],
        )
        assert rec_at is None and cred_at == t0 + 60 and cfg == cfg1

        # RPM/TPM `rate_limited` keeps its time cooldown even when Credits has headroom.
        cache.remember(b, c, observation(now=t0, state="TRANSIENT", reason="rate_limited", ttl_seconds=1800),
                       config_version=cfg1)
        rec_at, cred_at, cfg = host._availability_invalidation(
            b, c, cached_entry=cache.entries[cache.key(b, c)],
        )
        assert rec_at is None and cred_at is None and cfg == cfg1

        verifier = PoolVerifier(host)
        verifier._tried[b["binding_id"]] = t0
        verifier.clear_tried()
        assert b["binding_id"] not in verifier._tried
    finally:
        task_store._conn.close()
