"""Background verification of unproven models (Owner decision 2026-11-11). All probes are fakes."""
import json
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1.model_availability import AvailabilityCache
from reverse_agent.platform_v1.pool_verifier import PoolVerifier
from reverse_agent.platform_v1.routing_inputs import read_overrides


def _binding(binding_id, model, connection="gateway", executor="opencode", enabled=True):
    return {"binding_id": binding_id, "model_id": model, "connection_id": connection,
            "executor_id": executor, "enabled": enabled, "native_endpoint": "/chat/completions"}


class _Host:
    def __init__(self, tmp_path, bindings, *, window=True, window_allows=True, paid=False, overrides=None):
        state = tmp_path / "model_setup_state.json"
        state.write_text("{}", encoding="utf-8")
        if overrides is not None:
            (tmp_path / "model_routing_overrides.json").write_text(json.dumps(overrides), encoding="utf-8")
        connections = [
            {"connection_id": "gateway", "auth_method": "none", "enabled": True},
            {"connection_id": "paid", "auth_method": "api_key", "enabled": True},
            {"connection_id": "native", "auth_method": "external_cli_session", "enabled": True},
            {"connection_id": "off", "auth_method": "none", "enabled": False},
        ]
        self._store = SimpleNamespace(_state_path=state, list_bindings_public=lambda: bindings,
                                      list_connections_public=lambda: connections)
        self._control_store = SimpleNamespace(
            active_window=lambda: SimpleNamespace(id="owner-1") if window else None)
        self._availability_cache = AvailabilityCache()
        self.probed = []
        self.answers = {}
        self._window_allows, self._paid = window_allows, paid
        self._bindings = bindings

    def _availability_probe(self, binding):
        self.probed.append(binding["binding_id"])
        return self.answers.get(binding["binding_id"], {"ok": True})

    def _probe_routing_binding(self, binding):  # pragma: no cover - the fake seam always wins
        pytest.fail("a real probe must not run in tests")

    def _routing_probe_window_allowed(self, goal):
        return self._window_allows and goal.window_id == "owner-1"

    def _routing_paid_allowed(self, goal, owner):
        return self._paid

    def _runnable_bindings(self):
        return {b["binding_id"] for b in self._bindings if b["binding_id"] != "not-runnable"}

    def _usage_profiles(self):
        return {}

    def _routing_availability_history(self):
        return {}

    def _routing_availability(self, binding, connection, **kwargs):
        assert kwargs["probe_allowed"] is False
        return self._availability_cache.check(binding, connection)


_OVERRIDES = {"models": {"free/a": {"cost_class": "free"}, "free/b": {"cost_class": "free"},
                         "sub/c": {"cost_class": "subscription"}},
              "connections": {"paid": {"cost_class": "paid_api"}}}


def test_one_check_per_call_cheapest_first_and_results_are_remembered(tmp_path):
    bindings = [_binding("c-sub", "sub/c"), _binding("b-free", "free/b"), _binding("a-free", "free/a")]
    host = _Host(tmp_path, bindings, overrides=_OVERRIDES)
    host.answers["a-free"] = {"ok": False, "error": "not allowed for user type"}
    verifier = PoolVerifier(host)

    assert verifier.verify_once() == "a-free"
    # The shared one-per-minute limit holds the next check.
    assert verifier.verify_once() is None
    assert host.probed == ["a-free"]
    connection = {"connection_id": "gateway", "auth_method": "none", "enabled": True}
    assert host._availability_cache.check(bindings[2], connection)["state"] == "UNAVAILABLE"

    host._availability_cache.next_probe = 0
    assert verifier.verify_once() == "b-free"
    host._availability_cache.next_probe = 0
    assert verifier.verify_once() == "c-sub"
    host._availability_cache.next_probe = 0
    assert verifier.verify_once() is None  # everything is known now
    assert host.probed == ["a-free", "b-free", "c-sub"]


@pytest.mark.parametrize("kwargs", [{"window": False}, {"window_allows": False},
                                    {"overrides": {**_OVERRIDES, "availability_probes": False}}])
def test_no_check_without_a_permitting_window_or_when_switched_off(tmp_path, kwargs):
    host = _Host(tmp_path, [_binding("a-free", "free/a")], **{"overrides": _OVERRIDES, **kwargs})
    assert PoolVerifier(host).verify_once() is None
    assert host.probed == []


def test_environment_switch_and_broken_settings_turn_it_off(tmp_path, monkeypatch):
    host = _Host(tmp_path, [_binding("a-free", "free/a")], overrides=_OVERRIDES)
    monkeypatch.setenv("REVERSE_AGENT_ROUTING_PROBES", "0")
    assert PoolVerifier(host).verify_once() is None
    monkeypatch.delenv("REVERSE_AGENT_ROUTING_PROBES")
    (tmp_path / "model_routing_overrides.json").write_text("{not json", encoding="utf-8")
    assert PoolVerifier(host).verify_once() is None
    assert host.probed == []


def test_native_accounts_paid_apis_and_unusable_bindings_are_never_checked(tmp_path):
    bindings = [
        _binding("native", "gpt", connection="native", executor="codex"),
        _binding("gateway-claude", "claude/sonnet"),
        _binding("paid", "vendor/model", connection="paid"),
        _binding("disabled", "free/a", enabled=False),
        _binding("off-connection", "free/a", connection="off"),
        _binding("not-runnable", "free/a"),
        _binding("excluded", "free/b"),
    ]
    overrides = {**_OVERRIDES, "bindings": {"excluded": {"exclude": True}}}
    host = _Host(tmp_path, bindings, overrides=overrides)
    assert PoolVerifier(host).verify_once() is None
    assert host.probed == []
    # A window that allows paid use lets the paid API binding be checked.
    host._paid = True
    assert PoolVerifier(host).verify_once() == "paid"


def test_settings_reject_a_non_boolean_switch(tmp_path):
    state = tmp_path / "model_setup_state.json"
    (tmp_path / "model_routing_overrides.json").write_text('{"availability_probes": "yes"}', encoding="utf-8")
    with pytest.raises(ValueError, match="invalid_model_routing_overrides"):
        read_overrides(state)


def test_the_thread_waits_one_interval_before_its_first_check(tmp_path):
    host = _Host(tmp_path, [_binding("a-free", "free/a")], overrides=_OVERRIDES)
    verifier = PoolVerifier(host, poll_seconds=3600)
    verifier.start()
    verifier.stop()
    assert host.probed == []


def test_a_binding_that_keeps_failing_is_tried_once_and_does_not_hold_up_the_rest(tmp_path):
    """Review of #1447: a 429 expires from the cache after five minutes and must not be re-probed."""
    bindings = [_binding(f"free-{i}", "free/a" if i < 3 else "free/b") for i in range(6)]
    host = _Host(tmp_path, bindings, overrides=_OVERRIDES)
    for i in range(3):
        host.answers[f"free-{i}"] = {"ok": False, "error": "429 rate limit"}
    # The real cache rule: the availability reading comes from the cache at the simulated time.
    clock = {"now": 1_000_000.0}
    host._routing_availability = lambda binding, connection, **kw: host._availability_cache.check(
        binding, connection, now=clock["now"])
    verifier = PoolVerifier(host)
    for _ in range(180):  # three hours of one-minute polls
        verifier.verify_once(now=clock["now"])
        clock["now"] += 60
    assert sorted(host.probed) == [f"free-{i}" for i in range(6)]
    # After a day a still-unknown binding may be tried again.
    clock["now"] += 86400
    assert verifier.verify_once(now=clock["now"]) in {"free-0", "free-1", "free-2"}


@pytest.mark.parametrize(
    ("probe_reply", "expected_state", "expected_reason", "expected_ttl"),
    [
        ({"ok": False, "status_code": 402, "error": "transient"}, "UNAVAILABLE", "no_credits", 7 * 86400),
        ({"ok": False, "status_code": 404, "error": "not_found_error"}, "UNAVAILABLE", "model_not_found", 86400),
        ({"ok": False, "status_code": 403, "error": "cloudflare"}, "UNAVAILABLE", "http_403", 86400),
        ({"ok": False, "status_code": 400, "error": "invalid_request_error"}, "UNAVAILABLE", "probe_invalid_request", 86400),
        ({"ok": False, "status_code": 429, "error": "rate_limited"}, "TRANSIENT", "rate_limited", 1800),
    ],
)
def test_probe_failure_status_codes_stop_tight_reprobing(
    probe_reply, expected_state, expected_reason, expected_ttl
):
    cache = AvailabilityCache()
    binding = _binding("b-1", "free/a")
    conn = {"connection_id": "gateway", "auth_method": "none", "enabled": True}
    calls = []

    def _probe(_binding):
        calls.append(1)
        return probe_reply

    first = cache.check(binding, conn, probe=_probe, allow_probe=True, now=1000.0)
    assert first["state"] == expected_state
    assert first["reason"] == expected_reason
    assert first["expires_at"] == 1000.0 + expected_ttl
    # Still held inside TTL even if global next_probe resets.
    cache.next_probe = 0.0
    second = cache.check(binding, conn, probe=_probe, allow_probe=True, now=1100.0)
    assert second["state"] == expected_state
    assert len(calls) == 1


def test_probe_routing_binding_sends_nerelan_user_agent_and_preserves_status(monkeypatch, tmp_path):
    from reverse_agent.model_access import credential_relay as relay
    from reverse_agent.model_access.store import ModelProfileStore
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    host = object.__new__(CombinedTrustedHost)
    host._store = ModelProfileStore(state_path=tmp_path / "model_setup_state.json")
    host._store.upsert_connection({
        "connection_id": "openrouter", "name": "OR", "provider": "openai-compatible",
        "base_url": "https://example.invalid/v1", "auth_method": "none", "enabled": True,
    })
    host._store.upsert_binding({
        "binding_id": "or-free", "name": "OR Free", "executor_id": "opencode",
        "connection_id": "openrouter", "model_id": "openrouter/model", "enabled": True,
    })
    seen_headers = []
    monkeypatch.setattr(relay, "_validate_upstream_url", lambda url: None)
    monkeypatch.setattr(
        relay,
        "_http_roundtrip",
        lambda url, method, body, headers, timeout: seen_headers.append(headers) or (402, b'{"error":"no credits"}', {}),
    )
    res = host._probe_routing_binding(host._store.get_binding_public("or-free"))
    assert res["ok"] is False
    assert res["status_code"] == 402
    assert seen_headers and seen_headers[0]["User-Agent"] == "Nerelan/1.0"


def test_an_unreadable_cache_entry_is_not_returned_forever(tmp_path):
    bindings = [_binding("a-free", "free/a"), _binding("b-free", "free/b")]
    host = _Host(tmp_path, bindings, overrides=_OVERRIDES)
    connection = {"connection_id": "gateway", "auth_method": "none", "enabled": True}
    # A reading dated in the future (clock stepped back) is reported as unknown and cannot be probed.
    host._availability_cache.remember(bindings[0], connection, {"state": "AVAILABLE", "reason": "verified_request",
                                                               "observed_at": 9e12, "expires_at": 9e12 + 1})
    verifier = PoolVerifier(host)
    assert verifier.verify_once() == "a-free" and host.probed == []
    host._availability_cache.next_probe = 0
    assert verifier.verify_once() == "b-free" and host.probed == ["b-free"]


def test_a_probe_never_calls_an_upstream_whose_quota_is_known_spent(tmp_path):
    """#1948: the probe asks the quota gate first; a held upstream gets no request."""
    bindings = [_binding("a-free", "free/a"), _binding("b-free", "free/b")]
    host = _Host(tmp_path, bindings, overrides=_OVERRIDES)
    host._probe_quota_hold = lambda binding: "observed_exhausted" if binding["binding_id"] == "a-free" else None
    verifier = PoolVerifier(host)
    # The held binding gets no request and did not spend the shared one-per-minute probe
    # slot, so the same pass verifies the next candidate.
    assert verifier.verify_once() == "b-free"
    assert host.probed == ["b-free"]
    connection = {"connection_id": "gateway", "auth_method": "none", "enabled": True}
    assert host._availability_cache.check(bindings[0], connection)["state"] == "UNKNOWN"
    assert verifier.verify_once() is None  # a-free waits out its hold, b-free is proven


def test_many_held_bindings_do_not_starve_a_usable_one(tmp_path):
    """Review of #1950: 30 held candidates ranked first, polled every 60 s, used to cycle forever."""
    from reverse_agent.platform_v1.pool_verifier import HELD_RETRY_SECONDS
    held_ids = [f"held-{i:02d}" for i in range(40)]
    bindings = [_binding(b, "free/" + b) for b in held_ids] + [_binding("usable", "sub/c")]
    overrides = {"models": dict({"free/" + b: {"cost_class": "free"} for b in held_ids},
                                **{"sub/c": {"cost_class": "subscription"}})}
    host = _Host(tmp_path, bindings, overrides=overrides)
    host._probe_quota_hold = lambda binding: "limit_hit" if binding["binding_id"] != "usable" else None
    verifier = PoolVerifier(host)
    assert verifier.verify_once(now=1000.0) == "usable"
    assert host.probed == ["usable"]
    # Every held binding was looked at once and is due again only after the hold interval.
    assert verifier.verify_once(now=1060.0) is None
    host._availability_cache.next_probe = 0
    assert verifier.verify_once(now=1000.0 + HELD_RETRY_SECONDS + 1) == "held-39"
    assert host.probed == ["usable"]


def test_the_cache_asks_the_gate_only_when_it_would_probe(tmp_path):
    cache = AvailabilityCache()
    binding = _binding("a-free", "free/a")
    connection = {"connection_id": "gateway", "auth_method": "none", "enabled": True}
    asked, calls = [], []

    def gate():
        asked.append(1)
        return "limit_hit"

    result = cache.check(binding, connection, probe=lambda b: calls.append(b) or {"ok": True},
                         allow_probe=True, probe_gate=gate)
    assert (result["state"], result["reason"]) == ("UNKNOWN", "probe_held:limit_hit")
    assert calls == [] and cache.next_probe == 0
    cache.check(binding, connection, probe=lambda b: {"ok": True}, allow_probe=False, probe_gate=gate)
    assert len(asked) == 1  # no probe due, so the gate is not consulted
    assert cache.check(binding, connection, probe=lambda b: {"ok": True}, allow_probe=True,
                       probe_gate=lambda: None)["state"] == "AVAILABLE"


def test_the_host_gate_holds_spent_accounts_but_not_stall_cooldowns():
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost
    host = object.__new__(CombinedTrustedHost)
    for verdict, held in ((None, None), ({"decision": "ok"}, None),
                          ({"decision": "switch", "reason": "limit_hit"}, "limit_hit"),
                          ({"decision": "switch", "reason": "account_quarantined"}, "account_quarantined"),
                          ({"decision": "switch", "reason": "limit_reached"}, "limit_reached"),
                          ({"decision": "switch", "reason": "liveness_cooldown"}, None),
                          # Review of 5e85b110: a whole-task forecast leaves room for a 4-token probe.
                          ({"decision": "switch", "reason": "predicted_insufficient"}, None),
                          ({"decision": "switch", "reason": "almost_exhausted"}, None)):
        host._quota_check = lambda binding, verdict=verdict: verdict
        assert host._probe_quota_hold({"binding_id": "x"}) == held

    # Owner 2026-12-08: a reading is an estimate; one probe per upstream per hour tests it.
    host._quota_check = lambda binding: {"decision": "switch", "reason": "observed_exhausted", "provider": "trae-cn"}
    assert host._probe_quota_hold({"binding_id": "x", "model_id": "trae-cn/a"}) is None
    assert host._probe_quota_hold({"binding_id": "y", "model_id": "trae-cn/b"}) == "observed_exhausted"
    host._reading_probe_at["trae-cn"] -= 3601
    assert host._probe_quota_hold({"binding_id": "y", "model_id": "trae-cn/b"}) is None

    def broken(binding):
        raise RuntimeError("quota unreadable")
    host._quota_check = broken
    assert host._probe_quota_hold({"binding_id": "x"}) is None


def test_a_held_binding_is_looked_at_again_after_the_hold_interval(tmp_path):
    """Review of 5e85b110: a held probe sent nothing, so it does not wait a whole day."""
    from reverse_agent.platform_v1.pool_verifier import HELD_RETRY_SECONDS
    host = _Host(tmp_path, [_binding("a-free", "free/a")], overrides=_OVERRIDES)
    held = {"on": True}
    host._probe_quota_hold = lambda binding: "observed_exhausted" if held["on"] else None
    verifier = PoolVerifier(host)
    assert verifier.verify_once(now=1000.0) == "a-free" and host.probed == []
    held["on"] = False
    assert verifier.verify_once(now=1000.0 + HELD_RETRY_SECONDS - 1) is None
    assert verifier.verify_once(now=1000.0 + HELD_RETRY_SECONDS + 1) == "a-free"
    assert host.probed == ["a-free"]
