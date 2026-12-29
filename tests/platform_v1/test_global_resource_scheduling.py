"""Provider-free tests for #1533 global resource scheduling foundation."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from reverse_agent.model_access.magpie import parse_quotas
from reverse_agent.platform_v1 import resource_allowances as ra
from reverse_agent.platform_v1.model_router import ModelSelectionError, select_model
from reverse_agent.platform_v1.routing_inputs import (
    credit_multiplier_for,
    effective_pool_limits,
    read_overrides,
)
from test_model_router import FIXTURE_TABLE, candidate, choose


def test_physical_pool_max_in_flight_spreads_work_and_blocks_when_saturated() -> None:
    pool_a = candidate("b-zen", "opencode-zen-free/glm-5.3", cost="free")
    pool_b = candidate("b-sense", "token-sensenova/glm-5.3", cost="free")
    limits = {"opencode-zen-free": {"max_in_flight": 1}, "token-sensenova": {"max_in_flight": 1}}

    # When opencode-zen-free already has 1 task running, router diverts 2nd concurrent task to token-sensenova.
    decision = choose(
        [pool_a, pool_b],
        difficulty=2,
        kind="code",
        in_flight_by_upstream={"opencode-zen-free": 1},
        pool_limits=limits,
    )
    assert decision["binding_ref"] == "b-sense"
    assert decision["excluded_summary"] == {"pool_concurrency_limit": 1}

    # When every eligible pool is at cap, ModelSelectionError marks temporary_resource_blocked.
    with pytest.raises(ModelSelectionError, match="no_runnable_model") as exc_info:
        choose(
            [pool_a, pool_b],
            difficulty=2,
            kind="code",
            in_flight_by_upstream={"opencode-zen-free": 1, "token-sensenova": 1},
            pool_limits=limits,
        )
    assert exc_info.value.decision.get("temporary_resource_blocked") is True
    assert isinstance(exc_info.value.decision.get("retry_at"), float)


@pytest.mark.parametrize("outputs", [(5, 999), (999, 5)])
def test_conflicting_response_never_improves_rate_or_cost(tmp_path, monkeypatch, outputs):
    from reverse_agent.platform_v1.group_sync import _telemetry_by_member
    from reverse_agent.platform_v1.magpie_usage_ingest import merge_into_cache, parse_usage_csv, read_cache
    from reverse_agent.platform_v1.routing_inputs import observed_credit_multipliers, resolve_credit_multiplier
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    model = "workbuddy/kimi-k3"
    stamp = "2026-11-04T12:00:00Z"
    header = "time,agent,source,provider,served_model,session,session_account,input_tokens,output_tokens,credits,response_id,cost_usd\n"
    rows = parse_usage_csv(header + "".join(
        f"{stamp},codex,log,openai,{model},s,acct,1,{n},2,resp_pressure,0.1\n" for n in outputs))
    rows[outputs.index(5)]["time"] = "2026-11-04T11:58:00Z"
    path = tmp_path / "rates.jsonl"
    host = CombinedTrustedHost.__new__(CombinedTrustedHost)
    monkeypatch.setenv("REVERSE_AGENT_MAGPIE_CACHE", str(path))
    for row in rows:
        merge_into_cache([row], path=path)
    rates = host._recent_pool_rates({"workbuddy": {"tpm_limit": 800}}, now=datetime.fromisoformat(stamp).timestamp())
    assert rates == ({"workbuddy": 1}, {"workbuddy": 1000})
    current = read_cache(path)
    for data in (rows, current):
        observed = observed_credit_multipliers(data, baseline_credits_per_1m=100)
        assert observed[model]["credits_per_1m"] is None
        assert observed[model]["credit_samples"] == 0
        tel = _telemetry_by_member(data)[model]
        assert tel["credits_per_1m"] is None and tel["cache_hit_rate"] is None
        info = resolve_credit_multiplier({"model_id": model}, {}, observed_multipliers=observed)
        assert info["effective"] is None
        explicit = resolve_credit_multiplier(
            {"model_id": model}, {"models": {model: {"credit_multiplier": 1.0}}},
            observed_multipliers=observed)
        assert explicit["effective"] == 1.0 and explicit["source"] == "configured"

        def penalty(mult_info):
            chosen = select_model(
                [candidate("wb", model, cost="subscription", credit_multiplier_info=mult_info)],
                difficulty=3, kind="code", capability_table={model: {"tiers": {"code": 4}}}, allow_paid=True,
                profiles={"wb": {"task_buckets": {"code:4": {"attempts": 3, "success_rate": 1.0}}}})
            score = chosen["candidates"][0]["score_breakdown"]
            return score["credit_cost_penalty"] + score["credit_cost_uncertainty_penalty"]

        assert penalty(info) >= penalty({"source": "observed", "effective": 20})
        assert penalty(explicit) == 0


@pytest.mark.parametrize("prior", ["", "kimi-k3", "raccoon/kimi-k3", "workbuddy/kimi-k3", None])
@pytest.mark.parametrize("reverse", [False, True])
def test_rate_conflict_keeps_all_known_pools_and_latest_observation(tmp_path, monkeypatch, prior, reverse):
    from reverse_agent.platform_v1.magpie_usage_ingest import merge_into_cache, parse_usage_csv
    from reverse_agent.platform_v1.routing_inputs import resolve_credit_multiplier
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    model = "workbuddy/kimi-k3"
    data = [(prior, 5, "11:58"), (prior, 5, "12:00"), (model, 999, "11:58")]
    rows = parse_usage_csv(
        "time,agent,source,provider,served_model,session,session_account,input_tokens,output_tokens,credits,response_id,cost_usd\n"
        + "".join(f"2026-11-04T{stamp}:00Z,codex,log,openai,{name},s,acct,1,{n},2,resp_B,0.1\n"
                  for name, n, stamp in data))
    if prior is None:
        # The only known pool can be on a copy with equal counts and no
        # response digest, before the later token conflict is observed.
        rows = [dict(row, response_ref=None, source="gateway", request_id="r1", served_model=name)
                for row, name in zip(rows, (None, model, None))]
    path = tmp_path / "usage.jsonl"
    host = CombinedTrustedHost.__new__(CombinedTrustedHost)
    monkeypatch.setenv("REVERSE_AGENT_MAGPIE_CACHE", str(path))
    for row in (rows[::-1] if reverse else rows):
        merge_into_cache([row], path=path)
    now = datetime.fromisoformat("2026-11-04T12:00:00Z").timestamp()
    limits = {"workbuddy": {"tpm_limit": 800}, "raccoon": {"tpm_limit": 800}}
    expected = {"workbuddy", "raccoon"} if (prior or "").startswith("raccoon/") else {"workbuddy"}
    assert host._recent_pool_rates(limits, now=now) == ({p: 1 for p in expected}, {p: 1000 for p in expected})
    shared = {p: {"shared_account_pool": "one"} for p in limits}
    assert host._recent_pool_rates(shared, now=now) == ({"one": 1}, {"one": 1000})
    observed = host._observed_credit_multipliers()
    for provider in expected:
        name = f"{provider}/kimi-k3"
        info = resolve_credit_multiplier({"model_id": name}, {}, observed_multipliers=observed)
        assert info.get("token_conflict") and info["effective"] is None
        offer = {"current_rate": 1, "normal_rate": 2, "evidence_valid_until": now + 3600}
        result = select_model(
            [candidate("wb", name, cost="subscription", credit_multiplier_info=info,
                       resources={"credit_rate_offer": offer})],
            difficulty=3, kind="code", capability_table={name: {"tiers": {"code": 4}}}, now=now,
            profiles={"wb": {"task_buckets": {"code:4": {"attempts": 3, "success_rate": 1.0}}}})
        score = result["candidates"][0]["score_breakdown"]
        assert score["credit_cost_uncertainty_penalty"] == 1.5
        assert score["catalog_rate_preference"] == 0


@pytest.mark.parametrize("change", [
    {"reported_credits": 1}, {"served_model": "raccoon/kimi-k3"}, {"account_id": "other"},
])
def test_unchanged_counters_cannot_discount_a_disputed_price_or_identity(tmp_path, change):
    from reverse_agent.platform_v1.magpie_usage_ingest import merge_into_cache, parse_usage_csv, read_cache
    from reverse_agent.platform_v1.routing_inputs import observed_credit_multipliers, resolve_credit_multiplier

    model = "workbuddy/kimi-k3"
    expensive, peer = parse_usage_csv(
        "time,agent,source,provider,served_model,session,provider_account,input_tokens,output_tokens,credits,response_id,cost_usd\n"
        + "".join(f"2026-11-04T12:00:00Z,codex,log,workbuddy,{m},s,acct,1,999,{c},resp_{i},0.1\n"
                  for i, (m, c) in enumerate([(model, 20), ("workbuddy/glm-5.3", 1)])))
    assert observed_credit_multipliers([expensive, peer])[model]["multiplier"] == 20
    rows = [expensive, peer, dict(expensive, **change)]
    path = tmp_path / "rates.jsonl"
    merge_into_cache(rows, path=path)
    for data in (rows, rows[::-1], read_cache(path)):
        prices = observed_credit_multipliers(data)
        for name in {model, change.get("served_model", model)}:
            info = resolve_credit_multiplier({"model_id": name}, {}, observed_multipliers=prices)
            assert info["effective"] is None and not info.get("token_conflict")
            offer = {"current_rate": 1, "normal_rate": 2, "evidence_valid_until": 2000000000}
            result = select_model(
                [candidate("wb", name, cost="subscription", credit_multiplier_info=info,
                           resources={"credit_rate_offer": offer})],
                difficulty=3, kind="code", capability_table={name: {"tiers": {"code": 4}}}, now=1793793600,
                profiles={"wb": {"task_buckets": {"code:4": {"attempts": 3, "success_rate": 1.0}}}})
            score = result["candidates"][0]["score_breakdown"]
            assert score["credit_cost_uncertainty_penalty"] == 1.5
            assert score["catalog_rate_preference"] == 0
            configured = resolve_credit_multiplier(
                {"model_id": name}, {"models": {name: {"credit_multiplier": 1}}}, observed_multipliers=prices)
            assert configured["source"] == "configured" and configured["effective"] == 1


@pytest.mark.parametrize("limit", [1, 5])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("mixed_offsets", [None, "east", "west"])
def test_paired_gateway_preserves_recent_log_pressure_and_its_own_charge_time(
        tmp_path, monkeypatch, limit, reverse, mixed_offsets):
    from reverse_agent.platform_v1.magpie_usage_ingest import merge_into_cache, parse_usage_csv, read_cache
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    log, gateway = parse_usage_csv(
        "time,agent,source,provider,served_model,session,provider_account,input_tokens,output_tokens,credits,request_id,response_id,cost_usd\n"
        + "".join(f"2026-11-04T{at}:00Z,codex,{source},workbuddy,workbuddy/kimi-k3,s,acct,1,999,3,{rid},resp_shared,0.1\n"
                  for at, source, rid in [("12:00", "log", ""), ("11:58", "gateway", "r1")]))
    path = tmp_path / "rates.jsonl"
    host = CombinedTrustedHost.__new__(CombinedTrustedHost)
    monkeypatch.setenv("REVERSE_AGENT_MAGPIE_CACHE", str(path))
    if mixed_offsets:
        older = dict(gateway, request_id="r2", response_ref=None)
        if mixed_offsets == "east":
            older["time"] = "2026-11-04T19:58:00+08:00"  # 11:58 UTC
        else:
            log["time"] = "2026-11-04T04:00:00-08:00"  # 12:00 UTC
        rows = [gateway, older, log]
        if reverse:
            rows.reverse()
        merge_into_cache(rows[:2], path=path, limit=limit)
        merge_into_cache(rows[2:], path=path, limit=limit)
    else:
        for row in ([gateway, log] if reverse else [log, gateway]):
            merge_into_cache([row], path=path, limit=limit)
    assert merge_into_cache([gateway], path=path, limit=limit) == 0
    stored = read_cache(path)
    assert len(stored) == (2 if mixed_offsets and limit > 1 else 1)
    actual, = [row for row in stored if row["request_id"] == "r1"]
    assert actual["time"] == gateway["time"] and actual["reported_credits"] == 3
    assert actual["rate_time"] == log["time"]
    now = datetime.fromisoformat(log["time"]).timestamp()
    limits = {"workbuddy": {"tpm_limit": 800}}
    assert host._recent_pool_rates(limits, now=now) == ({"workbuddy": 1}, {"workbuddy": 1000})
    assert host._recent_pool_rates(limits, now=now + 61) == ({}, {})


def test_creator_only_cannot_supply_a_zero_rate_to_routing():
    from reverse_agent.platform_v1.group_sync import _telemetry_by_member
    from reverse_agent.platform_v1.magpie_usage_ingest import parse_usage_csv
    from reverse_agent.platform_v1.routing_inputs import observed_credit_multipliers

    row, = parse_usage_csv(
        "request_id,agent,provider,session_account,served_model,input_tokens,output_tokens,credits,cost_usd\n"
        "r1,codex,openai,creator,workbuddy/kimi-k3,10,2,0,0\n")
    for data in (_telemetry_by_member([row]), observed_credit_multipliers([row])):
        info = data["workbuddy/kimi-k3"]
        assert info["credit_samples"] == 0 and info["credits_per_1m"] is None


@pytest.mark.parametrize("account,counts,eligible,load", [
    ("", "10,2", False, 12), ("answerer", "10,", False, 10), ("answerer", ",2", False, 2),
    ("answerer", "10,invalid", False, 10), ("answerer", "10,2", True, 12), ("answerer", "10,0", True, 10),
])
@pytest.mark.parametrize("credits", [0, 3])
def test_learning_requires_the_payer_and_both_counts_but_keeps_load(
        tmp_path, monkeypatch, account, counts, eligible, load, credits):
    from reverse_agent.platform_v1.group_sync import _telemetry_by_member
    from reverse_agent.platform_v1.magpie_usage_ingest import cost_facts, merge_into_cache, parse_usage_csv, read_cache
    from reverse_agent.platform_v1.routing_inputs import observed_credit_multipliers, resolve_credit_multiplier
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    model = "workbuddy/kimi-k3"
    row, = parse_usage_csv(
        "time,request_id,agent,provider,session_account,provider_account,served_model,input_tokens,output_tokens,credits,cost_usd\n"
        f"2026-11-04T12:00:00Z,r1,codex,openai,,{account},{model},{counts},{credits},0\n")
    path = tmp_path / "rates.jsonl"
    monkeypatch.setenv("REVERSE_AGENT_MAGPIE_CACHE", str(path))
    merge_into_cache([row], path=path)
    host = CombinedTrustedHost.__new__(CombinedTrustedHost)
    now = datetime.fromisoformat(row["time"]).timestamp()
    assert host._recent_pool_rates({"workbuddy": {"tpm_limit": 20}}, now=now) == (
        {"workbuddy": 1}, {"workbuddy": load})
    for data in ([row], read_cache(path)):
        before = cost_facts(data)
        assert before["totals"]["reported_credits_subtotal"] == credits
        observed = observed_credit_multipliers(data)
        for metrics in (_telemetry_by_member(data), observed):
            assert metrics[model]["credit_samples"] == int(eligible)
            assert metrics[model]["credits_per_1m"] == (round(credits * 1e6 / load, 4) if eligible else None)
        explicit = resolve_credit_multiplier(
            {"model_id": model}, {"models": {model: {"credit_multiplier": 1.7}}}, observed_multipliers=observed)
        assert explicit["effective"] == 1.7 and explicit["source"] == "configured"
        assert cost_facts(data) == before


@pytest.mark.parametrize("payer,output", [("", "2"), ("known", "")])
def test_missing_price_evidence_does_not_beat_a_known_low_rate(payer, output):
    from reverse_agent.platform_v1.group_sync import plan_group_sync
    from reverse_agent.platform_v1.magpie_usage_ingest import parse_usage_csv
    from reverse_agent.platform_v1.routing_inputs import observed_credit_multipliers

    names = ["workbuddy", "raccoon"]
    models = {"data": [{"id": f"{p}/glm-5.3"} for p in names]}
    quotas = {"accounts": [{"provider": p, "state": "FRESH",
                            "windows": [{"name": "Credits", "remaining_percent": 70.0}]} for p in names]}
    weak, known = parse_usage_csv(
        "request_id,agent,provider,provider_account,served_model,input_tokens,output_tokens,credits,cost_usd\n"
        f"r1,codex,workbuddy,{payer},workbuddy/glm-5.3,10000,{output},0,0\n"
        "r2,codex,raccoon,paid,raccoon/glm-5.3,9999,1,1,0.1\n")
    for rows in ([weak, known], [known, weak]):
        group = plan_group_sync(models, quotas, rows)["groups"]["group/nerelan-glm-5-3"]
        assert group["members"][0] == "raccoon/glm-5.3"
    # Adding a valid row for the same member does not mix in the weak denominator.
    mixed = observed_credit_multipliers([weak, dict(known, served_model=weak["served_model"])])
    assert mixed["workbuddy/glm-5.3"]["credits_per_1m"] == 100


def test_conflict_cannot_earn_a_cache_or_credit_discount_in_group_order():
    from reverse_agent.platform_v1.group_sync import plan_group_sync
    from reverse_agent.platform_v1.magpie_usage_ingest import parse_usage_csv
    from reverse_agent.platform_v1.routing_inputs import observed_credit_multipliers

    models = {"data": [{"id": f"{p}/glm-5.3"} for p in ("workbuddy", "raccoon")]}
    quotas = {"accounts": [{"provider": p, "state": "FRESH",
                            "windows": [{"name": "Credits", "remaining_percent": 70.0}]}
                           for p in ("workbuddy", "raccoon")]}
    a, b = parse_usage_csv(
        "time,agent,source,provider,served_model,session,cache_read_tokens,credits,response_id,cost_usd\n"
        + "".join(f"2026-11-04T12:00:00Z,codex,log,openai,raccoon/glm-5.3,s,{n},1,resp_same,0.1\n"
                  for n in (1, 1000000)))
    normal = dict(a, served_model="workbuddy/glm-5.3", response_ref="other",
                  tokens={"input": 1000}, reported_credits=10)
    for data in ([a, b, normal], [b, a, normal]):
        group = plan_group_sync(models, quotas, data)["groups"]["group/nerelan-glm-5-3"]
        assert group["members"][0] == "workbuddy/glm-5.3"
    placeholder = dict(normal, provider="session-unknown")
    assert observed_credit_multipliers([placeholder])["workbuddy/glm-5.3"]["credit_samples"] == 0


def test_real_credit_multiplier_ranks_lower_burn_route_first() -> None:
    cheap = candidate("wb-low", "workbuddy/kimi-k3", cost="subscription", credit_multiplier=1.0)
    expensive = candidate("wb-high", "workbuddy/claude-sonnet-4-6", cost="subscription", credit_multiplier=5.0)
    # Give both identical tier=5 via custom capability table so only credit burn separates them.
    cap_table = {
        "workbuddy/kimi-k3": {"tiers": {"code": 4}},
        "workbuddy/claude-sonnet-4-6": {"tiers": {"code": 4}},
    }
    decision = select_model(
        [expensive, cheap],
        difficulty=3,
        kind="code",
        capability_table=cap_table,
        profiles={
            "wb-low": {"task_buckets": {"code:4": {"attempts": 3, "success_rate": 1.0, "timeouts": 0}}},
            "wb-high": {"task_buckets": {"code:4": {"attempts": 3, "success_rate": 1.0, "timeouts": 0}}},
        },
        allow_paid=True,
    )
    assert decision["binding_ref"] == "wb-low"
    by_id = {c["binding_id"]: c for c in decision["candidates"]}
    assert by_id["wb-low"]["score_breakdown"]["credit_cost_penalty"] == 0.0
    assert by_id["wb-high"]["score_breakdown"]["credit_cost_penalty"] > 0.9


def test_overrides_validate_credit_multiplier_and_pool_limits(tmp_path: Path) -> None:
    state = tmp_path / "model_setup_state.json"
    overrides = tmp_path / "model_routing_overrides.json"
    overrides.write_text(
        json.dumps({
            "models": {"workbuddy/glm-5.3": {"credit_multiplier": 4.8}},
            "pool_limits": {"opencode-zen-free": {"max_in_flight": 2}},
        }),
        encoding="utf-8",
    )
    loaded = read_overrides(state)
    assert credit_multiplier_for({"binding_id": "b1", "model_id": "workbuddy/glm-5.3"}, loaded) == 4.8
    assert credit_multiplier_for({"binding_id": "b2", "model_id": "workbuddy/other"}, loaded) == 1.0
    limits = effective_pool_limits(loaded)
    assert limits["opencode-zen-free"]["max_in_flight"] == 2
    assert limits["token-sensenova"]["max_in_flight"] == 1


def test_free_channel_task_adaptation_steers_light_work_to_free_and_keeps_hard_work_guarded() -> None:
    free_light = candidate("hy4-free", "auto/hy4flash-free", cost="free")
    sub_heavy = candidate("sub-opus", "claude/opus", cost="subscription")
    cap_table = {
        "auto/hy4flash-free": {"tiers": {"writing": 3, "code": 2}},
        "claude/opus": {"tiers": {"writing": 5, "code": 5}},
    }
    profiles = {
        "hy4-free": {"task_buckets": {
            "writing:3": {"attempts": 3, "success_rate": 1.0, "timeouts": 0},
            "code:2": {"attempts": 3, "success_rate": 1.0, "timeouts": 0},
        }},
        "sub-opus": {"task_buckets": {
            "writing:5": {"attempts": 3, "success_rate": 1.0, "timeouts": 0},
            "code:5": {"attempts": 3, "success_rate": 1.0, "timeouts": 0},
        }},
    }
    light = select_model(
        [sub_heavy, free_light], difficulty=2, kind="writing",
        capability_table=cap_table, profiles=profiles, allow_paid=True,
    )
    assert light["binding_ref"] == "hy4-free"
    assert light["score_breakdown"]["free_channel_fit_bonus"] == 0.25

    # Harder task (difficulty=4) does not qualify free_light and preserves tier protection.
    hard = select_model(
        [sub_heavy, free_light], difficulty=4, kind="code",
        capability_table=cap_table, profiles=profiles, allow_paid=True,
    )
    assert hard["binding_ref"] == "sub-opus"
    assert hard["score_breakdown"]["free_channel_fit_bonus"] == 0.0


def test_daily_pool_opportunity_urgency_increases_near_reset() -> None:
    now = datetime(2026, 11, 27, 5, 0, tzinfo=timezone.utc)
    ts = now.timestamp()
    soon_iso = (now + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    raccoon = {
        "provider": "raccoon", "kind": "subscription", "plan": "Pro", "user": "u1",
        "readAt": now.isoformat(),
        "windows": [{"name": "Daily pool", "used": 20, "remaining": 80, "limit": 2100, "resetsAt": soon_iso}],
    }
    parsed = parse_quotas({"object": "list", "data": [raccoon]}, now)
    allowances = ra.read_allowances({"status": "available", "accounts": parsed}, now=ts)
    assert "raccoon" in allowances.get("daily_pools", {})

    gateway_conn = {"connection_id": "magpie", "auth_method": "none", "base_url": "http://127.0.0.1:3425/v1"}
    owner = {"models": {"raccoon/glm-5.3": {"cost_class": "subscription"}}}
    cost_class, resources = ra.effective_cost(
        {"binding_id": "r-m", "model_id": "raccoon/glm-5.3", "connection_id": "magpie"},
        gateway_conn,
        owner,
        allowances,
        now=ts,
    )
    assert cost_class == "subscription"
    assert "daily_pool" in resources
    assert 0.0 < ra.urgency(resources, now=ts) < 1.0


def test_claim_time_pool_capacity_blocks_concurrent_gateway_dispatch(tmp_path: Path) -> None:
    from reverse_agent.platform_v1.autonomy import AutonomyService
    from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost
    from test_unattended_coordinator import _budget_window

    state = tmp_path / "model_setup_state.json"
    overrides = tmp_path / "model_routing_overrides.json"
    overrides.write_text(
        json.dumps({"pool_limits": {"token-sensenova": {"max_in_flight": 1}}}),
        encoding="utf-8",
    )

    class _FakeStore:
        _state_path = state

        def __init__(self) -> None:
            self._bindings = [{
                "binding_id": "b-sense",
                "connection_id": "magpie",
                "model_id": "token-sensenova/glm-5.3",
                "executor_id": "opencode",
            }]
            self._conns = {"magpie": {"connection_id": "magpie", "auth_method": "none", "account_ref": "magpie"}}

        def list_bindings_public(self):
            return list(self._bindings)

        def list_connections_public(self):
            return list(self._conns.values())

        def get_connection_public(self, cid: str):
            return self._conns[cid]

    task_store = TaskStore(tmp_path / "pool-claim.sqlite3")
    control = PlatformControlStore(task_store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    win = _budget_window(autonomy, policy_id="pool-cap", max_tokens=100_000, reservation=10_000)

    t1 = task_store.create_task(title="pool-1", executor_kind="opencode", binding_ref="b-sense")
    t2 = task_store.create_task(title="pool-2", executor_kind="opencode", binding_ref="b-sense")

    host = CombinedTrustedHost.__new__(CombinedTrustedHost)
    host._store = _FakeStore()
    host._task_store = task_store
    host._control_store = control

    # Claim t1 (status remains QUEUED until background worker starts, matching coordinator fan-out):
    epoch1, _ = control.claim_task(window_id=win.id, task_id=t1.id, owner="o", lease_ms=60_000)
    by_id = {b["binding_id"]: b for b in host._store.list_bindings_public()}
    conns = {c["connection_id"]: c for c in host._store.list_connections_public()}
    assert host._in_flight_by_upstream(by_id, conns) == {"token-sensenova": 1}

    # Re-evaluating t1 itself does not self-block; preparing t2 against the same capped pool raises QUOTA_WAIT.
    host._prepare_task_quota(task_store.get_task(t1.id))
    with pytest.raises(TaskStoreError, match="QUOTA_WAIT:pool_concurrency_limit:token-sensenova:1/1"):
        host._prepare_task_quota(task_store.get_task(t2.id))
    # The refusal leaves a hold the quota rerouter reads, though no admission row exists (#1533).
    assert control.quota_hold(t2.id)["reason"] == "pool_concurrency_limit"

    # Releasing t1's claim frees the physical pool slot for t2.
    control.complete_task_claim(window_id=win.id, task_id=t1.id, owner="o", epoch=epoch1, result="success")
    host._prepare_task_quota(task_store.get_task(t2.id))
    task_store._conn.close()


def test_pool_concurrency_check_handles_lockless_store_and_fails_closed_on_sqlite_error(tmp_path: Path) -> None:
    import sqlite3
    from types import SimpleNamespace
    from reverse_agent.platform_v1.run_store import TaskStoreError
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    state = tmp_path / "model_setup_state.json"
    overrides = tmp_path / "model_routing_overrides.json"
    overrides.write_text(
        json.dumps({"pool_limits": {"token-sensenova": {"max_in_flight": 1}}}),
        encoding="utf-8",
    )

    class _FakeStore:
        _state_path = state

        def list_bindings_public(self):
            return [{"binding_id": "b-sense", "connection_id": "magpie", "model_id": "token-sensenova/glm-5.3"}]

        def list_connections_public(self):
            return [{"connection_id": "magpie", "auth_method": "none", "account_ref": "magpie"}]

        def get_connection_public(self, _cid: str):
            return {"connection_id": "magpie", "auth_method": "none", "account_ref": "magpie"}

    # Lockless minimal TaskStore double works cleanly (does not raise AttributeError).
    raw_conn = sqlite3.connect(":memory:")
    raw_conn.row_factory = sqlite3.Row
    raw_conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, binding_ref TEXT)")
    raw_conn.execute("INSERT INTO tasks VALUES ('t-other', 'RUNNING', 'b-sense')")
    host = CombinedTrustedHost.__new__(CombinedTrustedHost)
    host._store = _FakeStore()
    host._task_store = SimpleNamespace(_conn=raw_conn)

    task = SimpleNamespace(id="t-new", binding_ref="b-sense", executor_kind="opencode", status="QUEUED")
    with pytest.raises(TaskStoreError, match="QUOTA_WAIT:pool_concurrency_limit:token-sensenova:1/1"):
        host._prepare_task_quota(task)

    # DB failure fails closed during _prepare_task_quota instead of bypassing pool cap.
    raw_conn.close()
    with pytest.raises(TaskStoreError, match="QUOTA_WAIT:pool_concurrency_check_failed"):
        host._prepare_task_quota(task)


def test_shared_account_pool_rpm_tpm_observed_multipliers_and_promotional_free(tmp_path: Path) -> None:
    from types import SimpleNamespace
    import sqlite3
    from reverse_agent.platform_v1.run_store import TaskStoreError
    from reverse_agent.platform_v1.routing_inputs import (
        configured_credit_multiplier_for,
        observed_credit_multipliers,
        pool_key_for_upstream,
        resolve_credit_multiplier,
    )
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    state = tmp_path / "model_setup_state.json"
    overrides = tmp_path / "model_routing_overrides.json"
    overrides.write_text(
        json.dumps({
            "models": {"workbuddy/claude-sonnet-4-6": {"credit_multiplier": 6.0}},
            "pool_limits": {
                "wb-shared": {"max_in_flight": 1, "rpm_limit": 2, "tpm_limit": 5000},
                "workbuddy": {"max_in_flight": 1, "shared_account_pool": "wb-shared"},
                "workbuddy-ai": {"max_in_flight": 1, "shared_account_pool": "wb-shared"},
            },
            "compliance_excluded_providers": ["copilot"],
        }),
        encoding="utf-8",
    )
    loaded = read_overrides(state)
    assert loaded["compliance_excluded_providers"] == ["copilot"]
    assert pool_key_for_upstream("workbuddy", effective_pool_limits(loaded)) == "wb-shared"
    limits = effective_pool_limits(loaded)
    assert pool_key_for_upstream("workbuddy-ai", limits) == "wb-shared"

    wb = candidate("wb", "workbuddy/glm-5.3", cost="subscription")
    wb_ai = candidate("wb-ai", "workbuddy-ai/glm-5.3", cost="subscription")
    alt = candidate("zen", "opencode-zen-free/glm-5.3", cost="free")
    # Shared physical pool saturation blocks BOTH workbuddy and workbuddy-ai, routing to zen.
    shared_dec = choose(
        [wb, wb_ai, alt],
        in_flight_by_upstream={"wb-shared": 1},
        pool_limits=limits,
    )
    assert shared_dec["binding_ref"] == "zen"
    assert shared_dec["excluded_summary"] == {"pool_concurrency_limit": 2}

    # RPM and TPM limits inherited from shared pool ("wb-shared") exclude logical workbuddy/workbuddy-ai.
    with pytest.raises(ModelSelectionError) as rpm_exc:
        choose([wb, wb_ai], rpm_by_pool={"wb-shared": 2}, pool_limits=limits)
    assert rpm_exc.value.decision["excluded_summary"] == {"pool_rpm_limit": 2}
    assert rpm_exc.value.decision.get("temporary_resource_blocked") is True

    with pytest.raises(ModelSelectionError) as tpm_exc:
        choose([wb, wb_ai], tpm_by_pool={"wb-shared": 5000}, pool_limits=limits)
    assert tpm_exc.value.decision["excluded_summary"] == {"pool_tpm_limit": 2}
    assert tpm_exc.value.decision.get("temporary_resource_blocked") is True

    # Auto per-namespace multiplier derivation without baseline_credits_per_1m, and Owner config wins precedence.
    examples = [
        {"served_model": "workbuddy/kimi-k3", "provider": "anthropic", "tokens": {"input": 500_000, "output": 500_000}, "reported_credits": 100.0},
        {"served_model": "workbuddy/claude-sonnet-4-6", "provider": "anthropic", "tokens": {"input": 500_000, "output": 500_000}, "reported_credits": 400.0},
    ]
    assert all(m["credit_samples"] == 0 for m in observed_credit_multipliers(examples).values())
    obs = observed_credit_multipliers([dict(r, account_id="acct_fixture") for r in examples])
    assert configured_credit_multiplier_for({"binding_id": "wb-1", "model_id": "workbuddy/kimi-k3"}, loaded) is None
    res_obs = resolve_credit_multiplier({"binding_id": "wb-1", "model_id": "workbuddy/kimi-k3"}, loaded, observed_multipliers=obs)
    assert res_obs["source"] == "observed" and res_obs["effective"] == 1.0
    res_cfg = resolve_credit_multiplier({"binding_id": "wb-cfg", "model_id": "workbuddy/claude-sonnet-4-6"}, loaded, observed_multipliers=obs)
    assert res_cfg["source"] == "configured" and res_cfg["effective"] == 6.0 and res_cfg["observed"] == 4.0 and res_cfg["discrepancy_ratio"] == pytest.approx(4.0 / 6.0, rel=1e-3)
    res_unknown = resolve_credit_multiplier({"binding_id": "wb-unk", "model_id": "workbuddy/unknown-m"}, loaded, observed_multipliers=obs)
    assert res_unknown["source"] == "unknown" and res_unknown["effective"] is None

    # Unknown subscription multiplier incurs uncertainty penalty compared with known 1.0x.
    cap_table = {
        "workbuddy/kimi-k3": {"tiers": {"code": 4}},
        "workbuddy/unknown-m": {"tiers": {"code": 4}},
    }
    known_c = candidate("wb-k", "workbuddy/kimi-k3", cost="subscription", credit_multiplier=1.0, credit_multiplier_info=res_obs)
    unk_c = candidate("wb-u", "workbuddy/unknown-m", cost="subscription", credit_multiplier=1.0, credit_multiplier_info=res_unknown)
    ranked_dec = select_model(
        [unk_c, known_c], difficulty=3, kind="code", capability_table=cap_table, allow_paid=True,
        profiles={
            "wb-k": {"task_buckets": {"code:4": {"attempts": 3, "success_rate": 1.0, "timeouts": 0}}},
            "wb-u": {"task_buckets": {"code:4": {"attempts": 3, "success_rate": 1.0, "timeouts": 0}}},
        },
    )
    assert ranked_dec["binding_ref"] == "wb-k"
    assert ranked_dec["candidates"][0]["score_breakdown"]["credit_cost_uncertainty_penalty"] == 0.0
    assert ranked_dec["candidates"][1]["score_breakdown"]["credit_cost_uncertainty_penalty"] == 0.15

    # Promotional free channel promotion + fail-closed when remaining is missing & unlimited is False.
    now_dt = datetime(2026, 11, 27, 5, 0, tzinfo=timezone.utc)
    ts = now_dt.timestamp()
    promo_iso = (now_dt + timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    promo_acct = {
        "provider": "workbuddy", "kind": "subscription", "plan": "Pro", "user": "u1", "readAt": now_dt.isoformat(),
        "windows": [{"name": "Limited-time Free Promo", "used": 10, "remaining": 90, "resetsAt": promo_iso, "models": ["glm-5.3"]}],
    }
    allowances = ra.read_allowances({"status": "available", "accounts": parse_quotas({"object": "list", "data": [promo_acct]}, now_dt)}, now=ts)
    assert "workbuddy" in allowances.get("promotions", {})
    no_rem = ra.read_allowances({
        "status": "available",
        "accounts": [{
            "provider": "workbuddy", "state": "FRESH",
            "windows": [{"name": "Limited-time Free Promo", "unlimited": False, "resets_at": promo_iso}],
        }],
    }, now=ts)
    assert "promotions" not in no_rem
    c_class, res = ra.effective_cost(
        {"binding_id": "wb", "model_id": "workbuddy/glm-5.3", "connection_id": "magpie"},
        {"connection_id": "magpie", "auth_method": "none", "base_url": "http://127.0.0.1:3425/v1"},
        {},
        allowances,
        now=ts,
    )
    assert c_class == "free" and "promotional_free" in res
    assert ra.urgency(res, now=ts) > 0.0
    # Unlisted model on the same provider MUST stay subscription (never treated as provider-wide promo).
    other_class, other_res = ra.effective_cost(
        {"binding_id": "wb-sonnet", "model_id": "workbuddy/claude-sonnet-4-6", "connection_id": "magpie"},
        {"connection_id": "magpie", "auth_method": "none", "base_url": "http://127.0.0.1:3425/v1"},
        {},
        allowances,
        now=ts,
    )
    assert other_class == "subscription" and "promotional_free" not in other_res

    # Promo without models scope also stays non-free; explicit ["*"] opts into provider-wide scope.
    unscoped_acct = {
        "provider": "workbuddy", "kind": "subscription", "plan": "Pro", "user": "u1", "readAt": now_dt.isoformat(),
        "windows": [{"name": "Limited-time Free Promo", "used": 10, "remaining": 90, "resetsAt": promo_iso}],
    }
    unscoped_allow = ra.read_allowances({"status": "available", "accounts": parse_quotas({"object": "list", "data": [unscoped_acct]}, now_dt)}, now=ts)
    u_class, u_res = ra.effective_cost(
        {"binding_id": "wb-sonnet", "model_id": "workbuddy/claude-sonnet-4-6", "connection_id": "magpie"},
        {"connection_id": "magpie", "auth_method": "none", "base_url": "http://127.0.0.1:3425/v1"},
        {},
        unscoped_allow,
        now=ts,
    )
    assert u_class == "subscription" and "promotional_free" not in u_res

    wildcard_acct = {
        "provider": "workbuddy", "kind": "subscription", "plan": "Pro", "user": "u1", "readAt": now_dt.isoformat(),
        "windows": [{"name": "Limited-time Free Promo", "used": 10, "remaining": 90, "resetsAt": promo_iso, "models": ["*"]}],
    }
    wildcard_allow = ra.read_allowances({"status": "available", "accounts": parse_quotas({"object": "list", "data": [wildcard_acct]}, now_dt)}, now=ts)
    w_class, w_res = ra.effective_cost(
        {"binding_id": "wb-sonnet", "model_id": "workbuddy/claude-sonnet-4-6", "connection_id": "magpie"},
        {"connection_id": "magpie", "auth_method": "none", "base_url": "http://127.0.0.1:3425/v1"},
        {},
        wildcard_allow,
        now=ts,
    )
    assert w_class == "free" and "promotional_free" in w_res

    # End-to-end real magpie_usage_ingest rows (vendor provider="openai", nested tokens={...}) feed real _recent_pool_rates & _prepare_task_quota.
    from reverse_agent.platform_v1 import magpie_usage_ingest
    from reverse_agent.platform_v1.magpie_usage_ingest import merge_into_cache, parse_usage_csv
    cache_path = tmp_path / "magpie_usage_cache.jsonl"
    now_iso_recent = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    csv_rows = parse_usage_csv("\n".join([
        "time,agent,provider,served_model,status,rejected,input_tokens,output_tokens,request_id,credits,cost_usd",
        f"{now_iso_recent},opencode,openai,workbuddy/glm-5.3,200,false,2500,500,r1,5.0,0.0",
        f"{now_iso_recent},opencode,openai,workbuddy-ai/glm-5.3,200,false,2000,500,r2,5.0,0.0",
    ]))
    assert len(csv_rows) == 2
    merge_into_cache(csv_rows, path=cache_path)

    raw_conn = sqlite3.connect(":memory:")
    raw_conn.row_factory = sqlite3.Row
    raw_conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, binding_ref TEXT)")
    host = CombinedTrustedHost.__new__(CombinedTrustedHost)
    host._store = SimpleNamespace(
        _state_path=state,
        list_bindings_public=lambda: [{"binding_id": "wb-ai", "connection_id": "magpie", "model_id": "workbuddy-ai/glm-5.3"}],
        list_connections_public=lambda: [{"connection_id": "magpie", "auth_method": "none", "account_ref": "magpie"}],
        get_connection_public=lambda _c: {"connection_id": "magpie", "auth_method": "none", "account_ref": "magpie"},
    )
    host._task_store = SimpleNamespace(_conn=raw_conn)
    import os
    old_cache = os.environ.get("REVERSE_AGENT_MAGPIE_CACHE")
    old_exe = os.environ.get("REVERSE_AGENT_MAGPIE_EXE")
    os.environ["REVERSE_AGENT_MAGPIE_CACHE"] = str(cache_path)
    os.environ.pop("REVERSE_AGENT_MAGPIE_EXE", None)
    try:
        rpm_map, tpm_map = host._recent_pool_rates(limits)
        assert rpm_map == {"wb-shared": 2} and tpm_map == {"wb-shared": 5500}
        with pytest.raises(TaskStoreError, match="QUOTA_WAIT:pool_rpm_limit:wb-shared:2/2"):
            host._prepare_task_quota(SimpleNamespace(id="t-rpm", binding_ref="wb-ai", executor_kind="opencode", status="QUEUED"))

        # Fresh cache missing recent external rows triggers on-demand refresh via Magpie CLI when configured.
        cache_path.unlink()
        fake_exe = tmp_path / "magpie.exe"
        fake_exe.write_text("stub", encoding="utf-8")
        os.environ["REVERSE_AGENT_MAGPIE_EXE"] = str(fake_exe)
        orig_read_usage = magpie_usage_ingest.read_usage
        refresh_calls: list[str] = []

        def _fake_read_usage(_exe, *, last="6h", timeout=25.0):
            refresh_calls.append(last)
            return csv_rows[:1]  # 1 request (3000 tokens)

        magpie_usage_ingest.read_usage = _fake_read_usage
        try:
            refreshed_rpm, refreshed_tpm = host._recent_pool_rates(limits)
            assert refreshed_rpm == {"wb-shared": 1} and refreshed_tpm == {"wb-shared": 3000}
            assert len(refresh_calls) == 1
        finally:
            magpie_usage_ingest.read_usage = orig_read_usage
            os.environ.pop("REVERSE_AGENT_MAGPIE_EXE", None)

        # Even without Magpie CLI or cache rows, sequential live admissions track RPM locally.
        live_host = CombinedTrustedHost.__new__(CombinedTrustedHost)
        live_host._store = host._store
        live_host._task_store = SimpleNamespace(_conn=raw_conn)
        cache_path.unlink(missing_ok=True)
        # A preparation whose claim never commits uses none of the pool's rate window (#1533).
        for attempt in range(3):
            live_host._prepare_task_quota(SimpleNamespace(id="t-l0", binding_ref="wb-ai", executor_kind="opencode", status="QUEUED"))
            live_host._settle_task_dispatch("t-l0", False)
        assert live_host._recent_pool_rates(limits)[0] == {}
        live_host._prepare_task_quota(SimpleNamespace(id="t-l1", binding_ref="wb-ai", executor_kind="opencode", status="QUEUED"))
        live_host._settle_task_dispatch("t-l1", True)
        live_host._prepare_task_quota(SimpleNamespace(id="t-l2", binding_ref="wb-ai", executor_kind="opencode", status="QUEUED"))
        live_host._settle_task_dispatch("t-l2", True)
        with pytest.raises(TaskStoreError, match="QUOTA_WAIT:pool_rpm_limit:wb-shared:2/2"):
            live_host._prepare_task_quota(SimpleNamespace(id="t-l3", binding_ref="wb-ai", executor_kind="opencode", status="QUEUED"))
    finally:
        if old_cache is None:
            os.environ.pop("REVERSE_AGENT_MAGPIE_CACHE", None)
        else:
            os.environ["REVERSE_AGENT_MAGPIE_CACHE"] = old_cache
        if old_exe is None:
            os.environ.pop("REVERSE_AGENT_MAGPIE_EXE", None)
        else:
            os.environ["REVERSE_AGENT_MAGPIE_EXE"] = old_exe
    raw_conn.close()


def test_default_sensenova_pool_limit_enforces_rpm_limit_and_concurrency() -> None:
    from reverse_agent.platform_v1.routing_inputs import DEFAULT_POOL_LIMITS

    assert DEFAULT_POOL_LIMITS["token-sensenova"] == {"max_in_flight": 1, "rpm_limit": 10}
    limits = effective_pool_limits({"pool_limits": {"custom-pool": {"max_in_flight": 3}}})
    assert limits["token-sensenova"] == {"max_in_flight": 1, "rpm_limit": 10}
    assert limits["custom-pool"] == {"max_in_flight": 3}

    pool_sense = candidate("b-sense", "token-sensenova/glm-5.3", cost="free")
    with pytest.raises(ModelSelectionError, match="no_runnable_model") as exc_info:
        choose([pool_sense], difficulty=2, kind="code", rpm_by_pool={"token-sensenova": 10}, pool_limits=limits)
    assert exc_info.value.decision["excluded_summary"] == {"pool_rpm_limit": 1}
    assert exc_info.value.decision.get("temporary_resource_blocked") is True
