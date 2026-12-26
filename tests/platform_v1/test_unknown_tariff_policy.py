"""Unknown network tariffs must not enter the no-paid routing pool as free."""
from datetime import datetime, timedelta, timezone
import json
import time

import pytest

from reverse_agent.model_access.magpie import parse_models, parse_quotas
from reverse_agent.platform_v1 import resource_allowances as ra
from reverse_agent.platform_v1.goal_service import PlannedTask
from reverse_agent.platform_v1.owner_window import resolve_pool
from reverse_agent.platform_v1.routing_inputs import binding_cost_class
from reverse_agent.platform_v1.run_store import TaskStoreError
from test_model_router import fixture_host

GATEWAY = {"connection_id": "tariff", "auth_method": "none", "base_url": "http://127.0.0.1:3425/v1"}


def raw_account(now, provider="vendor", *, user="account-one", age=0):
    raw = {"provider": provider, "kind": "subscription", "plan": "test",
           "readAt": (now - timedelta(seconds=age)).isoformat(),
           "windows": [{"name": "Credits", "used": 10, "remaining": 90}]}
    if user is not None:
        raw["user"] = user
    return raw


def evidence(now, *accounts, models):
    return ra.read_allowances({
        "status": "available",
        "accounts": parse_quotas({"object": "list", "data": list(accounts)}, now),
        "models": parse_models({"object": "list", "data": list(models)}),
    }, now=now.timestamp())


def route_host(monkeypatch, tmp_path, model_id, *, free_status="unknown", allowances=None):
    host = fixture_host(monkeypatch, tmp_path)
    host._store.upsert_connection({**GATEWAY, "name": "Tariff", "provider": "openai-compatible"})
    host._store.upsert_binding({"binding_id": "tariff", "name": "Tariff", "executor_id": "opencode",
                                "connection_id": "tariff", "model_id": model_id})
    # Get the free status through the actual store's persisted catalog projection.
    host._store.record_model_catalog("tariff", [model_id], {model_id: {"free_status": free_status}})
    assert host._store.get_binding_public("tariff")["free_status"] == free_status
    monkeypatch.setattr(host, "_runnable_bindings", lambda: {"tariff"})
    monkeypatch.setattr(host, "_resource_allowances", lambda **kw: allowances or {})
    return host


def route(host):
    return host._resolve_task_model(PlannedTask("T1", "Edit", "Edit locally", difficulty=2))


def assert_paid_block(host):
    with pytest.raises(TaskStoreError, match="no_runnable_model") as caught:
        route(host)
    reasons = {row["binding_id"]: row["filter"] for row in caught.value.decision["excluded_candidates"]}
    assert reasons["tariff"] == "paid_spend_disabled"


@pytest.mark.parametrize("model_id,free_status", [
    ("vendor/model-free", "unconfirmed_free"),
    ("vendor/model:free", "paid"),
    ("vendor/model:free", "unknown"),
    ("vendor/model", "free"),  # a stored catalog observation has no account freshness
    ("vendor/model", "unknown"),
    ("opencode-zen-free/model", "paid"),
    ("token-sensenova/model", "unconfirmed_free"),
    ("unpriced", "unknown"),   # a keyless gateway does not imply zero cost
])
def test_unknown_network_tariff_is_blocked_in_actual_router_and_static_pool(monkeypatch, tmp_path, model_id, free_status):
    host = route_host(monkeypatch, tmp_path, model_id, free_status=free_status)
    assert_paid_block(host)
    assert "tariff" not in {row["binding_ref"] for row in resolve_pool(host._store, {})[0]}


@pytest.mark.parametrize("case", ["zero", "paid", "conflict", "explicit_not_free", "wrong_model",
                                    "missing_account", "anonymous", "ambiguous", "stale", "aged", "foreign",
                                    "duplicate_conflict", "wrong_account", "known_paid"])
def test_fresh_exact_account_zero_is_distinct_from_unknown_and_paid(monkeypatch, tmp_path, case):
    now = datetime.now(timezone.utc)
    model_id = "vendor/model-free"
    rows = [{"id": model_id, "free": True, "rate": 0}]
    accounts = [raw_account(now)]
    if case == "paid":
        rows = [{"id": model_id, "free": False, "rate": .5}]
    elif case == "conflict":
        rows = [{"id": model_id, "free": True, "rate": .5}]
    elif case == "explicit_not_free":
        rows = [{"id": model_id, "free": False, "rate": 0}]
    elif case == "duplicate_conflict":
        rows.append({"id": model_id, "free": False, "rate": .5})
    elif case == "wrong_model":
        rows = [{"id": "vendor/other", "rate": 0}]
    elif case == "missing_account":
        accounts = []
    elif case == "anonymous":
        accounts = [raw_account(now, user=None)]
    elif case == "ambiguous":
        accounts.append(raw_account(now, user="account-two"))
    elif case == "stale":
        accounts = [raw_account(now, age=1000)]
    elif case == "foreign":
        accounts = [raw_account(now, provider="other")]
    allowances = evidence(now, *accounts, models=rows)
    if case == "aged":
        # The previously valid reading must not grant free after cache expiry.
        monkeypatch.setattr(time, "time", lambda: now.timestamp() + 901)
    host = route_host(monkeypatch, tmp_path, model_id,
                      free_status="paid" if case == "known_paid" else "unconfirmed_free", allowances=allowances)
    if case == "wrong_account":
        # A connection scoped to a different account cannot borrow the offer.
        host._store.upsert_connection({**GATEWAY, "provider": "openai-compatible", "name": "Wrong account",
                                       "account_ref": "another-account"})
    if case == "zero":
        result = route(host)
        assert result["binding_ref"] == "tariff"
        selected = next(row for row in result["candidates"] if row["binding_id"] == "tariff")
        assert selected["cost_class"] == "free" and selected["cost"] == 0
        assert selected["resources"]["free_model"]["account_ref"] == allowances["free_entitlement_accounts"]["vendor"]["account_ref"]
    else:
        assert_paid_block(host)


@pytest.mark.parametrize("owner_cost,expected", [("free", "free"), ("paid_api", "paid_api"),
                                                   ("subscription", "subscription")])
def test_explicit_owner_tariff_policy_keeps_precedence(monkeypatch, tmp_path, owner_cost, expected):
    now = datetime.now(timezone.utc)
    model_id = "vendor/model-free"
    allowances = evidence(now, raw_account(now), models=[{"id": model_id, "rate": 0}])
    host = route_host(monkeypatch, tmp_path, model_id, allowances=allowances)
    (tmp_path / "model_routing_overrides.json").write_text(json.dumps({
        "bindings": {"tariff": {"cost_class": owner_cost}},
    }))
    if owner_cost == "paid_api":
        assert_paid_block(host)
    else:
        result = route(host)
        selected = next(row for row in result["candidates"] if row["binding_id"] == "tariff")
        assert selected["cost_class"] == expected
        assert "free_model" not in selected.get("resources", {})
    assert binding_cost_class({"binding_id": "tariff", "model_id": model_id},
                              GATEWAY, {"bindings": {"tariff": owner_cost}}) == expected


def test_native_session_is_still_subscription_even_with_free_name():
    assert binding_cost_class({"model_id": "native-free"}, {"auth_method": "external_cli_session"}, {}) == "subscription"


@pytest.mark.parametrize("price", [{"free": False, "rate": 0}, {"rate": .8}, {"free": True, "rate": .8}])
def test_current_paid_catalog_defeats_legacy_free_provider_default(monkeypatch, tmp_path, price):
    now = datetime.now(timezone.utc)
    model_id = "opencode-zen-free/model"
    accounts = [raw_account(now, provider="opencode-zen-free")]
    allowances = evidence(now, *accounts, models=[{"id": model_id, **price}])
    host = route_host(monkeypatch, tmp_path, model_id, allowances=allowances)
    assert_paid_block(host)


@pytest.mark.parametrize("case", ["confirmed", "generic_promo", "no_expiry", "wrong_scope",
                                  "stale_account", "anonymous", "multi_group"])
def test_workbuddy_promotions_do_not_assume_free(monkeypatch, tmp_path, case):
    now = datetime.now(timezone.utc)
    model_id = "workbuddy/model"
    expiry = (now + timedelta(hours=1)).isoformat()
    window = {"name": "Launch promotion", "used": 0, "remaining": 100,
              "promotional": True, "freeUntil": expiry, "models": ["model"]}
    if case == "generic_promo":
        window["promoUntil"] = window.pop("freeUntil")  # only discount expiry, no zero promise
    elif case == "no_expiry":
        window.pop("freeUntil")
    elif case == "wrong_scope":
        window["models"] = ["other"]
    account = raw_account(now, provider="workbuddy",
                          age=1000 if case == "stale_account" else 0,
                          user=None if case == "anonymous" else "identified")
    account["windows"].append(window)
    allowances = evidence(now, account, models=[{"id": model_id, "rate": 1.0}])
    owner = {}
    binding = {"model_id": model_id}
    if case == "multi_group":
        binding = {"model_id": "group/model"}
        owner = {"groups": {"group/model": {"identity": "model", "members":
                                            [model_id, "other/model"]}}}
    cost, resources = ra.effective_cost(binding, GATEWAY, owner, allowances, now=now.timestamp())
    assert cost == ("free" if case == "confirmed" else "subscription")
    if case != "confirmed":
        assert "default_cost_class" not in resources.get("promotional_free", {})
        assert "default_cost_class" not in resources.get("allowance", {})


@pytest.mark.parametrize("name_kind", ["tokens", "direct"])
@pytest.mark.parametrize("case", ["confirmed", "ordinary", "discount", "expired", "wrong_scope",
                                  "missing_scope", "foreign_scope", "no_expiry", "aside", "low_headroom",
                                  "aged", "foreign_target"])
def test_named_promotion_never_falls_through_as_ordinary_allowance(monkeypatch, tmp_path, name_kind, case):
    """A named promotion must use its actual terms, not ordinary name inference."""
    now = datetime.now(timezone.utc)
    promo_model = "deepseek-v4-flash" if name_kind == "tokens" else "model1"
    model_id = f"workbuddy/{promo_model}"
    expiry = (now + timedelta(hours=1)).isoformat()
    window = {
        "name": f"{promo_model} tokens" if name_kind == "tokens" else promo_model,
        "used": 0, "remaining": 100, "limit": 100,
        "promotional": True, "models": [model_id], "freeUntil": expiry,
    }
    if case == "ordinary":
        window = {k: v for k, v in window.items() if k not in {"promotional", "models", "freeUntil"}}
    elif case == "discount":
        window["promoUntil"] = window.pop("freeUntil")
    elif case == "expired":
        window["freeUntil"] = (now - timedelta(hours=1)).isoformat()
    elif case == "wrong_scope":
        window["models"] = ["workbuddy/other"]
    elif case == "missing_scope":
        window.pop("models")
    elif case in {"foreign_scope", "foreign_target"}:
        window["models"] = [f"other/{promo_model}"]
    elif case == "no_expiry":
        window.pop("freeUntil")
    elif case == "aside":
        window["aside"] = True
    elif case == "low_headroom":
        window.update(used=95, remaining=5)
    account = raw_account(now, provider="workbuddy")
    # A spent ordinary credit window is the decision-relevant control:
    # mere discount or unproven promotional coverage does not waive it.
    account["windows"] = [{"name": "Total credits", "used": 100, "remaining": 0}, window]
    allowances = evidence(now, account, models=[
        {"id": model_id, "free": False, "rate": 1.0},
        {"id": f"other/{promo_model}", "free": False, "rate": 1.0},
    ])
    if case == "foreign_target":
        # Invalid foreign scope must not inject a separate provider's entitlement.
        entitlement = ra.model_entitlement(f"other/{promo_model}", allowances, now=now.timestamp())
        assert entitlement["kind"] == ra.ACCOUNT_CREDITS
        return
    effective_now = now.timestamp() + (901 if case == "aged" else 0)
    if case == "aged":
        monkeypatch.setattr(time, "time", lambda: effective_now)
    verified = case in {"confirmed", "ordinary"}
    binding = {"model_id": model_id, "free_status": "paid"}
    cost, resources = ra.effective_cost(binding, GATEWAY, {}, allowances, now=effective_now)
    assert cost == ("free" if verified else "subscription")
    entitlement = ra.model_entitlement(model_id, allowances, now=effective_now)
    assert entitlement["kind"] == (ra.MODEL_ALLOWANCE if verified else ra.ACCOUNT_CREDITS)
    assert ra.account_windows_gate(entitlement) is (not verified)
    if not verified:
        assert "default_cost_class" not in resources.get("allowance", {})
        assert "promotional_free" not in resources
    # Exercise the real trusted host selector with the observed paid catalog
    # row. A WorkBuddy subscription remains eligible, but not falsely zero.
    host = route_host(monkeypatch, tmp_path, model_id, free_status="paid", allowances=allowances)
    selected = next(row for row in route(host)["candidates"] if row["binding_id"] == "tariff")
    assert selected["cost_class"] == cost
    assert (selected["cost"] == 0) is verified
