"""Account identity and shared routing constraints, without provider calls."""
from datetime import datetime, timezone
from types import SimpleNamespace
import json
import sqlite3
import pytest

from reverse_agent.platform_v1.routing_inputs import binding_accounts
from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost
from test_model_router import candidate, choose


GROUPS = {"group/shared": {"members": ["raccoon/a", "workbuddy/b"]}}
PROVIDERS = {"raccoon": ["r1"], "workbuddy": ["w1"], "workbuddy-ai": ["w2", "w3"]}


def test_account_resolver_variants_groups_and_unknown_relations():
    assert binding_accounts("raccoon/a", PROVIDERS) == {"r1"}
    assert binding_accounts("raccoon/other", PROVIDERS) == {"r1"}
    assert binding_accounts("magpie/group/shared", PROVIDERS, GROUPS) == {"r1", "w1"}
    assert not binding_accounts("token-sensenova/a", PROVIDERS)
    assert not binding_accounts("workbuddy-ai/a", PROVIDERS)
    assert not binding_accounts("group/missing", PROVIDERS, GROUPS)
    assert not binding_accounts("group/shared", {"raccoon": ["r1"]}, GROUPS)


def make_host():
    h = CombinedTrustedHost.__new__(CombinedTrustedHost)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE tasks (id TEXT, binding_ref TEXT, status TEXT, failure_classification TEXT, "
                 "failure_detail TEXT, failure_reset_at TEXT, failure_at TEXT, updated_at TEXT)")
    bindings = [{"binding_id": key, "connection_id": "magpie", "model_id": model}
                for key, model in (("direct", "raccoon/a"), ("variant", "raccoon/c"),
                                   ("group", "group/shared"), ("other", "workbuddy/b"))]
    connection = {"connection_id": "magpie", "base_url": "http://127.0.0.1:3425/v1"}
    h._store = SimpleNamespace(list_connections_public=lambda: [connection])
    h._task_store = SimpleNamespace(_conn=conn)
    h._bindings_snapshot = lambda: bindings
    h._routing_groups = lambda: GROUPS
    h._magpie_provider_accounts = PROVIDERS
    h._resource_allowances = lambda: {}
    h._subscription_quotas = lambda: {}
    h._account_quota = lambda c: {}
    h._quota_reset_released = lambda *args: False
    return h, conn, bindings, connection


def fail(conn, binding, detail=""):
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("INSERT INTO tasks VALUES (?, ?, 'FAILED', 'rate_limit_hit', ?, '', ?, ?)",
                 (binding, binding, detail, now, now))


def test_direct_hold_blocks_single_account_group_but_not_healthy_failover():
    h, db, bindings, connection = make_host()
    fail(db, "direct")
    assert h._limit_hit_until(connection, bindings[1]) is not None
    assert h._limit_hit_until(connection, bindings[2]) is None
    h._routing_groups = lambda: {"group/shared": {"members": ["raccoon/a", "raccoon/c"]}}
    assert h._limit_hit_until(connection, bindings[2]) is not None


@pytest.mark.parametrize("detail", ["429 upstream raccoon/a refused", "429 account r1", "429 provider raccoon",
                                    "429 from Raccoon/a.", "429 from RACCOON/a...", "429 provider Raccoon."])
def test_group_member_error_holds_only_named_account(detail):
    h, db, bindings, connection = make_host()
    fail(db, "group", detail)
    assert h._limit_hit_until(connection, bindings[0]) is not None
    assert h._limit_hit_until(connection, bindings[3]) is None


def test_unattributed_group_error_does_not_invent_account_evidence():
    h, db, bindings, connection = make_host()
    fail(db, "group", "429")
    assert h._limit_hit_until(connection, bindings[0]) is None
    assert h._limit_hit_until(connection, bindings[3]) is None
    assert h._limit_hit_until(connection, bindings[2]) is not None
    h._routing_groups = lambda: {"group/shared": {"members": ["raccoon/a", "raccoon/c"]}}
    assert h._limit_hit_until(connection, bindings[2]) is not None
    assert h._limit_hit_until(connection, bindings[1]) is None


def test_group_refusal_uses_the_named_members_own_reset():
    h, db, bindings, connection = make_host()
    del h._quota_reset_released
    h._store.get_connection_public = lambda _: connection
    fail(db, "group", "429 upstream raccoon/a refused")
    seen = []

    def released(account, model, **kw):
        seen.append((account, model))
        return account == "r1" and model == "raccoon/a"

    h._control_store = SimpleNamespace(quota_resets=SimpleNamespace(released=released))
    assert h._limit_hit_until(connection, bindings[0]) is None
    assert h._limit_hit_until(connection, bindings[1]) is None
    assert seen == [("r1", "raccoon/a")] * 2
    h._control_store.quota_resets.released = lambda *a, **kw: False
    assert h._limit_hit_until(connection, bindings[0]) is not None
    assert h._limit_hit_until(connection, bindings[2]) is None


@pytest.mark.parametrize("kind", ["api_error_429", "executor_stalled"])
@pytest.mark.parametrize("detail", ["candidates raccoon/a workbuddy/b", "candidates: raccoon/a, workbuddy/b.",
                                    "candidates: WorkBuddy/b, raccoon/a.", "Raccoon/a or WorkBuddy/b",
                                    "not-raccoon/a", "raccoon/a.more", "unknown/raccoon/a", "raccoon.invalid"])
def test_group_failure_listing_alternatives_has_no_single_account_attribution(kind, detail):
    h, db, bindings = quota_host()
    now = datetime.now(timezone.utc).isoformat()
    db.execute("INSERT INTO tasks VALUES ('g', 'group', 'FAILED', ?, ?, '', ?, ?)",
               (kind, detail, now, now))
    assert h._quota_check(bindings[2], task_specific=True)["decision"] == "switch"
    assert h._quota_check(bindings[0], task_specific=True) is None
    assert h._quota_check(bindings[3], task_specific=True) is None


def test_member_tokens_preserve_dotted_model_ids_and_opaque_account_case():
    h, _, bindings, _ = make_host()
    groups = {"group/shared": {"members": ["raccoon/glm-5.4", "workbuddy/glm-5.4"]}}
    def identify(text):
        return h._group_failure_members(bindings[2], text, groups)

    assert identify("429 from Raccoon/glm-5.4.") == ("raccoon/glm-5.4",)
    assert identify("raccoon/glm-5.4.1") == ()
    assert identify("Raccoon/glm-5.4, workbuddy/glm-5.4.") == ()
    assert identify("unknown account R1") == ()


def quota_host():
    h, db, bindings, connection = make_host()
    h._store.list_bindings_public = lambda: bindings
    h._store.get_connection_public = lambda _: connection
    return h, db, bindings


def test_group_combines_real_member_refusals_and_observed_exhaustion():
    from test_gateway_upstream_exhaustion import reading, LATER
    h, db, bindings = quota_host()
    h._magpie_account_readings = {"r1": reading("raccoon", ("Credits", 40, LATER)),
                                  "w1": reading("workbuddy", ("Credits", 100, LATER))}
    fail(db, "direct")
    assert h._quota_check(bindings[0], task_specific=True)["reason"] == "limit_hit"
    assert h._quota_check(bindings[3], task_specific=True)["reason"] == "observed_exhausted"
    hit = h._quota_check(bindings[2], task_specific=True)
    assert hit["decision"] == "switch" and hit["reason"] == "limit_hit"
    h._magpie_account_readings["w1"] = reading("workbuddy", ("Credits", 40, LATER))
    assert h._quota_check(bindings[2], task_specific=True) is None
    h._magpie_account_readings["w1"] = reading("workbuddy", ("Credits", 100, LATER), state="STALE")
    assert h._quota_check(bindings[2], task_specific=True) is None


@pytest.mark.parametrize("failed", [("direct", "other"), ("group",)])
def test_cooling_group_keeps_route_scope_and_a_complete_quota_verdict(failed):
    h, db, bindings = quota_host()
    now = datetime.now(timezone.utc).isoformat()
    for ref in failed:
        db.execute("INSERT INTO tasks VALUES (?, ?, 'FAILED', 'executor_stalled', '', '', ?, ?)",
                   (ref, ref, now, now))
    verdict = h._quota_check(bindings[2], task_specific=True)
    assert verdict["decision"] == "switch" and verdict["reason"] == "liveness_cooldown"
    assert verdict["upstream"] and verdict["until"]
    if failed == ("group",):
        assert h._liveness_cooldown(bindings[0]) is None
        assert h._liveness_cooldown(bindings[3]) is None


def test_direct_hold_resolution_does_not_reload_the_catalog_per_variant():
    h, db, bindings, connection = make_host()
    bindings.extend(dict(bindings[3], binding_id=f"other-{i}") for i in range(100))
    calls = []
    h._store.list_connections_public = lambda: calls.append("connections") or [connection]
    h._routing_groups = lambda: calls.append("groups") or GROUPS
    fail(db, "group", "429 upstream raccoon/a")
    assert h._limit_hit_until(connection, bindings[0]) is not None
    assert calls.count("connections") <= 1
    assert calls.count("groups") <= 1


def test_an_allowance_scoped_model_does_not_inherit_another_models_group_error(monkeypatch):
    h, db, bindings, connection = make_host()
    fail(db, "group", "429 upstream raccoon/a")
    from reverse_agent.platform_v1 import resource_allowances
    monkeypatch.setattr(resource_allowances, "account_windows_gate", lambda _: False)
    assert h._limit_hit_until(connection, bindings[1]) is None
    assert h._limit_hit_until(connection, bindings[0]) is not None


def test_an_unknown_group_keeps_its_own_refusal_without_blocking_siblings():
    h, db, bindings, connection = make_host()
    h._routing_groups = lambda: {}
    fail(db, "group", "429")
    assert h._limit_hit_until(connection, bindings[2]) is not None
    assert h._limit_hit_until(connection, bindings[0]) is None


def test_an_explicit_group_concurrency_limit_survives_member_account_counting():
    h, db, bindings, connection = make_host()
    db.execute("INSERT INTO tasks (id, binding_ref, status) VALUES ('g', 'group', 'RUNNING')")
    limits = {"group:shared": {"max_in_flight": 1}, "raccoon": {"max_in_flight": 2}}
    counts = h._in_flight_by_upstream({b["binding_id"]: b for b in bindings},
                                      {"magpie": connection}, pool_limits=limits)
    assert counts["group:shared"] == counts["account:r1"] == 1


def test_direct_and_group_in_flight_share_account_counters_and_router_cap():
    h, db, bindings, connection = make_host()
    for key in ("direct", "group"):
        db.execute("INSERT INTO tasks (id, binding_ref, status) VALUES (?, ?, 'RUNNING')", (key, key))
    limits = {"raccoon": {"max_in_flight": 2}, "workbuddy": {"max_in_flight": 3}}
    counts = h._in_flight_by_upstream({b["binding_id"]: b for b in bindings}, {"magpie": connection}, pool_limits=limits)
    assert counts == {"account:r1": 2, "account:w1": 1, "raccoon": 2, "workbuddy": 1, "group:shared": 1}
    row = candidate("shared", "flash-lite", account_pools=h._binding_pool_entries(bindings[2], {"magpie": connection}, limits))
    from reverse_agent.platform_v1.model_router import ModelSelectionError
    with pytest.raises(ModelSelectionError):
        choose([row], pool_limits=limits, in_flight_by_upstream=counts)
    assert choose([row], pool_limits=limits, in_flight_by_upstream={"account:r1": 1})["binding_ref"] == "shared"


def test_group_liveness_requires_every_member_account_to_be_cooling():
    import time
    h, db, bindings, connection = make_host()
    h._store.list_bindings_public = lambda: bindings
    now = datetime.now(timezone.utc).isoformat()
    db.execute("INSERT INTO tasks VALUES ('stall', 'direct', 'FAILED', 'executor_stalled', '', '', ?, ?)", (now, now))
    assert h._liveness_cooldown(bindings[2]) is None
    db.execute("INSERT INTO tasks VALUES ('stall2', 'other', 'FAILED', 'executor_stalled', '', '', ?, ?)", (now, now))
    assert h._liveness_cooldown(bindings[2])["until"] > time.time()


def test_router_upstream_keys_share_identity_across_group_and_direct():
    from reverse_agent.platform_v1.model_router import upstream_keys
    assert upstream_keys({"account_refs": ["r1", "w1"]}).intersection(
        upstream_keys({"account_refs": ["r1"]})) == {"account:r1"}


def test_group_reserves_each_account_once_and_honors_shared_pool_override():
    h, db, bindings, connection = make_host()
    h._routing_groups = lambda: {"group/shared": {"members": ["raccoon/a", "raccoon/c"]}}
    db.execute("INSERT INTO tasks (id, binding_ref, status) VALUES ('g', 'group', 'RUNNING')")
    by_id = {b["binding_id"]: b for b in bindings}
    limits = {"raccoon": {"max_in_flight": 1, "shared_account_pool": "owner-pool"}}
    assert h._in_flight_by_upstream(by_id, {"magpie": connection}, pool_limits=limits) == {
        "owner-pool": 1, "account:r1": 1, "group:shared": 1}
    assert h._in_flight_by_upstream(by_id, {"magpie": connection}, exclude_task_id="g", pool_limits=limits) == {}


def test_same_pool_and_account_members_keep_the_tighter_cap_once():
    h, db, bindings, connection = make_host()
    h._magpie_provider_accounts = dict(PROVIDERS, workbuddy=["r1"])
    limits = {"raccoon": {"max_in_flight": 3}, "workbuddy": {"max_in_flight": 1, "shared_account_pool": "raccoon"}}
    entries = h._binding_pool_entries(bindings[2], {"magpie": connection}, limits)
    assert len(entries) == 3
    assert dict(entries) == {"group:shared": {}, "account:r1": {"max_in_flight": 1}, "raccoon": {"max_in_flight": 1}}


@pytest.mark.parametrize("alias,shared,same_account", [
    ("workbuddy", "raccoon", False),
    ("group:shared", "raccoon", False),
    ("workbuddy", "owner-pool", True),
])
@pytest.mark.parametrize("reverse", [False, True])
def test_shared_pool_and_account_are_both_enforced_before_claim(tmp_path, alias, shared, same_account, reverse):
    from reverse_agent.platform_v1.routing_inputs import effective_pool_limits
    from reverse_agent.platform_v1.run_store import TaskStoreError
    h, db, bindings, connection = make_host()
    if same_account:
        h._magpie_provider_accounts = dict(PROVIDERS, workbuddy=["r1"])
    h._routing_groups = lambda: {"group/shared": {"members": ["workbuddy/b"]}}
    h._store.list_bindings_public = lambda: bindings
    h._store.get_connection_public = lambda _: connection
    h._store._state_path = tmp_path / "model_setup_state.json"
    overrides = {"pool_limits": {alias: {"max_in_flight": 1, "shared_account_pool": shared}}}
    (tmp_path / "model_routing_overrides.json").write_text(json.dumps(overrides), encoding="utf-8")
    peer = "group" if alias == "group:shared" else "other"
    active, waiting = (peer, "direct") if reverse else ("direct", peer)
    db.execute("INSERT INTO tasks (id, binding_ref, status) VALUES ('active', ?, 'RUNNING')", (active,))
    by_id = {b["binding_id"]: b for b in bindings}
    limits = effective_pool_limits(overrides)
    connections = {"magpie": connection}
    counts = h._in_flight_by_upstream(by_id, connections, pool_limits=limits)
    entries = h._binding_pool_entries(by_id[waiting], connections, limits)
    row = candidate(waiting, "flash-lite", account_pools=entries)
    alternative = candidate("independent", "gpt-6")
    decision = choose([row, alternative], pool_limits=limits, in_flight_by_upstream=counts)
    assert decision["excluded_summary"] == {"pool_concurrency_limit": 1}
    assert decision["binding_ref"] == "independent"
    task = SimpleNamespace(id="new", binding_ref=waiting, status="QUEUED", executor_kind="opencode")
    with pytest.raises(TaskStoreError, match="QUOTA_WAIT:pool_concurrency_limit"):
        h._prepare_task_quota(task)
    db.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id='active'")
    h._prepare_task_quota(task)


def test_native_subscription_preference_cannot_escape_an_occupied_named_pool():
    from reverse_agent.platform_v1.model_router import ModelSelectionError, select_model
    from test_model_router import astra_pair
    h, db, bindings, connection = make_host()
    bindings[0]["model_id"] = "zcode/a"  # the named target has no own cap
    h._magpie_provider_accounts = {"zcode": ["z1"]}
    db.execute("INSERT INTO tasks (id, binding_ref, status) VALUES ('active','direct','RUNNING')")
    limits = {"a": {"max_in_flight": 1, "shared_account_pool": "zcode"}}
    counts = h._in_flight_by_upstream({b["binding_id"]: b for b in bindings},
                                      {"magpie": connection}, pool_limits=limits)
    pair, options = astra_pair("gpt-6-astra")
    assert select_model(pair, pool_limits=limits, **options)["model_id"] == "gpt-6.3-astra"
    with pytest.raises(ModelSelectionError) as exc:
        select_model(pair, pool_limits=limits, in_flight_by_upstream=counts, **options)
    assert exc.value.decision["excluded_summary"] == {"pool_concurrency_limit": 2}


def test_attributed_group_stall_cools_only_member_account():
    h, db, bindings, connection = make_host()
    h._store.list_bindings_public = lambda: bindings
    now = datetime.now(timezone.utc).isoformat()
    db.execute("INSERT INTO tasks VALUES ('stall', 'group', 'FAILED', 'executor_stalled', 'raccoon/a', '', ?, ?)", (now, now))
    assert h._liveness_cooldown(bindings[0]) is not None
    assert h._liveness_cooldown(bindings[3]) is None
    assert h._liveness_cooldown(bindings[2]) is None
