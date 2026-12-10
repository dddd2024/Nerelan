"""Model entitlements across every admission path (Owner 2026-12-08).

An account's ordinary credits running out does not make every model on it unusable:
some models are free (Magpie ``free`` / ``rate`` 0), some run on a promotion, some
have their own quota. This suite feeds raw Magpie answers through the real parsers
and the host's own Magpie wiring, then asks each consumer of that evidence the same
question, so a path that re-derives "exhausted" from account windows alone fails here:

  discovery (parse_models / parse_quotas) -> read_allowances -> model_entitlement
  -> upstream exhaustion (_gateway_upstream_exhausted) -> cost class (effective_cost)
  -> availability probe gate (_probe_quota_hold) -> group membership (plan_group_sync)
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time

import pytest

from reverse_agent.model_access import magpie
from reverse_agent.platform_v1 import resource_allowances as ra
from reverse_agent.platform_v1.group_sync import plan_group_sync
from reverse_agent.platform_v1.model_availability import AvailabilityCache
from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

GATEWAY = {"connection_id": "magpie", "base_url": "http://127.0.0.1:3425/v1", "auth_method": "none"}
NOW = datetime.now(timezone.utc)


def iso(hours: float) -> str:
    return (NOW + timedelta(hours=hours)).isoformat()


def account(provider, *windows, user=None):
    return {"provider": provider, "kind": "subscription", "name": provider, "user": user or f"{provider}-user",
            "plan": "standard", "readAt": NOW.isoformat(), "windows": list(windows)}


def window(name, used, *, resets=None, aside=False, **extra):
    entry = {"name": name, "used": used, "remaining": 100 - used, **extra}
    if resets is not None:
        entry["resetsAt"] = resets
    if aside:
        entry["aside"] = True
    return entry


def model(model_id, *, free=None, rate=None, rate_was=None):
    entry = {"id": model_id, "object": "model", "owned_by": model_id.split("/")[0]}
    if free is not None:
        entry["free"] = free
    if rate is not None:
        entry["rate"] = rate
    if rate_was is not None:
        entry["rateWas"] = rate_was
    return entry


def host_from_magpie(monkeypatch, models, accounts, *, groups=None):
    """A host whose Magpie evidence came through the production parsers and wiring."""
    raw_models = {"object": "list", "data": models}
    raw_quotas = {"object": "list", "data": accounts}
    snapshot = {"status": "available", "version": "test", "models": magpie.parse_models(raw_models),
                "accounts": magpie.parse_quotas(raw_quotas, NOW)}
    monkeypatch.setattr(magpie, "magpie_enabled", lambda env: True)
    monkeypatch.setattr(magpie, "fetch_magpie_snapshot", lambda *a, **k: snapshot)
    host = object.__new__(CombinedTrustedHost)
    host._should_refresh_magpie_quotas = lambda snapshot, now: False
    host._observe_quota_resets = lambda snapshot: None
    host._merge_magpie_quotas({})
    host._subscription_quotas = lambda: {}
    host._routing_groups = lambda: groups or {}
    host._availability_cache = AvailabilityCache()
    host._raw = (raw_models, snapshot)
    return host


def exhausted(host, model_id):
    return CombinedTrustedHost._gateway_upstream_exhausted(host, {"binding_id": model_id, "model_id": model_id},
                                                           GATEWAY)


def members_planned(host):
    raw_models, snapshot = host._raw
    plan = plan_group_sync(raw_models, snapshot, min_providers=1)
    planned = {m for group in plan["groups"].values() for m in group.get("members", ())}
    excluded = {e["member"]: e["reason"] for e in plan["diff"]["removed_unhealthy"]}
    return planned, excluded


def probe_hold(host, model_id):
    binding = {"binding_id": model_id, "model_id": model_id}
    host._quota_check = lambda b: CombinedTrustedHost._gateway_upstream_exhausted(host, b, GATEWAY)
    return CombinedTrustedHost._probe_quota_hold(host, binding)


# ---- 1. Ordinary credits spent, free model still usable -------------------------------

def test_spent_credits_hold_only_the_models_that_spend_them(monkeypatch):
    host = host_from_magpie(monkeypatch, [
        model("trae-cn/glm-5.3-max", free=False, rate=0.78),
        model("trae-cn/flash-free", free=True, rate=0),
        model("workbuddy/glm-5.3", free=False, rate=0.69),
    ], [account("trae-cn", window("Credits", 100)), account("workbuddy", window("Total credits", 40))])
    assert exhausted(host, "trae-cn/glm-5.3-max")["reason"] == "observed_exhausted"
    assert exhausted(host, "trae-cn/flash-free") is None  # free: the spent credits are not its limit
    planned, excluded = members_planned(host)
    assert "trae-cn/flash-free" in planned
    assert excluded.get("trae-cn/glm-5.3-max") == "quota_exhausted"


def test_a_free_model_routes_as_free_and_its_reason_is_recorded(monkeypatch):
    # Magpie's free flag, not a "-free" name (live: workbuddy-ai/deepseek-v4.1-flash, free, rate 0).
    host = host_from_magpie(monkeypatch, [model("workbuddy/deepseek-v4.1-flash", free=True, rate=0),
                                          model("workbuddy/glm-5.3", free=False, rate=0.69)],
                            [account("workbuddy", window("Total credits", 99))])
    allowances = host._magpie_allowances
    free_class, resources = ra.effective_cost({"model_id": "workbuddy/deepseek-v4.1-flash"}, GATEWAY, {}, allowances,
                                              now=time.time())
    assert free_class == "free" and resources["free_model"]["default_cost_class"] == "subscription"
    paid_class, _ = ra.effective_cost({"model_id": "workbuddy/glm-5.3"}, GATEWAY, {}, allowances, now=time.time())
    assert paid_class == "subscription"


# ---- 2. Promotion running and ended ------------------------------------------------------

@pytest.mark.parametrize("rate,rate_was,kind,held", [
    (0, 0.5, ra.FREE_MODEL, False),           # promotion at rate 0: nothing spent
    (0.2, 0.4, ra.ACCOUNT_CREDITS, True),     # half-price promotion still spends credits
    (0.5, None, ra.ACCOUNT_CREDITS, True),    # promotion over: back to the account's credits
])
def test_a_rate_promotion_counts_only_while_it_costs_nothing(monkeypatch, rate, rate_was, kind, held):
    host = host_from_magpie(monkeypatch, [model("raccoon/sn-flash", free=rate == 0, rate=rate, rate_was=rate_was)],
                            [account("raccoon", window("Credits", 100))])
    entitlement = ra.model_entitlement("raccoon/sn-flash", host._magpie_allowances, now=time.time())
    assert entitlement["kind"] == kind
    assert entitlement["promotion"] is (rate_was is not None and rate_was > rate)
    assert (exhausted(host, "raccoon/sn-flash") is not None) is held


@pytest.mark.parametrize("free_until,held", [(iso(5), False), (iso(-1), True)])
def test_a_promotion_window_frees_its_models_until_it_ends(monkeypatch, free_until, held):
    host = host_from_magpie(monkeypatch, [model("zcode/glm-5.4", free=False, rate=1)], [account(
        "zcode", window("Credits", 100),
        window("Launch promo", 10, promotional=True, freeUntil=free_until, models=["glm-5.4"]))])
    assert (exhausted(host, "zcode/glm-5.4") is not None) is held


# ---- 3. A model's own quota spent while the account has room -----------------------------

def test_a_models_own_window_decides_for_it_whatever_the_account_or_price_says(monkeypatch):
    host = host_from_magpie(monkeypatch, [model("zcode/GLM-5.4", free=True, rate=0),
                                          model("zcode/GLM-5.3-Flash", free=False, rate=0.1)],
                            [account("zcode", window("GLM-5.4", 100, resets=iso(4), limit=3000000),
                                     window("GLM-5.3-Flash", 20, resets=iso(4), limit=5000000))])
    assert exhausted(host, "zcode/GLM-5.4")["window"] == "GLM-5.4"  # its own quota, though free of credits
    assert exhausted(host, "zcode/GLM-5.3-Flash") is None
    planned, excluded = members_planned(host)
    assert excluded.get("zcode/GLM-5.4") == "quota_exhausted" and "zcode/GLM-5.3-Flash" in planned


@pytest.mark.parametrize("total_used,other_used,credit_model_held", [
    (100, 30, True),   # account credits spent; another model's own window with room is not room
    (30, 100, False),  # another model's own window spent; the account still has credits
])
def test_another_models_window_is_neither_room_nor_limit(monkeypatch, total_used, other_used, credit_model_held):
    """Review of b56a656d: every consumer agrees on a model without its own window."""
    host = host_from_magpie(monkeypatch, [model("zcode/GLM-5.4", free=False, rate=1),
                                          model("zcode/GLM-5.3-Flash", free=False, rate=0.1)],
                            [account("zcode", window("Total credits", total_used),
                                     window("GLM-5.4 tokens", other_used, resets=iso(4), limit=3000000))])
    assert (exhausted(host, "zcode/GLM-5.3-Flash") is not None) is credit_model_held
    planned, excluded = members_planned(host)
    assert ("zcode/GLM-5.3-Flash" in planned) is not credit_model_held
    assert ("zcode/GLM-5.4" in planned) is (other_used < 100)


def test_a_boolean_rate_is_not_a_price():
    allowances = {"catalog": {"p/m": {"rate": False}}}
    assert ra.model_entitlement("p/m", allowances, now=time.time())["kind"] == ra.UNKNOWN_ENTITLEMENT


# ---- 4. A group with some member accounts usable -----------------------------------------

def test_a_group_serves_while_any_member_has_an_entitlement(monkeypatch):
    groups = {"group/nerelan-glm-5-3": {"members": ["trae-cn/glm-5.3", "workbuddy/glm-5.3"]}}
    models = [model("trae-cn/glm-5.3", free=False, rate=0.78), model("workbuddy/glm-5.3", free=False, rate=0.69)]
    healthy = host_from_magpie(monkeypatch, models, [account("trae-cn", window("Credits", 100)),
                                                     account("workbuddy", window("Total credits", 60))], groups=groups)
    assert exhausted(healthy, "group/nerelan-glm-5-3") is None
    spent = host_from_magpie(monkeypatch, models, [account("trae-cn", window("Credits", 100)),
                                                   account("workbuddy", window("Total credits", 100))], groups=groups)
    assert exhausted(spent, "group/nerelan-glm-5-3")["reason"] == "observed_exhausted"
    free_member = host_from_magpie(monkeypatch, [model("trae-cn/glm-5.3", free=False, rate=0.78),
                                                 model("workbuddy/glm-5.3", free=True, rate=0)],
                                   [account("trae-cn", window("Credits", 100)),
                                    account("workbuddy", window("Total credits", 100))], groups=groups)
    assert exhausted(free_member, "group/nerelan-glm-5-3") is None


# ---- Magpie's own window roles, unknown vs. exhausted, evidence beats estimate -----------

def test_an_aside_window_never_decides_the_account(monkeypatch):
    host = host_from_magpie(monkeypatch, [model("workbuddy/glm-5.3", free=False, rate=0.69)], [account(
        "workbuddy", window("Credits", 100, aside=True), window("Total credits", 99.6))])
    assert exhausted(host, "workbuddy/glm-5.3") is None
    planned, excluded = members_planned(host)
    assert "workbuddy/glm-5.3" in planned and "workbuddy/glm-5.3" not in excluded


def test_unknown_entitlement_is_held_by_a_spent_gating_window_but_a_newer_answer_wins(monkeypatch):
    host = host_from_magpie(monkeypatch, [model("trae-cn/mystery")], [account("trae-cn", window("Credits", 100))])
    entitlement = ra.model_entitlement("trae-cn/mystery", host._magpie_allowances, now=time.time())
    assert entitlement["kind"] == ra.UNKNOWN_ENTITLEMENT
    assert exhausted(host, "trae-cn/mystery")["reason"] == "observed_exhausted"
    binding = {"binding_id": "trae-cn/mystery", "model_id": "trae-cn/mystery"}
    sibling = {"binding_id": "trae-cn/other", "model_id": "trae-cn/other", "connection_id": "magpie"}
    host._bindings_snapshot = lambda: [{**binding, "connection_id": "magpie"}, sibling]
    # The reading is account-wide: one verified answer from any of the account's bindings outranks it.
    host._availability_cache.remember(sibling, GATEWAY, {"state": "AVAILABLE", "reason": "verified_request",
                                                         "observed_at": time.time() - 60,
                                                         "expires_at": time.time() + 3600})
    assert exhausted(host, "trae-cn/mystery") is None
    host._availability_cache.remember(sibling, GATEWAY, {"state": "AVAILABLE", "reason": "verified_request",
                                                         "observed_at": time.time() - 7200,
                                                         "expires_at": time.time() - 60})
    assert exhausted(host, "trae-cn/mystery")["reason"] == "observed_exhausted"  # expired evidence


def test_a_spent_reading_is_tested_by_one_probe_per_upstream_per_hour(monkeypatch):
    host = host_from_magpie(monkeypatch, [model("trae-cn/a", free=False, rate=1), model("trae-cn/b", free=False, rate=1),
                                          model("trae-cn/free", free=True, rate=0)],
                            [account("trae-cn", window("Credits", 100))])
    assert probe_hold(host, "trae-cn/free") is None             # free: never held by the reading
    assert probe_hold(host, "trae-cn/a") is None                # the hourly test of the reading
    assert probe_hold(host, "trae-cn/b") == "observed_exhausted"



# ---- Review of f9536c2d -------------------------------------------------------------------

@pytest.mark.parametrize("extra_window,planned_expected", [
    (window("deepseek-v4.1-flash tokens", 30, resets="2099-01-01T00:00:00+00:00"), True),   # own quota with room
    (window("deepseek-v4.1-flash tokens", 100, resets="2099-01-01T00:00:00+00:00"), False), # own quota spent
    (window("Launch promo", 10, promotional=True, freeUntil="2099-01-01T00:00:00+00:00",
            models=["deepseek-v4.1-flash"]), True),                                          # running promotion
])
def test_group_planning_keeps_members_with_their_own_entitlement(monkeypatch, extra_window, planned_expected):
    host = host_from_magpie(monkeypatch, [model("workbuddy/deepseek-v4.1-flash", free=False, rate=0.11)],
                            [account("workbuddy", window("Total credits", 100), extra_window)])
    planned, excluded = members_planned(host)
    assert ("workbuddy/deepseek-v4.1-flash" in planned) is planned_expected
    assert (exhausted(host, "workbuddy/deepseek-v4.1-flash") is None) is planned_expected


@pytest.mark.parametrize("witness", ["trae-cn/free", "group/nerelan-x"])
def test_an_answer_about_another_resource_never_readmits_a_spent_account(monkeypatch, witness):
    """A free model's or a routing group's success says nothing about the account's credits."""
    groups = {"group/nerelan-x": {"members": ["trae-cn/paid"]}}
    host = host_from_magpie(monkeypatch, [model("trae-cn/paid", free=False, rate=1), model("trae-cn/free", free=True, rate=0)],
                            [account("trae-cn", window("Credits", 100))], groups=groups)
    witness_binding = {"binding_id": witness, "model_id": witness, "connection_id": "magpie"}
    host._bindings_snapshot = lambda: [witness_binding]
    host._availability_cache.remember(witness_binding, GATEWAY, {"state": "AVAILABLE", "reason": "verified_request",
                                                                 "observed_at": time.time() - 60,
                                                                 "expires_at": time.time() + 3600})
    assert exhausted(host, "trae-cn/paid")["reason"] == "observed_exhausted"
    assert exhausted(host, "group/nerelan-x")["reason"] == "observed_exhausted"


def test_only_aside_windows_never_gate(monkeypatch):
    host = host_from_magpie(monkeypatch, [model("workbuddy/glm-5.3", free=False, rate=0.69)],
                            [account("workbuddy", window("Credits", 100, aside=True))])
    assert exhausted(host, "workbuddy/glm-5.3") is None
    planned, _ = members_planned(host)
    assert "workbuddy/glm-5.3" in planned


# ---- Contract: every admission path asks the shared entitlement API ---------------------
# The gaps this suite closes came back because each new admission path (upstream
# exhaustion #1533, group health #1664, the probe gate #1948) read account windows on its
# own while only cost ranking knew about free models and allowances (#1471, #1847). A path
# listed here that stops asking the shared API fails; a new path that judges an account's
# quota for admission belongs on this list.

ENTITLEMENT_CONSUMERS = {
    "reverse_agent.platform_v1.trusted_host:CombinedTrustedHost._gateway_upstream_exhausted":
        ("model_entitlement", "account_windows", "own_windows"),
    "reverse_agent.platform_v1.trusted_host:CombinedTrustedHost._probe_quota_hold":
        ("READING_PROBE_INTERVAL_SECONDS",),
    "reverse_agent.platform_v1.group_sync:_is_healthy_provider_accounts": ("account_windows",),
    "reverse_agent.platform_v1.group_sync:plan_group_sync": ("entitled_despite_account", "own_window_spent",
                                                             "read_allowances"),
    "reverse_agent.platform_v1.resource_allowances:effective_cost": ("model_entitlement",),
    "reverse_agent.platform_v1.trusted_host:CombinedTrustedHost._limit_hit_until":
        ("model_entitlement", "account_windows_gate"),
}


def test_a_credit_refusal_holds_only_the_models_that_spend_credits(monkeypatch):
    """A refusal by one credit model on an upstream does not hold that upstream's free model."""
    from reverse_agent.model_access.store import ModelProfileStore
    from reverse_agent.platform_v1.run_store import TaskStore
    host = host_from_magpie(monkeypatch, [
        model("trae-cn/glm-5.3-max", free=False, rate=0.78),
        model("trae-cn/glm-5.3", free=False, rate=0.5),
        model("trae-cn/flash-free", free=True, rate=0),
    ], [account("trae-cn", window("Credits", 40))])
    store = ModelProfileStore()
    store.upsert_connection({"connection_id": "magpie", "name": "Magpie", "provider": "openai_compatible",
                             "base_url": GATEWAY["base_url"], "auth_method": "none", "enabled": True})
    for model_id in ("trae-cn/glm-5.3-max", "trae-cn/glm-5.3", "trae-cn/flash-free"):
        store.upsert_binding({"binding_id": model_id.replace("/", "-"), "name": model_id, "connection_id": "magpie",
                              "executor_id": "opencode", "model_id": model_id, "enabled": True})
    tasks = TaskStore(":memory:")
    host._store, host._task_store = store, tasks
    host._account_quota = lambda connection: {}
    host._quota_reset_released = lambda binding, hit_at, stated: False
    failed = tasks.create_task(title="t", repository="o/r", executor_kind="opencode",
                               binding_ref="trae-cn-glm-5.3-max")
    tasks._conn.execute("UPDATE tasks SET status = 'FAILED', failure_classification = ? WHERE id = ?",
                        ("usage_limit", failed.id))
    tasks._conn.commit()
    connection = store.get_connection_public("magpie")

    def held(model_id):
        return CombinedTrustedHost._limit_hit_until(host, connection, store.get_binding_public(model_id.replace("/", "-")))

    assert held("trae-cn/glm-5.3-max") is not None
    assert held("trae-cn/glm-5.3") is not None  # spends the same refused credits
    assert held("trae-cn/flash-free") is None  # free: another model's credit refusal is not its limit


@pytest.mark.parametrize("target,required", sorted(ENTITLEMENT_CONSUMERS.items()))
def test_admission_paths_use_the_shared_entitlement_api(target, required):
    import importlib
    import inspect
    module_name, _, qualname = target.partition(":")
    obj = importlib.import_module(module_name)
    for part in qualname.split("."):
        obj = getattr(obj, part)
    source = inspect.getsource(obj)
    missing = [name for name in required if name not in source]
    assert not missing, f"{target} no longer uses {missing}; route its quota judgement through resource_allowances"


def test_magpie_parsers_keep_the_entitlement_fields():
    """The evidence must survive discovery: dropped fields were how #1471's data went unused."""
    models = magpie.parse_models({"object": "list", "data": [model("p/m", free=True, rate=0, rate_was=0.5)]})
    assert {k: models[0][k] for k in ("free", "rate", "rate_was")} == {"free": True, "rate": 0.0, "rate_was": 0.5}
    [parsed] = magpie.parse_quotas({"object": "list", "data": [account("p", window("Credits", 100, aside=True),
                                                                        window("Total", 50))]}, NOW)
    assert [w.get("aside") for w in parsed["windows"]] == [True, None]
