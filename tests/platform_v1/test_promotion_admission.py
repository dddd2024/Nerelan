"""Provider-free routing regression: the cost and quota decisions are independent."""
from datetime import datetime, timedelta, timezone
import json
import time
from urllib.parse import urlsplit

import pytest

from reverse_agent.model_access import magpie
from reverse_agent.platform_v1 import binding_resolver, resource_allowances as ra
from reverse_agent.platform_v1.goal_service import PlannedTask
from reverse_agent.platform_v1.group_sync import plan_group_sync
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError
from test_model_router import fixture_host


@pytest.mark.parametrize("shape", ["direct", "tokens", "generic"])
@pytest.mark.parametrize("case", ["confirmed", "discount", "expired", "wrong_scope", "missing_scope",
                                  "foreign_scope", "no_expiry", "aside", "low_headroom",
                                  "anonymous", "aged", "stale", "ambiguous", "unknown",
                                  "account_room", "catalog_zero", "binding_wrong_account", "binding_same_account"])
def test_route_consumes_only_validated_free_promotions(monkeypatch, tmp_path, shape, case):
    assert_route(monkeypatch, tmp_path, shape, case)


@pytest.mark.parametrize("shape", ["direct", "tokens"])
@pytest.mark.parametrize("case", ["ordinary", "ordinary_spent", "ordinary_aside"])
def test_real_model_quota_and_informational_window(monkeypatch, tmp_path, shape, case):
    assert_route(monkeypatch, tmp_path, shape, case)


def assert_route(monkeypatch, tmp_path, shape, case):
    # Keep a subscription route eligible for no-paid routing even if it is not
    # zero-cost, so the actual account exhaustion gate must make this decision.
    now = datetime.now(timezone.utc)
    model = "model1"
    model_id = f"workbuddy/{model}"
    names = {"direct": model, "tokens": f"{model} tokens", "generic": "Launch promotion"}
    promo = {"name": names[shape], "used": 10, "remaining": 90, "limit": 100,
             "promotional": True, "models": [model_id],
             "freeUntil": (now + timedelta(hours=1)).isoformat()}
    if case in {"ordinary", "ordinary_spent", "ordinary_aside"}:
        promo = {k: v for k, v in promo.items() if k not in {"promotional", "models", "freeUntil"}}
        promo["resetsAt"] = (now + timedelta(hours=1)).isoformat()
        if case == "ordinary_spent":
            promo.update(used=100, remaining=0)
        elif case == "ordinary_aside":
            promo["aside"] = True
    elif case == "discount":
        promo["promoUntil"] = promo.pop("freeUntil")
    elif case == "expired":
        promo["freeUntil"] = (now - timedelta(hours=1)).isoformat()
    elif case == "wrong_scope":
        promo["models"] = ["workbuddy/other"]
    elif case == "missing_scope":
        promo.pop("models")
    elif case == "foreign_scope":
        promo["models"] = ["other/model1"]
    elif case == "no_expiry":
        promo.pop("freeUntil")
    elif case == "aside":
        promo["aside"] = True
    elif case == "low_headroom":
        promo.update(used=95, remaining=5)
    if case in {"unknown", "account_room", "catalog_zero"}:
        windows = []
    else:
        windows = [promo]
    used = 40 if case == "account_room" else 100
    windows.insert(0, {"name": "Total credits", "used": used, "remaining": 100-used})
    account = {"provider": "workbuddy", "kind": "subscription", "plan": "test",
               "readAt": (now - timedelta(seconds=1000 if case == "stale" else 0)).isoformat(),
               "windows": windows}
    if case != "anonymous":
        account["user"] = "account-one"
    accounts = [account]
    if case == "ambiguous":
        accounts.append(dict(account, user="account-two"))
    models = [{"id": model_id, "free": False, "rate": 1.0}]
    if case == "unknown":
        models = [{"id": model_id}]
    elif case == "catalog_zero":
        models = [{"id": model_id, "free": True, "rate": 0}]
    snapshot = {"status": "available", "version": "fixture-only",
                "accounts": magpie.parse_quotas({"object": "list", "data": accounts}, now),
                "models": magpie.parse_models({"object": "list", "data": models})}
    confirmed = case in {"confirmed", "catalog_zero", "binding_same_account", "ordinary"}
    assert_snapshot_route(monkeypatch, tmp_path, snapshot, model_id,
                          confirmed=confirmed, allowed=confirmed or case in {"account_room", "stale", "ambiguous"},
                          case=case, now=now)


@pytest.mark.parametrize("case,model_id,confirmed,hold_window", [
    ("same_promo", "workbuddy/credit-model", False, "Total credits"),
    ("same_promo", "workbuddy/free-model", True, None),
    ("foreign_promo", "raccoon/credit-model", False, "Total credits"),
    ("foreign_ordinary", "raccoon/credit-model", False, "model1"),
    ("foreign_catalog", "raccoon/credit-model", False, "model1"),
    ("same_ordinary", "workbuddy/model1", True, None),
    ("same_ordinary", "workbuddy/credit-model", False, "Total credits"),
])
def test_a_model_offer_title_cannot_hide_the_account_credit_window(
        monkeypatch, tmp_path, case, model_id, confirmed, hold_window):
    now = datetime.now(timezone.utc)

    def account(provider, user, windows):
        return {"provider": provider, "kind": "subscription", "plan": "test", "user": user,
                "readAt": now.isoformat(), "windows": windows}

    def window(name, used, **extra):
        return {"name": name, "used": used, "remaining": 100 - used, **extra}

    paid = window("Total credits", 100, limit=100)
    if case.endswith("promo"):
        offer = window("Total credits", 10, limit=100, promotional=True,
                       models=["workbuddy/free-model"],
                       freeUntil=(now + timedelta(hours=1)).isoformat())
        workbuddy_windows = [paid, offer]
        target = "workbuddy/free-model"
    else:
        # A true direct model allowance at WorkBuddy is only model-owned
        # there. Raccoon's identically titled, ordinary account window
        # (no model quota limit or catalog leaf at Raccoon) still gates it.
        offer = window("model1", 10, limit=100,
                       resetsAt=(now + timedelta(hours=1)).isoformat())
        workbuddy_windows = [paid, offer] if case != "foreign_catalog" else [paid]
        target = "workbuddy/model1"
    accounts = [account("workbuddy", "account-one", workbuddy_windows)]
    if case.startswith("foreign"):
        accounts.append(account("raccoon", "account-two",
                                [window("Total credits" if case == "foreign_promo" else "model1", 100)]))
    models = [{"id": mid, "free": False, "rate": 1.0}
              for mid in sorted({model_id, target})]
    snapshot = {"status": "available", "version": "fixture-only",
                "accounts": magpie.parse_quotas({"object": "list", "data": accounts}, now),
                "models": magpie.parse_models({"object": "list", "data": models})}
    assert_snapshot_route(monkeypatch, tmp_path, snapshot, model_id, confirmed=confirmed,
                          allowed=confirmed, case=case, now=now, hold_window=hold_window,
                          expected_entitlement=ra.MODEL_ALLOWANCE if confirmed else ra.ACCOUNT_CREDITS,
                          # Treat Raccoon as an explicit Owner-configured subscription in
                          # the fixture; otherwise paid_api would mask its quota gate.
                          owner={"models": {model_id: {"cost_class": "subscription"}}}
                          if model_id.startswith("raccoon/") else {})
    if case.startswith("same"):
        plan = plan_group_sync(models, snapshot, min_providers=1, now=now)
        members = {member for group in plan["groups"].values() for member in group["members"]}
        excluded = {entry["member"]: entry["reason"] for entry in plan["diff"]["removed_unhealthy"]}
        assert (model_id in members) is confirmed
        if not confirmed:
            assert excluded[model_id] == "quota_exhausted"


def test_ordinary_allowance_titles_cannot_be_borrowed_across_accounts():
    now = datetime.now(timezone.utc)
    model_id = "workbuddy/model1"
    def parsed(user):
        return magpie.parse_quotas({"object": "list", "data": [
            {"provider": "workbuddy", "kind": "subscription", "plan": "test", "user": user,
             "readAt": now.isoformat(), "windows": [{"name": "model1 tokens", "limit": 100,
                                                   "used": 100, "remaining": 0}]}
        ]}, now)[0]
    original, other = parsed("account-one"), parsed("account-two")
    allowances = ra.read_allowances({"status": "available", "accounts": [original],
                                     "models": magpie.parse_models({"object": "list", "data": [
                                         {"id": model_id, "free": False, "rate": 1.0}
                                     ]})}, now=now.timestamp())
    # The explicit ordinary allowance belongs only to the observed account;
    # a same-title raw window on another account cannot be removed by it.
    assert ra.own_windows(model_id, original["windows"], allowances,
                          account_ref=original["account_ref"]) == original["windows"]
    assert not ra.account_windows(original["windows"], allowances, provider="workbuddy",
                                  account_ref=original["account_ref"])
    assert not ra.own_windows(model_id, other["windows"], allowances, account_ref=other["account_ref"])
    assert ra.account_windows(other["windows"], allowances, provider="workbuddy",
                              account_ref=other["account_ref"]) == other["windows"]


def assert_snapshot_route(monkeypatch, tmp_path, snapshot, model_id, *, confirmed, allowed,
                          case, now, hold_window=None, expected_entitlement=None, owner=None):
    owner = owner or {}
    if owner:
        (tmp_path / "model_routing_overrides.json").write_text(json.dumps(owner), encoding="utf-8")
    monkeypatch.setenv("REVERSE_AGENT_MAGPIE_URL", "http://127.0.0.1:3425")
    monkeypatch.delenv("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED", raising=False)
    monkeypatch.setattr(magpie, "magpie_enabled", lambda env: True)
    monkeypatch.setattr(magpie, "fetch_magpie_snapshot", lambda *a, **kw: snapshot)
    host = fixture_host(monkeypatch, tmp_path)
    monkeypatch.delattr(host, "_quota_check")
    host._task_store = TaskStore(":memory:")
    monkeypatch.setattr(host, "_should_refresh_magpie_quotas", lambda *a, **kw: False)
    monkeypatch.setattr(host, "_observe_quota_resets", lambda *a: None)
    # Use the real merge to derive resource provenance AND account readings.
    merged = host._merge_magpie_quotas({})
    monkeypatch.setattr(host, "_subscription_quotas", lambda: merged)
    connection_identity = {}
    if case == "binding_wrong_account":
        connection_identity["account_ref"] = "different-account"
    elif case == "binding_same_account":
        connection_identity["account_ref"] = snapshot["accounts"][0]["account_ref"]
    host._store.upsert_connection({**connection_identity, "connection_id": "tariff", "name": "Fixture",
                                   "provider": "openai-compatible", "auth_method": "none",
                                   "base_url": "http://127.0.0.1:3425/v1"})
    host._store.upsert_binding({"binding_id": "tariff", "name": "Fixture", "executor_id": "opencode",
                                "connection_id": "tariff", "model_id": model_id})
    host._store.refresh_executor_availability(lambda: {"opencode": "fixture/opencode"})
    monkeypatch.setattr(host, "_runnable_bindings", lambda: {"tariff"})
    if case == "aged":
        monkeypatch.setattr(time, "time", lambda: now.timestamp() + 901)
    binding = host._store.get_binding_public("tariff")
    connection = host._store.get_connection_public("tariff")
    allowances = host._resource_allowances()
    cost, _ = ra.effective_cost(binding, connection, owner, allowances, now=time.time())
    entitlement = ra.model_entitlement(model_id, allowances, now=time.time())
    quota = host._quota_check(binding)
    decision = None
    try:
        decision = host._resolve_task_model(PlannedTask("T1", "Edit", "Edit locally", difficulty=2),
                                            probe_availability=False)
        outcome = decision["binding_ref"]
    except TaskStoreError as exc:
        outcome = next(row["filter"] for row in exc.decision["excluded_candidates"] if row["binding_id"] == "tariff")
    # Exercise the explicit/pinned binding's actual dispatch boundary as
    # well; fake only the Model Control GET transport with real store rows.
    control_reads = []
    def model_control(url, *_):
        path = urlsplit(url).path
        control_reads.append(path)
        endpoint, identifier = path.rsplit("/", 1)
        return 200, {
            "/api/bindings": host._store.get_binding_public,
            "/api/connections": host._store.get_connection_public,
            "/api/executors": host._store.get_executor_public,
        }[endpoint](identifier)
    monkeypatch.setattr(binding_resolver, "_http_get_json", model_control)
    resolver = host._binding_resolver_factory("http://127.0.0.1:1")
    try:
        dispatch = resolver.resolve("tariff", task_executor="opencode").binding_ref
    except binding_resolver.BindingResolutionError as exc:
        dispatch = str(exc)
    print(model_id, case, cost, entitlement["kind"], quota, outcome, dispatch, control_reads)
    if expected_entitlement is not None:
        assert entitlement["kind"] == expected_entitlement
    assert cost == ("free" if confirmed else "subscription")
    if allowed:
        assert quota is None
        assert outcome == "tariff"
        chosen = next(row for row in decision["candidates"] if row["binding_id"] == "tariff")
        assert chosen["cost_class"] == cost
        assert (chosen["cost"] == 0) is confirmed
        assert dispatch == "tariff" and len(control_reads) == 3
    else:
        assert quota is not None and quota.get("reason") == "observed_exhausted"
        if hold_window is not None:
            assert quota["window"] == hold_window
        assert outcome == "quota_exhausted"
        assert dispatch == "quota_exhausted:observed_exhausted" and not control_reads
