"""Provider-free per-task router and trusted-host integration tests."""
from types import SimpleNamespace
import json

import pytest

from reverse_agent.platform_v1.agent_planner import extract_plan
from reverse_agent.platform_v1.goal_service import GoalService, PlannedTask
from reverse_agent.platform_v1.model_router import capability, prior_tier, select_model
from reverse_agent.platform_v1.model_profiles import compute_agent_profiles
from reverse_agent.platform_v1.run_store import TaskStoreError
from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost


def candidate(ref, model, cost="free", executor="opencode", **extra):
    return dict(binding_id=ref, model_id=model, cost_class=cost, executor_id=executor,
                review_connection={"auth_method": "api_key", "relay_required": True, "native_endpoint": "/chat/completions"},
                review_lease_provider=lambda r: None, enabled=True, availability={"state": "AVAILABLE", "reason": "fixture"}, **extra)


# Explicit fixture capability judgments; production has no name-based tier prior.
FIXTURE_TIERS = {"gpt-6.1-sol": 5, "gpt-6-sol": 5, "gpt-6": 5, "claude-sonnet-4-6": 5,
                 "opus": 5, "sonnet": 5, "kimi-k3": 4, "deepseek-v4-pro": 4,
                 "glm-5.3": 3, "gemini-flash": 3, "flash-lite": 2, "gemini-flash-lite": 2}
FIXTURE_TABLE = {model: {"tiers": {kind: tier for kind in ("code", "analysis", "writing", "review", "research_design")}}
                 for model, tier in FIXTURE_TIERS.items()}


def choose(candidates, **kwargs):
    kwargs.setdefault("capability_table", FIXTURE_TABLE)
    kwargs.setdefault("allow_paid", True)
    if "profiles" not in kwargs:
        kind = kwargs.get("kind", "code")
        kwargs["profiles"] = {row["binding_id"]: {"task_buckets": {
            f"{kind}:{FIXTURE_TIERS[row['model_id']]}": {"attempts": 3, "success_rate": 1., "timeouts": 0}}}
            for row in candidates if row["model_id"] in FIXTURE_TIERS}
    return select_model(candidates, difficulty=kwargs.pop("difficulty", 2),
                        kind=kwargs.pop("kind", "code"), **kwargs)


@pytest.mark.parametrize("model", ["gpt-6.1-sol", "claude-sonnet-4-6", "kimi-k3", "deepseek-v4-pro",
                                   "glm-5.3", "gemini-flash", "gemini-flash-lite", "new-small"])
def test_priors(model):
    assert prior_tier(model) == (2, True)


def test_measurements_override_only_with_enough_kind_and_difficulty_samples():
    bucket = {"attempts": 2, "success_rate": 1., "timeouts": 0}
    profile = {"task_buckets": {"analysis:4": bucket}}
    assert capability("unknown", profile, "analysis", 4) == (2, True)
    bucket["attempts"] = 3
    assert capability("unknown", profile, "analysis", 4) == (4, False)
    assert capability("unknown", profile, "code", 4) == (2, True)
    bucket.update(success_rate=.9, timeouts=2)
    assert capability("gpt-6-sol", profile, "analysis", 4) == (3, False)


def test_cheapest_qualifying_and_underpowered():
    pool = [candidate("small", "flash-lite"), candidate("large", "opus", "subscription"),
            candidate("api", "gpt-6-sol", "paid_api")]
    assert choose(pool)["binding_ref"] == "small"
    assert choose(pool, difficulty=4)["binding_ref"] == "large"
    result = choose(pool[:1], difficulty=5)
    assert result["reason"] == "underpowered" and result["underpowered"]
    json.dumps(result, allow_nan=False)


def test_quota_hold_prefers_same_tier_only_when_it_can_run():
    hold = {"decision": "quota_wait", "reason": "quota_capacity", "state": "UNKNOWN"}
    initial = candidate("initial", "opus", "subscription", quota_admission=hold)
    peer = candidate("peer", "gpt-6-sol", "subscription", quota_admission={"decision": "ok"})
    qualified = candidate("medium", "kimi-k3")
    weaker = candidate("weak", "flash-lite")
    options = {"difficulty": 3, "quota_held_binding": "initial", "quota_preferred_tier": 5}
    assert choose([initial, peer, qualified, weaker], **options)["binding_ref"] == "peer"
    assert choose([initial, dict(peer, quota_admission=hold), qualified, weaker], **options)["binding_ref"] == "medium"


def test_quota_placement_does_not_redefine_capability_retry_order():
    blocked = {"decision": "quota_wait", "reason": "quota_capacity", "state": "UNKNOWN"}
    candidates = [candidate("waiting", "opus", "subscription", quota_admission=blocked),
                  candidate("ready", "glm-5.3")]
    result = choose(candidates, difficulty=3, failed_model="kimi-k3", failed_tier=4)
    assert result["binding_ref"] == "waiting" and result["tier"] == 5


def test_success_then_speed_break_ties_and_quota_headroom_scales_cost():
    pool = [candidate("a", "opus", "subscription"), candidate("b", "sonnet", "subscription")]
    profiles = {"a": {"success_rate": .8, "median_ok_seconds": 10},
                "b": {"success_rate": .9, "median_ok_seconds": 50}}
    assert choose(pool, profiles=profiles)["binding_ref"] == "b"
    profiles["a"]["success_rate"] = .9
    assert choose(pool, profiles=profiles)["binding_ref"] == "a"
    pool[0]["quota_headroom"] = .2
    assert choose(pool, profiles=profiles)["binding_ref"] == "b"


def test_exploration_budget_is_injected_and_bounded_to_easy_tasks():
    pool = [candidate("known", "opus"), candidate("new", "unknown")]
    assert choose(pool, exploration_draw=.05)["reason"] == "exploration"
    assert choose(pool, exploration_draw=.1)["reason"] != "exploration"
    assert choose(pool, exploration_draw=0, exploration_budget=0)["reason"] != "exploration"
    assert choose(pool, difficulty=4, exploration_draw=0)["reason"] == "exploration"
    assert choose(pool, difficulty=5, exploration_draw=0)["reason"] != "exploration"


@pytest.mark.parametrize('cost,expiring,eligible', [
    ('free', False, True), ('subscription', True, True), ('subscription', False, False),
])
def test_thin_sample_binding_uses_existing_exploration_only(cost, expiring, eligible):
    from tests.platform_v1.test_capability_benchmarks import priors_for, profile
    from reverse_agent.platform_v1.routing_capabilities import CapabilityTable

    now = 1_800_000_000.
    table = CapabilityTable()
    table.benchmarks = priors_for()
    pool = [candidate('thin', 'm5', cost, resources=_expiring(now) if expiring else {}),
            candidate('proven', 'm4', 'subscription')]
    profiles = {'thin': profile(3, 2, 4), 'proven': profile(3, 5, 5)}
    options = dict(difficulty=3, kind='code', capability_table=table, profiles=profiles,
                   now=now, exploration_budget=.1)
    explored = select_model(pool, exploration_draw=.05, **options)
    assert explored['binding_ref'] == ('thin' if eligible else 'proven')
    if eligible:
        assert explored['reason'] == 'exploration'
        assert next(c for c in explored['candidates'] if c['binding_id'] == 'thin')['unproven']
    assert select_model(pool, exploration_draw=.9, **options)['binding_ref'] == 'proven'
    options['exploration_budget'] = 0
    assert select_model(pool, exploration_draw=0, **options)['binding_ref'] == 'proven'


def _expiring(now, *, reset_in=3600, plan_in=2 * 86400):
    return {"allowance": {"window": "GLM-5.4", "remaining_percent": 100., "resets_at": now + reset_in, "limit": 3e6},
            "plan_expiry": {"plan": "Start", "plan_until": now + plan_in, "renew": "off"}}


def test_expiring_unmeasured_allowance_explores_by_urgency_and_is_capped():
    now = 1_800_000_000.
    pool = [candidate("known", "opus"), candidate("plain-new", "unknown-a"),
            candidate("expiring", "unknown-b", resources=_expiring(now))]
    urgent = choose(pool, now=now, exploration_draw=.3)
    assert (urgent["binding_ref"], urgent["reason"]) == ("expiring", "exploration")
    # The most urgent unmeasured route is explored first even under the default budget.
    assert choose(pool, now=now, exploration_draw=.05)["binding_ref"] == "expiring"
    # Half of eligible first attempts still go to the measured route.
    assert choose(pool, now=now, exploration_draw=.5)["binding_ref"] == "known"
    # Bounds of ordinary exploration still hold: hard tasks, retries and reviews stay on evidence.
    assert choose(pool, now=now, difficulty=5, exploration_draw=0)["reason"] != "exploration"
    assert choose(pool, now=now, exploration_draw=0, failed_model="opus", failed_tier=5)["reason"] != "exploration"


def test_expiring_exploration_orders_by_urgency_reaches_subscriptions_and_respects_zero_budget():
    now = 1_800_000_000.
    later = candidate("later", "unknown-a", resources=_expiring(now, reset_in=20 * 3600, plan_in=6 * 86400))
    sooner = candidate("sooner", "unknown-b", cost="subscription", resources=_expiring(now))
    pool = [candidate("known", "opus"), later, sooner]
    assert choose(pool, now=now, exploration_draw=.3)["binding_ref"] == "sooner"
    assert choose([candidate("known", "opus"), sooner], now=now, exploration_draw=.3)["reason"] == "exploration"
    assert choose(pool, now=now, exploration_draw=0, exploration_budget=0)["reason"] != "exploration"
    cooling = {**sooner, "quota": {"reason": "liveness_cooldown", "until": now + 600}}
    assert choose([candidate("known", "opus"), cooling], now=now, exploration_draw=.3)["binding_ref"] == "known"


def test_expiring_allowance_does_not_explore_a_degraded_route():
    now = 1_800_000_000.
    cooling = candidate("expiring", "unknown-b", resources=_expiring(now),
                        quota={"decision": "switch", "reason": "estimated_shortfall"})
    assert choose([candidate("known", "opus"), cooling], now=now, exploration_draw=.3)["binding_ref"] == "known"
    unready = {**candidate("expiring", "unknown-b", resources=_expiring(now)), "availability": {"state": "UNKNOWN"}}
    assert choose([candidate("known", "opus"), unready], now=now, exploration_draw=.3)["binding_ref"] == "known"
    # No lapsing resource: the ordinary 10% budget applies.
    plain = candidate("plain-new", "unknown-a")
    assert choose([candidate("known", "opus"), plain], now=now, exploration_draw=.3)["binding_ref"] == "known"


@pytest.mark.parametrize("decision", ["switch", "warn"])
def test_unconfirmed_quota_shortfall_remains_eligible_with_penalty(decision):
    pool = [candidate("a", "flash-lite", quota={"decision": decision, "reason": "estimated_shortfall"})]
    result = choose(pool)
    assert result["binding_ref"] == "a"
    assert result["candidates"][0]["quota_penalty"] == 1
    assert result["candidates"][0]["score"][0] == 1
    assert choose(pool, pin="a")["binding_ref"] == "a"
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("reason", ["limit_hit", "limit_reached", "observed_exhausted"])
def test_confirmed_quota_exhaustion_is_unavailable_even_for_pins(reason):
    exhausted = candidate("a", "flash-lite", quota={"decision": "switch", "reason": reason})
    with pytest.raises(ValueError, match="no_runnable_model"):
        choose([exhausted])
    with pytest.raises(ValueError, match="pinned_model_unavailable"):
        choose([exhausted, candidate("b", "opus")], pin="a")


def test_pinned_refusal_names_pin_filter_and_survives_row_cap():
    from reverse_agent.platform_v1.model_router import ModelSelectionError
    pool = [candidate(f"x{i}", "opus", executor_available=False) for i in range(12)]
    pool.append(dict(candidate("pinned", "opus"), enabled=False))
    with pytest.raises(ModelSelectionError, match="pinned_model_unavailable") as caught:
        choose(pool + [candidate("ok", "opus")], pin="pinned")
    decision = caught.value.decision
    assert decision["pin"] == "pinned"
    assert decision["pin_filter"] == "executor_fitness"
    assert decision["excluded_candidates"][0]["binding_id"] == "pinned"
    assert len(decision["excluded_candidates"]) == 10
    assert decision["excluded_summary"] == {"executor_unavailable": 12, "executor_fitness": 1}
    json.dumps(decision, allow_nan=False)


def test_pin_absent_from_candidates_is_reported():
    from reverse_agent.platform_v1.model_router import ModelSelectionError
    with pytest.raises(ModelSelectionError, match="pinned_model_unavailable") as caught:
        choose([candidate("a", "opus")], pin="missing")
    assert caught.value.decision["pin_filter"] == "pin_not_candidate"


@pytest.mark.parametrize("decision", ["warn", "switch"])
def test_quota_ok_candidate_preferred_over_cheaper_shortfall(decision):
    result = choose([candidate("cheap", "flash-lite", quota={"decision": decision}),
                     candidate("ok", "opus", "paid_api", quota={"decision": "ok"})])
    assert result["binding_ref"] == "ok"
    assert [item["quota_penalty"] for item in result["candidates"]] == [0, 1]



def test_fitness_review_model_identity_and_pin_precedence():
    pool = [candidate("a", "opus"), candidate("sibling", "opus", executor="codex"),
            candidate("b", "sonnet", "paid_api", "claude_code")]
    assert choose(pool, kind="review", author_model="opus")["binding_ref"] == "b"
    assert choose(pool, role="planner")["binding_ref"] == "a"
    assert any(row["binding_id"] == "bad" and row["filter"] == "executor_fitness"
               for row in choose([*pool, candidate("bad", "opus", executor="custom")], role="planner")["excluded_candidates"])
    assert choose(pool, pin="b")["reason"] == "pin"
    assert choose(pool, pin="b")["binding_ref"] == "b"
    pool[0]["runnable"] = False
    pool[1]["enabled"] = False
    assert choose(pool)["binding_ref"] == "b"


@pytest.mark.parametrize("installed", [(), ("codex",), ("opencode", "codex", "claude_code")])
def test_routing_refuses_missing_executors_even_for_pins_and_exploration(installed):
    from reverse_agent.platform_v1.model_router import ModelSelectionError
    pool = [candidate(executor, "flash-lite", executor=executor,
                      executor_available=executor in installed)
            for executor in ("opencode", "codex", "claude_code")]
    if not installed:
        with pytest.raises(ModelSelectionError) as error:
            choose(pool, exploration_draw=0)
        assert error.value.decision["reason"] == "no_runnable_model"
        assert {row["filter"] for row in error.value.decision["excluded_candidates"]} == {"executor_unavailable"}
        # The refusal names each missing executor, not only the filter.
        assert {row["executor_id"] for row in error.value.decision["excluded_candidates"]} == {
            "opencode", "codex", "claude_code"}
    else:
        result = choose(pool, exploration_draw=0)
        assert result["executor_kind"] in installed
        assert {row["binding_id"] for row in result["excluded_candidates"]} == set(("opencode", "codex", "claude_code")) - set(installed)
        if "opencode" not in installed:
            with pytest.raises(ModelSelectionError, match="pinned_model_unavailable") as error:
                choose(pool, pin="opencode")
            assert error.value.decision["excluded_candidates"][0]["filter"] == "executor_unavailable"


@pytest.mark.parametrize("installed", [(), ("codex",), ("opencode", "codex", "claude_code")])
def test_host_startup_injects_discovery_before_readiness(tmp_path, installed):
    from reverse_agent.platform_v1.run_store import TaskStore
    calls = []
    def detector():
        calls.append(True)
        return {executor: f"fixture/{executor}.cmd" for executor in installed}
    task_store = TaskStore(str(tmp_path / "tasks.sqlite3"))
    host = CombinedTrustedHost(task_store=task_store, vault=None, executor_detector=detector,
                               codex_readiness_probe=lambda: "managed_login_ready",
                               claude_code_readiness_probe=lambda: "managed_login_ready")
    assert calls == [True]
    for executor in host._store.list_executors_public():
        assert executor["cli_available"] is (executor["executor_id"] in installed)
        assert executor["operational"] is (executor["executor_id"] in installed)


def test_escalation_prefers_higher_then_distinct_same_tier_model():
    pool = [candidate("a", "flash-lite"), candidate("sibling", "flash-lite"),
            candidate("b", "glm-5.3"), candidate("c", "opus", "paid_api")]
    result = choose(pool, failed_model="flash-lite", failed_tier=2)
    assert result["binding_ref"] == "b"
    # Only weaker distinct models: retry the top-tier model rather than downgrade (#1280).
    assert choose(pool, failed_model="opus", failed_tier=5)["binding_ref"] == "c"
    same = [candidate("a", "opus"), candidate("b", "sonnet")]
    assert choose(same, failed_model="opus", failed_tier=5)["binding_ref"] == "b"
    assert choose(same[:1], failed_model="opus", failed_tier=5)["binding_ref"] == "a"


@pytest.mark.parametrize("field,value", [("difficulty", True), ("difficulty", 0), ("difficulty", 6),
                                        ("difficulty", "2"), ("difficulty", 2.5),
                                        ("kind", "coding"), ("kind", None)])
def test_planner_and_saved_plans_strictly_validate(field, value):
    task = {"id": "T001", "title": "t", "instruction": "i", field: value}
    with pytest.raises(TaskStoreError, match="invalid_task_"):
        extract_plan(json.dumps({"tasks": [task]}))
    with pytest.raises(TaskStoreError, match="invalid_task_"):
        GoalService._normalize_task(task, seq=0)


@pytest.mark.parametrize("role,difficulty", [("simple", 2), ("coder", 3), ("complex", 4)])
def test_legacy_roles_map_to_difficulty(role, difficulty):
    task = {"id": "T001", "title": "t", "instruction": "i", "agent_role": role}
    assert extract_plan(json.dumps({"tasks": [task]}))["tasks"][0]["difficulty"] == difficulty
    assert GoalService._normalize_task(task, seq=0).difficulty == difficulty


def fixture_host(monkeypatch, tmp_path):
    from tests.platform_v1.test_agent_team import _models
    import random
    monkeypatch.setattr(random, "random", lambda: 1.)
    host = object.__new__(CombinedTrustedHost)
    host._store = _models(tmp_path)
    monkeypatch.setattr(host, "_lease_provider_factory", lambda: lambda r: None)
    (tmp_path / "model_capabilities.json").write_text(json.dumps({"version": 1, "models": FIXTURE_TABLE}))
    monkeypatch.setattr(host, "_routing_availability", lambda *args, **kwargs: {"state": "AVAILABLE", "reason": "fixture"})
    monkeypatch.setattr(host, "_runnable_bindings", lambda: {"cheap", "mid", "strong"})
    monkeypatch.setattr(host, "_quota_check", lambda binding, **kwargs: None)
    monkeypatch.setattr(host, "_subscription_quotas", lambda: {})
    def measured_profiles():
        return {row["binding_id"]: {"task_buckets": {
            f"{kind}:{FIXTURE_TIERS[row['model_id']]}": {"attempts": 3, "success_rate": 1., "timeouts": 0}
            for kind in ("code", "analysis", "writing", "review", "research_design")}}
            for row in host._store.list_bindings_public() if row["model_id"] in FIXTURE_TIERS}
    monkeypatch.setattr(host, "_usage_profiles", measured_profiles)
    return host


@pytest.mark.parametrize("installed", [(), ("codex",), ("opencode", "codex", "claude_code")])
def test_host_routes_using_detected_executor_state_and_real_resource_view(monkeypatch, tmp_path, installed):
    host = fixture_host(monkeypatch, tmp_path)
    # Restore the real resource-view admission used by production routing.
    monkeypatch.delattr(host, "_runnable_bindings")
    host._store.refresh_executor_availability(lambda: {executor: f"fixture/{executor}.cmd" for executor in installed})
    host._store.set_codex_readiness("managed_login_ready")
    host._store.set_native_readiness("claude_code", "managed_login_ready")
    host._store.upsert_connection({"connection_id": "codex-account", "name": "Codex", "provider": "codex",
                                   "base_url": "https://api.openai.com/v1", "auth_method": "external_cli_session"})
    host._store.upsert_binding({"binding_id": "codex-model", "name": "Codex", "executor_id": "codex",
                                "connection_id": "codex-account", "model_id": "gpt-6.1-sol"})
    task = PlannedTask("T001", "t", "i", difficulty=2)
    if not installed:
        with pytest.raises(TaskStoreError, match="no_runnable_model") as error:
            host._resolve_task_model(task)
        assert {row["filter"] for row in error.value.decision["excluded_candidates"]} == {"executor_unavailable"}
    else:
        result = host._resolve_task_model(task)
        assert result["executor_kind"] in installed
        if installed == ("codex",):
            assert result["binding_ref"] == "codex-model"
            assert {row["filter"] for row in result["excluded_candidates"]} == {"executor_unavailable"}


def test_legacy_role_routing_refuses_missing_executor(monkeypatch, tmp_path):
    host = fixture_host(monkeypatch, tmp_path)
    host._store.put_agent_roster({"roles": {"simple": "cheap"}})
    host._store.refresh_executor_availability(lambda: {})
    with pytest.raises(TaskStoreError, match="executor_unavailable:opencode"):
        host._resolve_agent_role("simple")


def test_host_routes_goal_tasks_records_events_and_learns_outcomes(monkeypatch, tmp_path):
    from tests.platform_v1.test_agent_team import _team, _window_payload
    host = fixture_host(monkeypatch, tmp_path)
    store, control, autonomy, goals = _team(monkeypatch, {})
    goals.task_resolver = host._resolve_task_model
    goal = goals.create({"objective": "Route by task difficulty", "repository": "dddd2024/Nerelan",
                         "idempotency_key": "router", "executor_kind": "opencode",
                         "orchestration_mode": "agent_team"})
    goals.plan(goal.id, expected_revision=1, tasks=[
        {"id": "T001", "title": "Small", "instruction": "Edit", "difficulty": 2, "kind": "code"},
        {"id": "T002", "title": "Hard", "instruction": "Design", "difficulty": 4, "kind": "analysis"}])
    goals.approve(goal.id, expected_revision=1)
    window = autonomy.activate(_window_payload(goal.repository))
    goals.launch(goal.id, expected_revision=1, window_id=window.id)
    tasks = [store.get_task(link["task_id"]) for link in control.list_goal_tasks(goal.id)]
    assert [task.binding_ref for task in tasks] == ["cheap", "strong"]
    for task, difficulty in zip(tasks, (2, 4)):
        [event] = [e for e in store.get_events(task.id) if e.type == "MODEL_SELECTED"]
        assert event.metadata["difficulty"] == difficulty
        assert event.metadata["binding_ref"] == task.binding_ref
        assert event.metadata["candidates"]
    from reverse_agent.platform_v1.run_read_model import RunReadModel
    detail = RunReadModel(store=store, control_store=control).run_detail(tasks[0].id)
    [selected] = [event for event in detail["events"] if event["type"] == "MODEL_SELECTED"]
    assert selected["title"] == "Model selected" and "difficulty 2" in selected["description"]
    assert "cheap" in selected["description"] and "cost 0" in selected["description"]
    # Retry takes a higher tier from the full catalog, without a role roster.
    store._conn.execute("UPDATE tasks SET status='FAILED', failure_classification='timeout' WHERE id=?", (tasks[0].id,))
    store._conn.commit()
    [retry] = goals.escalate_failed_tasks(goal.id)
    retried = store.get_task(retry["to_task_id"])
    assert retried.binding_ref == "strong"
    assert any(e.type == "MODEL_SELECTED" for e in store.get_events(retried.id))
    profile = compute_agent_profiles(store)["cheap"]["task_buckets"]["code:2"]
    assert profile["attempts"] == 1 and profile["timeouts"] == 1 and profile["success_rate"] == 0
    goals.launch(goal.id, expected_revision=1, window_id=window.id)
    assert len([e for e in store.get_events(tasks[1].id) if e.type == "MODEL_SELECTED"]) == 1


def test_host_goal_pin_and_roster_pin_and_optional_planner(monkeypatch, tmp_path):
    host = fixture_host(monkeypatch, tmp_path)
    task = PlannedTask("T001", "t", "i", difficulty=2)
    assert host._resolve_task_model(task, goal=SimpleNamespace(binding_ref="strong"))["binding_ref"] == "strong"
    host._store.put_agent_roster({"roles": {"coder": {"binding_id": "strong", "pin": True}}})
    task = PlannedTask("T001", "t", "i", agent_role="coder", difficulty=2)
    assert host._resolve_task_model(task)["reason"] == "pin"
    assert host._resolve_agent_role("planner") == ("claude_code", "strong")
    from reverse_agent.model_access.store import ModelProfileStore
    reloaded = ModelProfileStore(state_path=tmp_path / "model_setup_state.json")
    assert reloaded.get_agent_roster_public()["roles"]["coder"]["pin"] is True


@pytest.mark.parametrize("native_executor", ["claude_code", "codex"])
def test_host_skips_gateway_native_planner_without_probing_or_holding_it(
        monkeypatch, tmp_path, native_executor):
    host = fixture_host(monkeypatch, tmp_path)
    host._store.upsert_connection({
        "connection_id": "local-gateway", "name": "Local gateway", "provider": "openai-compatible",
        "base_url": "http://127.0.0.1:3425/v1", "auth_method": "none",
    })
    host._store.upsert_binding({
        "binding_id": "gateway-planner", "name": "Gateway planner", "executor_id": native_executor,
        "connection_id": "local-gateway", "model_id": "group/kimi-k3",
    })
    (tmp_path / "model_routing_overrides.json").write_text(json.dumps({
        "groups": {"group/kimi-k3": {"identity": "kimi-k3", "members": ["fixture/kimi-k3"]}},
    }))
    host._store.refresh_executor_availability(
        lambda: {executor: f"fixture/{executor}.cmd" for executor in ("opencode", "claude_code", "codex")})
    monkeypatch.setattr(host, "_runnable_bindings", lambda: {"gateway-planner", "strong"})
    monkeypatch.setattr(host, "_routing_paid_allowed", lambda *args: True)
    monkeypatch.setattr(host, "_routing_probe_window_allowed", lambda goal: True)
    probe_flags = {}

    def observe_availability(binding, connection, *, probe_allowed, **kwargs):
        probe_flags[binding["binding_id"]] = probe_allowed
        return {"state": "AVAILABLE", "reason": "fixture"}

    monkeypatch.setattr(host, "_routing_availability", observe_availability)
    planner = PlannedTask("planner", "Plan", "Plan", agent_role="planner",
                          difficulty=4, kind="research_design")
    decision = host._resolve_task_model(planner)
    assert decision["binding_ref"] == "strong"
    assert {row["binding_id"]: row["filter"] for row in decision["excluded_candidates"]}[
        "gateway-planner"] == "planner_transport_unsupported"
    assert probe_flags["gateway-planner"] is False
    assert host._resolve_agent_role("planner") == ("claude_code", "strong")

    execution = PlannedTask("T001", "Edit", "Edit", agent_role="coder", difficulty=2)
    assert host._resolve_task_model(
        execution, goal=SimpleNamespace(binding_ref="gateway-planner"))["binding_ref"] == "gateway-planner"


def test_review_resolves_author_before_selection_even_in_reordered_plan(monkeypatch, tmp_path):
    from tests.platform_v1.test_agent_team import _team, _window_payload
    host = fixture_host(monkeypatch, tmp_path)
    store, control, autonomy, goals = _team(monkeypatch, {})
    goals.task_resolver = host._resolve_task_model
    original_connections = host._store.list_connections_public
    monkeypatch.setattr(host._store, "list_connections_public", lambda: [
        {**c, "auth_method": "api_key"} for c in original_connections()])
    monkeypatch.setattr(host, "_routing_paid_allowed", lambda *a: True)
    goal = goals.create({"objective": "Review an artifact", "repository": "dddd2024/Nerelan",
                         "idempotency_key": "review-router", "executor_kind": "opencode",
                         "orchestration_mode": "agent_team"})
    checks = [{"profile_id": "python_pytest", "working_directory": "."}]
    goals.plan(goal.id, expected_revision=1, tasks=[
        {"id": "T002", "title": "Review", "instruction": "Review", "difficulty": 2, "kind": "review",
         "dependencies": ["T001"], "artifact_input": {"plan_task_id": "T001"}, "validation_checks": checks},
        {"id": "T001", "title": "Edit", "instruction": "Edit", "difficulty": 2, "kind": "code",
         "validation_checks": checks}])
    goals.approve(goal.id, expected_revision=1)
    goals.launch(goal.id, expected_revision=1, window_id=autonomy.activate(_window_payload(goal.repository)).id)
    tasks = {link["plan_task_id"]: store.get_task(link["task_id"]) for link in control.list_goal_tasks(goal.id)}
    assert tasks["T001"].binding_ref == "cheap"
    selected = next(event.metadata for event in store.get_events(tasks["T001"].id)
                    if event.type == "MODEL_SELECTED")
    assert selected["review_outlook"]["state"] in {"ready", "held", "none"}
    response, _ = goals._locked_snapshot(goal.id)
    assert response["review_outlook"]["T001"] == selected["review_outlook"]
    author_model = host._store.get_binding_public(tasks["T001"].binding_ref)["model_id"]
    reviewer_model = host._store.get_binding_public(tasks["T002"].binding_ref)["model_id"]
    assert reviewer_model != author_model
    assert control.get_goal(goal.id).tasks[0]["capability"] == "validate_task"
    with pytest.raises(TaskStoreError, match="review_not_independent"):
        host._resolve_task_model(PlannedTask("review", "review", "review", kind="review",
                                               artifact_input={"plan_task_id": "T001"}))


def test_host_quota_skip_uses_other_qualifying_catalog_binding(monkeypatch, tmp_path):
    host = fixture_host(monkeypatch, tmp_path)
    host._store.upsert_binding({"binding_id": "magpie-new", "name": "New discovered model", "executor_id": "opencode",
                                "connection_id": "free-api", "model_id": "deepseek-v4-pro", "enabled": True})
    monkeypatch.setattr(host, "_runnable_bindings", lambda: {"cheap", "strong", "magpie-new"})
    monkeypatch.setattr(host, "_quota_check", lambda b: {"decision": "switch", "reason": "observed_exhausted"}
                        if b["binding_id"] == "strong" else None)
    result = host._resolve_task_model(PlannedTask("T001", "t", "i", difficulty=4))
    assert result["binding_ref"] == "magpie-new" and not result["underpowered"]
    host._store.put_agent_roster({"roles": {"complex": {"binding_id": "cheap", "pin": True}}})
    result = host._resolve_task_model(PlannedTask("T001", "t", "i", difficulty=4))
    assert result["binding_ref"] == "cheap" and result["underpowered"] and result["reason"] == "pin"
    host._store.put_agent_roster({"roles": {"complex": {"binding_id": "cheap", "pin": False}}})
    assert host._resolve_task_model(PlannedTask("T001", "t", "i", difficulty=4))["binding_ref"] == "magpie-new"


def test_provider_aliases_cannot_evade_review_or_retry_model_identity():
    pool = [candidate("a", "opus"), candidate("same", "anthropic/opus:free"),
            candidate("other", "sonnet", "paid_api")]
    assert choose(pool, kind="review", author_model="opus")["binding_ref"] == "other"
    assert choose(pool, failed_model="opus", failed_tier=5)["binding_ref"] == "other"


def test_unknown_quota_observations_do_not_block_routing(monkeypatch, tmp_path):
    host = fixture_host(monkeypatch, tmp_path)
    def unavailable():
        raise OSError("fixture observation unavailable")
    monkeypatch.setattr(host, "_subscription_quotas", unavailable)
    result = host._resolve_task_model(PlannedTask("T001", "t", "i", difficulty=4))
    assert result["binding_ref"] == "strong"


def test_retry_compares_against_recorded_tier_before_new_failure_evidence(monkeypatch, tmp_path):
    host = fixture_host(monkeypatch, tmp_path)
    profiles = host._usage_profiles()
    profiles["cheap"] = {"task_buckets": {"code:2": {"attempts": 3, "success_rate": 0, "timeouts": 3}}}
    monkeypatch.setattr(host, "_usage_profiles", lambda: profiles)
    result = host._resolve_task_model(PlannedTask("T001", "t", "i", difficulty=2),
                                      failed_binding="cheap", failed_tier=2)
    assert result["binding_ref"] == "strong" and result["tier"] > 2


@pytest.mark.parametrize("difficulty,role,binding", [(2, "simple", "strong"), (4, "complex", "cheap")])
def test_difficulty_only_plans_honor_corresponding_legacy_role_pins(monkeypatch, tmp_path, difficulty, role, binding):
    host = fixture_host(monkeypatch, tmp_path)
    host._store.put_agent_roster({"roles": {role: {"binding_id": binding, "pin": True}}})
    result = host._resolve_task_model(PlannedTask("T001", "t", "i", difficulty=difficulty))
    assert result["binding_ref"] == binding and result["reason"] == "pin"


@pytest.mark.parametrize("traits", [{"agent_role": "reviewer"}, {"kind": "review"}])
def test_reviewer_without_artifact_input_fails_closed(monkeypatch, tmp_path, traits):
    host = fixture_host(monkeypatch, tmp_path)
    with pytest.raises(TaskStoreError, match="model_review_artifact_input_required"):
        host._resolve_task_model(PlannedTask("review", "Review", "Review", **traits))


@pytest.mark.parametrize("role", ["coder", "complex", "planner", "reviewer"])
def test_legacy_roles_can_route_with_only_prior(role):
    from reverse_agent.platform_v1 import model_router
    difficulty, kind = model_router.task_traits({"agent_role": role})
    result = model_router.select_model([candidate("a", "unknown", executor="codex")],
                                      difficulty=difficulty, kind=kind, role=role)
    assert result["reason"] == "prior_only_unproven"
    assert result["underpowered"] and result["tier_source"] == "prior"


@pytest.mark.parametrize("source", ["measured", "owner_table", "owner_override"])
def test_proven_candidate_preferred_to_cheap_prior(source):
    from reverse_agent.platform_v1 import model_router
    kwargs = {}
    if source == "measured":
        kwargs["profiles"] = {"proven": {"task_buckets": {
            "code:4": {"attempts": 3, "success_rate": 1., "timeouts": 0}}}}
    elif source == "owner_table":
        kwargs["capability_table"] = {"known": {"tiers": {"code": 4}}}
    else:
        kwargs["overrides"] = {"proven": {"tiers": {"code": 4}}}
    result = model_router.select_model([candidate("prior", "unknown"),
        candidate("proven", "known", "subscription")], difficulty=4, kind="code", **kwargs)
    assert result["binding_ref"] == "proven" and not result["underpowered"]
    assert result["tier_source"] == source
    assert not next(c for c in result["candidates"] if c["binding_id"] == "proven")["unproven"]


def test_binding_tier_precedence_and_pinned_hard_limit():
    from reverse_agent.platform_v1 import model_router
    pool = [candidate("a", "known"), candidate("b", "unknown")]
    kwargs = dict(difficulty=4, kind="code",
        profiles={"a": {"task_buckets": {"code:4": {
            "attempts": 3, "success_rate": 0., "timeouts": 0}}}},
        capability_table={"known": {"tiers": {"code": 1}}},
        overrides={"a": {"tiers": {"code": 5}}})
    result = model_router.select_model(pool, **kwargs)
    assert result["tier"] == 5 and result["tier_source"] == "owner_override"
    kwargs["overrides"]["a"]["max_difficulty"] = 3
    with pytest.raises(model_router.ModelSelectionError, match="pinned_model_unavailable") as caught:
        model_router.select_model(pool, pin="a", **kwargs)
    assert caught.value.decision["excluded_candidates"][0]["filter"] == "owner_override"


@pytest.mark.parametrize("tiers", [None, [], {"code": True}, {"code": 0},
                                    {"code": 6}, {"unknown": 4}])
def test_binding_tier_override_validation(tmp_path, tiers):
    from reverse_agent.platform_v1 import routing_inputs
    (tmp_path / "model_routing_overrides.json").write_text(
        json.dumps({"bindings": {"a": {"tiers": tiers}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid_model_routing_overrides"):
        routing_inputs.read_overrides(tmp_path / "model_setup_state.json")


def test_insufficient_measurements_fall_through_to_owner_then_prior():
    from reverse_agent.platform_v1 import routing_capabilities
    profile = {"task_buckets": {"code:4": {
        "attempts": 2, "success_rate": 0., "timeouts": 0}}}
    table = {"known": {"tiers": {"code": 4}}}
    assert routing_capabilities.tier_evidence("known", profile, "code", 4, table) == (4, False, "owner_table")
    assert routing_capabilities.tier_evidence("known", profile, "code", 4) == (2, True, "prior")
    profile["task_buckets"]["code:4"]["attempts"] = 3
    assert routing_capabilities.tier_evidence("known", profile, "code", 4, table) == (3, False, "measured")


def test_valid_binding_tiers_round_trip_and_lower_measured_tier(tmp_path):
    from reverse_agent.platform_v1 import routing_inputs, model_router
    config = {"bindings": {"a": {"tiers": {"code": 1, "review": 5}}}}
    (tmp_path / "model_routing_overrides.json").write_text(json.dumps(config), encoding="utf-8")
    overrides = routing_inputs.read_overrides(tmp_path / "model_setup_state.json")["bindings"]
    result = model_router.select_model([candidate("a", "known")], difficulty=4, kind="code",
        overrides=overrides, profiles={"a": {"task_buckets": {
            "code:5": {"attempts": 3, "success_rate": 1., "timeouts": 0}}}})
    assert result["tier"] == 1 and result["underpowered"]
    assert result["tier_source"] == "owner_override"


@pytest.mark.parametrize("extra,expected", [
    ({"availability": {"state": "UNAVAILABLE", "reason": "model_not_supported"}}, "availability:model_not_supported"),
    ({"quota": {"reason": "observed_exhausted"}}, "quota_exhausted"),
    ({"runnable": False}, "executor_fitness"),
])
def test_prior_fallback_pin_does_not_bypass_hard_gates(extra, expected):
    from reverse_agent.platform_v1 import model_router
    blocked = candidate("blocked", "unknown")
    blocked.update(extra)
    with pytest.raises(model_router.ModelSelectionError, match="pinned_model_unavailable") as caught:
        model_router.select_model([blocked, candidate("other", "another")],
                                  difficulty=4, kind="code", pin="blocked")
    assert caught.value.decision["excluded_candidates"][0]["filter"] == expected


@pytest.mark.parametrize("pin", ["", "alias"])
def test_chain_authors_excluded_for_pins_and_underpowered_fallback(pin):
    from reverse_agent.platform_v1.model_router import ModelSelectionError
    pool = [candidate("alias", "gateway/vendor/Opus-free:free"), candidate("other", "flash-lite")]
    with pytest.raises(ModelSelectionError, match="review_not_independent"):
        choose(pool, kind="review", difficulty=4, author_models=["opus", "glm-5.3"], pin=pin)
    result = choose(pool, kind="review", author_models=["vendor/opus:free", "glm-5.3"])
    assert result["binding_ref"] == "other"
    assert result["excluded_candidates"][0]["filter"] == "reviewer_is_author"


def test_review_ancestry_shared_ancestors_and_missing_required_source():
    planned = {name: PlannedTask(name, name, name, dependencies=deps) for name, deps in
               [("A", ()), ("B", ("A",)), ("C", ("A",)), ("D", ("B", "C"))]}
    review = PlannedTask("R", "R", "R", kind="review", artifact_input={"plan_task_id": "D"})
    assert GoalService._review_ancestry(review, planned) == ("A", "B", "C", "D")
    del planned["A"]
    with pytest.raises(TaskStoreError, match="review_not_independent"):
        GoalService._review_ancestry(review, planned)


def test_review_retry_retains_only_qualifying_independent_model():
    result = choose([candidate("author", "opus"), candidate("reviewer", "gpt-6-sol"),
                     candidate("weak", "flash-lite")], kind="review", difficulty=4,
                    author_models=["opus"], failed_model="gpt-6-sol", failed_tier=5)
    assert result["binding_ref"] == "reviewer" and not result["underpowered"]


def test_review_missing_chain_binding_cannot_grant_independence(monkeypatch, tmp_path):
    host = fixture_host(monkeypatch, tmp_path)
    task = PlannedTask("R", "Review", "Review", kind="review", difficulty=2,
                       artifact_input={"plan_task_id": "P"})
    with pytest.raises(TaskStoreError, match="review_not_independent"):
        host._resolve_task_model(task, author_models=["opus"], author_bindings=["deleted-author"])


def test_prior_higher_tier_not_capped_by_low_difficulty_measured():
    from reverse_agent.platform_v1 import capability_benchmarks as cb, routing_capabilities
    bench = cb.BenchmarkPriors({'version': 1, 'snapshot_id': 'fixture',
        'families': {'m4': {'aliases': ['m4'], 'scores': []}, 'm3': {'aliases': ['m3'], 'scores': []}}})
    from tests.platform_v1.test_capability_benchmarks import priors_for
    bench = priors_for(model='m4')
    table = routing_capabilities.CapabilityTable()
    table.benchmarks = bench
    m4_low = {'task_buckets': {'code:3': {'attempts': 7, 'ok': 5, 'timeouts': 0, 'success_rate': 5 / 7}}}
    m3_low = {'task_buckets': {'code:3': {'attempts': 7, 'ok': 7, 'timeouts': 0, 'success_rate': 1.}}}
    decision = select_model([candidate('m4-free', 'm4', cost='free'),
                              candidate('m3-sub', 'm3', cost='subscription')],
                            difficulty=4, kind='code', capability_table=table,
                            profiles={'m4-free': m4_low, 'm3-sub': m3_low})
    assert decision['binding_ref'] == 'm4-free'
    assert decision['tier'] == 4
    assert not decision['underpowered']


# --- #1596: a stalled binding is avoided for its step and cooled down pool-wide ---------

COOLING = {"decision": "switch", "reason": "liveness_cooldown", "until": "2026-11-16T10:15:00Z", "stalls": 1}


def test_stalled_step_prefers_another_upstream_then_the_same_upstream():
    pool = [candidate("m3", "minimax/m3", account_ref="magpie"),
            candidate("m3-fast", "minimax/m3-fast", account_ref="magpie"),
            candidate("glm", "zai/glm-5.3", account_ref="magpie", cost="subscription")]
    result = choose(pool, avoid_bindings=("m3",))
    # Same tier, pricier, but a different upstream account than the one that stalled.
    assert result["binding_ref"] == "glm"
    assert result["liveness"]["avoided_bindings"] == ["m3"]
    assert result["liveness"]["avoided_upstreams"] == ["magpie|minimax"]
    assert result["liveness"]["fallback"] is False
    filters = {row["binding_id"]: row["filter"] for row in result["excluded_candidates"]}
    assert filters == {"m3": "liveness_step_avoided", "m3-fast": "liveness_same_upstream"}
    # Without another upstream, a sibling on the same upstream still beats the stalled binding.
    result = choose(pool[:2], avoid_bindings=("m3",))
    assert result["binding_ref"] == "m3-fast" and result["liveness"]["fallback"] is False


def test_another_goal_skips_a_cooling_binding_while_it_lasts():
    pool = [candidate("m3", "glm-5.3", quota=COOLING), candidate("other", "glm-5.3", cost="subscription")]
    result = choose(pool)
    assert result["binding_ref"] == "other" and result["reason"] == "cheapest_qualifying"
    [row] = [row for row in result["excluded_candidates"] if row["binding_id"] == "m3"]
    assert row["filter"] == "liveness_cooldown" and row["retry_at"] is not None
    # Expired (no cooling verdict): the cheaper binding is chosen again.
    pool[0]["quota"] = None
    assert choose(pool)["binding_ref"] == "m3"


def test_only_stalled_or_cooling_bindings_fall_back_with_an_explicit_reason():
    stalled = [candidate("m3", "glm-5.3", quota=COOLING)]
    result = choose(stalled, avoid_bindings=("m3",))
    assert result["binding_ref"] == "m3" and result["reason"] == "liveness_same_binding_fallback"
    assert result["liveness"]["fallback"] is True
    result = choose(stalled + [candidate("cool", "glm-5.3", quota=COOLING)], avoid_bindings=("m3",))
    assert result["binding_ref"] == "cool" and result["reason"] == "liveness_cooling_fallback"
    assert choose(stalled)["reason"] == "liveness_cooling_fallback"


def test_liveness_never_trades_away_capability_or_a_pin():
    pool = [candidate("strong", "opus"), candidate("weak", "flash-lite")]
    result = choose(pool, difficulty=5, avoid_bindings=("strong",))
    # The only qualifying binding is the stalled one: it is retried rather than an underpowered model.
    assert result["binding_ref"] == "strong" and result["liveness"]["fallback"] is True
    assert not result["underpowered"]
    pinned = [candidate("m3", "glm-5.3", quota=COOLING), candidate("other", "glm-5.3")]
    assert choose(pinned, pin="m3")["binding_ref"] == "m3"


def test_host_router_skips_a_binding_cooling_after_a_stall(monkeypatch, tmp_path):
    host = fixture_host(monkeypatch, tmp_path)
    monkeypatch.setattr(host, "_quota_check", lambda b: COOLING if b["binding_id"] == "cheap" else None)
    task = PlannedTask("T001", "t", "i", difficulty=2)
    result = host._resolve_task_model(task)
    assert result["binding_ref"] != "cheap"
    assert {"binding_id": "cheap", "model_id": "flash-lite", "filter": "liveness_cooldown"}.items() <= next(
        row for row in result["excluded_candidates"] if row["binding_id"] == "cheap").items()
    # A stalled step avoids its own binding even when no cool-down is recorded yet.
    monkeypatch.setattr(host, "_quota_check", lambda b: None)
    assert host._resolve_task_model(task)["binding_ref"] == "cheap"
    result = host._resolve_task_model(task, avoid_bindings=("cheap",))
    assert result["binding_ref"] != "cheap" and result["liveness"]["avoided_bindings"] == ["cheap"]


def test_stall_retry_never_moves_below_the_stalled_tier_when_nothing_qualifies():
    # Difficulty 5: nothing qualifies. The stalled tier-3 binding is the strongest present.
    pool = [candidate("mid", "glm-5.3"), candidate("weak", "flash-lite")]
    for stall_tier in (3, 0):
        result = choose(pool, difficulty=5, avoid_bindings=("mid",), stall_tier=stall_tier)
        assert result["binding_ref"] == "mid" and result["liveness"]["fallback"] is True
    result = choose(pool, difficulty=5, avoid_bindings=("mid",), stall_tier=3)
    assert {"binding_id": "weak", "model_id": "flash-lite", "filter": "stall_tier_floor"} in result["excluded_candidates"]


def test_an_escalated_stall_keeps_its_tier():
    # Plan difficulty 1, but the step was escalated to a tier-5 model that then stalled.
    pool = [candidate("opus", "opus"), candidate("weak", "flash-lite")]
    result = choose(pool, difficulty=1, avoid_bindings=("opus",), stall_tier=5)
    assert result["binding_ref"] == "opus" and result["reason"] == "liveness_same_binding_fallback"
    # Another tier-5 binding is a real alternative; a tier-2 one never is.
    result = choose(pool + [candidate("sonnet", "sonnet", "subscription")], difficulty=1,
                    avoid_bindings=("opus",), stall_tier=5)
    assert result["binding_ref"] == "sonnet" and result["liveness"]["fallback"] is False


def test_host_router_uses_the_stalled_bindings_tier_when_none_is_recorded(monkeypatch, tmp_path):
    host = fixture_host(monkeypatch, tmp_path)
    task = PlannedTask("T001", "t", "i", difficulty=1)
    assert host._resolve_task_model(task)["binding_ref"] == "cheap"
    # "strong" (tier 5) stalled with no recorded tier: the floor is its own measured tier.
    result = host._resolve_task_model(task, avoid_bindings=("strong",))
    assert result["binding_ref"] == "strong" and result["liveness"]["stall_tier"] == 5
    assert host._resolve_task_model(task, avoid_bindings=("strong",), stall_tier=2)["binding_ref"] == "cheap"


def test_a_cooling_higher_tier_is_still_the_escalation_target():
    # Review probe (#1601): kimi-k3 (tier 4) failed for capability; opus (tier 5) is only cooling.
    pool = [candidate("failed", "kimi-k3"), candidate("big", "opus", quota=COOLING)]
    result = choose(pool, difficulty=3, failed_model="kimi-k3", failed_tier=4)
    assert result["binding_ref"] == "big" and result["reason"] == "escalation_higher_tier"
    assert result["liveness"]["fallback"] is True
    # Same tier: a cooling distinct model still beats repeating the model that failed.
    pool = [candidate("failed", "kimi-k3"), candidate("peer", "deepseek-v4-pro", quota=COOLING)]
    result = choose(pool, difficulty=3, failed_model="kimi-k3", failed_tier=4)
    assert result["binding_ref"] == "peer" and result["reason"] == "retry_different_model"


def test_escalation_prefers_a_clean_higher_tier_over_a_cooling_one():
    pool = [candidate("failed", "kimi-k3"), candidate("cool", "opus", quota=COOLING),
            candidate("clean", "sonnet", "paid_api")]
    result = choose(pool, difficulty=3, failed_model="kimi-k3", failed_tier=4)
    # Pricier, but not cooling: the cooling tier-5 binding is ranked after it.
    assert result["binding_ref"] == "clean" and result["reason"] == "escalation_higher_tier"
    assert any(row["binding_id"] == "cool" and row["filter"] == "liveness_cooldown"
               for row in result["excluded_candidates"])


# Magpie routing groups (Owner decision 2026-11-17, "route by Magpie group, not account").
GROUPS = {"group/nerelan-glm-5-3": {"identity": "glm-5.3"}}


def _filters(result):
    return {row["binding_id"]: row["filter"] for row in result["excluded_candidates"]}


def test_a_keyless_gateway_group_is_selectable_at_its_default_cost():
    from reverse_agent.platform_v1.routing_inputs import binding_cost_class
    keyless = {"auth_method": "none", "base_url": "http://127.0.0.1:3425/v1"}
    row = {"binding_id": "magpie-group-nerelan-glm-5-3", "model_id": "group/nerelan-glm-5-3"}
    declared = {"groups": {"group/nerelan-glm-5-3": {"identity": "glm-5.3"}}}
    assert binding_cost_class(row, keyless, declared) == "subscription"
    # #1661 review: an undeclared group and Magpie's own auto/<model> groups may hold
    # per-token members (OpenRouter), so they keep the paid default with paid spend off.
    assert binding_cost_class(row, keyless, {}) == "paid_api"
    assert binding_cost_class({**row, "model_id": "auto/glm-5.3"}, keyless, declared) == "paid_api"
    assert binding_cost_class({**row, "model_id": "group/other"}, keyless, declared) == "paid_api"
    # An explicit Owner override still wins; a keyed route is not the keyless gateway.
    assert binding_cost_class(row, keyless, {"models": {"group/nerelan-glm-5-3": "free"}}) == "free"
    assert binding_cost_class(row, keyless, {"bindings": {row["binding_id"]: {"cost_class": "paid_api"}}}) == "paid_api"
    assert binding_cost_class(row, {"auth_method": "api_key"}, {}) == "paid_api"
    pool = [candidate("magpie-group-nerelan-glm-5-3", "group/nerelan-glm-5-3", "subscription"),
            candidate("paid", "gpt-6", "paid_api")]
    result = choose(pool, allow_paid=False, groups=GROUPS)
    assert result["binding_ref"] == "magpie-group-nerelan-glm-5-3"
    assert _filters(result) == {"paid": "paid_spend_disabled"}


def test_a_declared_group_has_the_identity_of_the_model_it_serves():
    from reverse_agent.platform_v1.model_router import model_identity
    assert model_identity("group/nerelan-glm-5-3", GROUPS) == model_identity("trae-cn/glm-5.3") == "glm-5-3"
    assert model_identity("magpie/group/nerelan-glm-5-3", GROUPS) == "glm-5-3"
    assert model_identity("group/NERELAN-GLM-5-3", GROUPS) == "glm-5-3"
    # Undeclared: a group has no identity; an auto-router falls back to the model it names.
    assert model_identity("group/nerelan-glm-5-3") == ""
    assert model_identity("group/other", GROUPS) == ""
    assert model_identity("auto/glm-5.3") == "glm-5-3"
    assert model_identity("auto/group/x") == ""
    assert model_identity("openrouter/auto") == "auto"


def test_version_separators_compare_equal_without_merging_different_models():
    from reverse_agent.platform_v1.model_router import model_identity
    assert model_identity("glm-5.3") == model_identity("glm-5-3") == model_identity("zai/GLM-5.3:free")
    assert model_identity("claude-3.5-sonnet") == model_identity("claude-3-5-sonnet")
    for left, right in (("glm-5.3", "glm-5.2"), ("glm-5.3", "glm-5"), ("glm-5.3", "glm-53"),
                        ("gpt-4.1", "gpt-41"), ("gpt-4.1-mini", "gpt-4.1"), ("qwen2.5-72b", "qwen2.5-7b"),
                        ("v1.10", "v1.1"), ("model.v2", "model-v2")):
        assert model_identity(left) != model_identity(right), (left, right)


def test_a_declared_group_blocks_review_of_its_members_work_and_vice_versa():
    from reverse_agent.platform_v1.model_router import ModelSelectionError
    group = candidate("magpie-group-nerelan-glm-5-3", "group/nerelan-glm-5-3", "subscription")
    member = candidate("trae-glm", "trae-cn/glm-5.3", "subscription")
    other = candidate("other", "kimi-k3", "subscription")
    # The author ran on a member binding: the group serves the same model.
    result = choose([group, other], kind="review", author_models=["trae-cn/glm-5.3"], groups=GROUPS)
    assert result["binding_ref"] == "other"
    assert _filters(result)["magpie-group-nerelan-glm-5-3"] == "reviewer_is_author"
    with pytest.raises(ModelSelectionError, match="review_not_independent"):
        choose([group], kind="review", author_models=["trae-cn/glm-5.3"], groups=GROUPS)
    # The author ran on the group: a member binding is not independent either.
    result = choose([member, other], kind="review", author_models=["group/nerelan-glm-5-3"], groups=GROUPS)
    assert result["binding_ref"] == "other" and _filters(result)["trae-glm"] == "reviewer_is_author"
    with pytest.raises(ModelSelectionError, match="review_not_independent"):
        choose([member], kind="review", author_models=["group/nerelan-glm-5-3"], groups=GROUPS)
    # The single-author path compares identities the same way.
    result = choose([group, other], kind="review", author_model="glm-5-3", groups=GROUPS)
    assert _filters(result)["magpie-group-nerelan-glm-5-3"] == "reviewer_is_author"


def test_an_undeclared_group_is_never_independent():
    from reverse_agent.platform_v1.model_router import ModelSelectionError
    group = candidate("magpie-group-x", "group/x", "subscription")
    other = candidate("other", "kimi-k3", "subscription")
    result = choose([group, other], kind="review", author_models=["glm-5.3"])
    assert result["binding_ref"] == "other" and _filters(result)["magpie-group-x"] == "review_identity_unknown"
    result = choose([group, other], kind="review", author_model="glm-5.3")
    assert _filters(result)["magpie-group-x"] == "review_identity_unknown"
    for authors in ({"author_models": ["group/x"]}, {"author_model": "group/x"}):
        with pytest.raises(ModelSelectionError, match="review_not_independent"):
            choose([other], kind="review", **authors)
    # Declaring another group does not declare this one.
    with pytest.raises(ModelSelectionError, match="review_not_independent"):
        choose([other], kind="review", author_models=["group/x"], groups=GROUPS)


def test_escalation_and_refusal_treat_a_group_as_the_model_it_serves():
    group = candidate("magpie-group-nerelan-glm-5-3", "group/nerelan-glm-5-3", "subscription")
    member = candidate("trae-glm", "trae-cn/glm-5.3", "free")
    other = candidate("other", "gemini-flash", "subscription")
    tiers = {"magpie-group-nerelan-glm-5-3": {"tiers": {"code": 3}}}
    # Same tier everywhere: the distinct-model retry skips the group serving the failed model.
    result = choose([group, member, other], failed_model="trae-cn/glm-5.3", failed_tier=3, difficulty=3,
                    overrides=tiers, groups=GROUPS)
    assert result["binding_ref"] == "other" and result["reason"] == "retry_different_model"
    # With only the group and the member left, the retry knows it is the same model.
    result = choose([group, member], failed_model="trae-cn/glm-5.3", failed_tier=3, difficulty=3,
                    overrides=tiers, groups=GROUPS)
    assert result["reason"] == "retry_only_model"
    # Without the declaration the group is not known to be the failed model.
    result = choose([group, member], failed_model="trae-cn/glm-5.3", failed_tier=3, difficulty=3, overrides=tiers)
    assert result["binding_ref"] == "magpie-group-nerelan-glm-5-3" and result["reason"] == "retry_different_model"
    result = choose([group, other], refused_models=["trae-cn/glm-5.3"], groups=GROUPS)
    assert result["binding_ref"] == "other"
    assert _filters(result)["magpie-group-nerelan-glm-5-3"] == "model_refused"


def test_each_group_is_its_own_upstream():
    from reverse_agent.platform_v1.model_router import upstream_key
    from reverse_agent.platform_v1.routing_inputs import upstream_namespace
    assert upstream_namespace("group/nerelan-glm-5-3") == "group:nerelan-glm-5-3"
    assert upstream_namespace("magpie/group/nerelan-glm-5-3") == "group:nerelan-glm-5-3"
    assert upstream_namespace("auto/glm-5.3") == "auto:glm-5.3"
    assert upstream_namespace("trae-cn/glm-5.3") == "trae-cn"
    assert upstream_namespace("openrouter/auto") == "openrouter"
    assert upstream_key({"connection_id": "magpie", "model_id": "group/nerelan-glm-5-3"}) == "magpie|group:nerelan-glm-5-3"
    pool = [candidate("g1", "group/nerelan-glm-5-3", account_ref="magpie"),
            candidate("g2", "group/nerelan-kimi", "subscription", account_ref="magpie"),
            candidate("m", "trae-cn/glm-5.3", "subscription", account_ref="magpie")]
    result = choose(pool, avoid_bindings=("g1",), groups=GROUPS)
    # A stall on one group marks neither another group nor a single binding as its upstream.
    assert result["liveness"]["avoided_upstreams"] == ["magpie|group:nerelan-glm-5-3"]
    assert _filters(result) == {"g1": "liveness_step_avoided"}


def test_a_declared_group_is_judged_at_its_served_models_tier():
    # glm-5.3 is tier 4 in this table; the group id itself has no entry.
    table = {"glm-5.3": {"tiers": {"code": 4}}}
    group = candidate("magpie-group-nerelan-glm-5-3", "group/nerelan-glm-5-3", "subscription")
    result = choose([group], difficulty=3, capability_table=table, profiles={}, groups=GROUPS)
    assert result["tier"] == 4 and result["tier_source"] == "owner_table" and not result["underpowered"]
    # Undeclared, the group keeps today's unproven prior.
    result = choose([group], difficulty=3, capability_table=table, profiles={})
    assert result["tier"] == 2 and result["tier_source"] == "prior"
    assert choose([candidate("x", "group/other", "subscription")], difficulty=3, capability_table=table,
                  profiles={}, groups=GROUPS)["tier"] == 2
    # The measured profile stays keyed by the binding.
    measured = {"magpie-group-nerelan-glm-5-3": {"task_buckets": {
        "code:3": {"attempts": 3, "success_rate": 1., "timeouts": 0}}}}
    result = choose([group], difficulty=3, capability_table=table, profiles=measured, groups=GROUPS)
    assert result["tier"] == 3 and result["tier_source"] == "measured"


def test_window_pool_excludes_bindings_outside_it():
    from reverse_agent.platform_v1.model_router import ModelSelectionError
    pool = [candidate("cheap", "flash-lite"), candidate("strong", "opus", "subscription")]
    result = choose(pool, difficulty=3, window_pool={"strong"})
    assert result["binding_ref"] == "strong"
    assert _filters(result) == {"cheap": "outside_window_pool"}
    assert result["excluded_summary"] == {"outside_window_pool": 1}
    with pytest.raises(ModelSelectionError) as caught:
        choose(pool, difficulty=3, window_pool={"strong"}, pin="cheap")
    assert caught.value.decision["pin_filter"] == "outside_window_pool"
    # No pool given (not an Owner window): nothing is filtered.
    assert "outside_window_pool" not in choose(pool, difficulty=1)["excluded_summary"]


def test_decision_summarizes_all_exclusions_and_hidden_ranked_candidates():
    weak = [{**candidate(f"off-{i:02}", "flash-lite"), "enabled": False} for i in range(12)]
    strong_off = {**candidate("zz-opus-off", "opus", "subscription"), "enabled": False}
    paid = candidate("paid-sonnet", "sonnet", "paid_api")
    ranked = [candidate(f"r{i}", model) for i, model in enumerate(
        ("flash-lite", "gemini-flash", "glm-5.3", "kimi-k3", "deepseek-v4-pro", "gpt-6", "flash-lite"))]
    result = choose([*weak, strong_off, paid, *ranked], difficulty=1, allow_paid=False)
    assert result["excluded_summary"] == {"executor_fitness": 13, "paid_spend_disabled": 1}
    # The 10-row cap keeps the strongest excluded bindings first.
    shown = [row["binding_id"] for row in result["excluded_candidates"]]
    assert len(shown) == 10 and set(shown[:2]) == {"zz-opus-off", "paid-sonnet"}
    summary = result["ranked_summary"]
    assert summary["count"] == 7 and summary["shown"] == len(result["candidates"]) == 5
    assert sum(summary["hidden_tiers"].values()) == 2
    assert all(isinstance(tier, str) for tier in summary["hidden_tiers"])


def test_clean_unproven_beats_cooling_proven_on_moderate_difficulty():
    pool = [candidate("kimi", "kimi-k3", quota=COOLING),
            candidate("free-new", "unmeasured-free-model", cost="free")]
    result = choose(pool, difficulty=3, kind="code")
    assert result["binding_ref"] == "free-new"
    assert result["reason"] == "prior_only_unproven"
    # Healthy proven models still win outside bounded exploration.
    pool[0]["quota"] = None
    assert choose(pool, difficulty=3, kind="code")["binding_ref"] == "kimi"
    # Review tasks never fall back to an unproven model when a proven model cannot verify independently.
    with pytest.raises(Exception, match="review_not_independent"):
        choose([candidate("free-new", "unmeasured-free-model", cost="free")],
               difficulty=3, kind="review", author_models=("other-model",))


# --- #1890: a route that only ever fails without a reply is not a clean unproven route ---


def _unreliable_profile(streak=5, kind="review", completed=0):
    return {"execution_reliability": {kind: {
        "completed": completed, "non_completions": streak,
        "consecutive_non_completions": streak - completed,
        "recent_completed": float(completed), "recent_non_completions": float(streak - completed),
        "recent_non_completion_ratio": 1.0 if not completed else round((streak - completed) / streak, 4),
        "reliable": completed > 0}}}


def test_mostly_non_completing_route_is_not_picked_as_prior_only_unproven_for_a_review():
    from reverse_agent.platform_v1 import capability_benchmarks as cb
    from reverse_agent.platform_v1 import model_router
    from reverse_agent.platform_v1.routing_capabilities import CapabilityTable
    from tests.platform_v1.test_capability_benchmarks import five_models
    profiles = {"flaky": _unreliable_profile()}
    table = CapabilityTable({"kimi-k3": {"tiers": {"review": 4}}})
    table.benchmarks = cb.BenchmarkPriors(five_models(second_source=False))
    # Another qualifying reviewer exists: the no-reply route is not offered as
    # the clean unproven reviewer, and the decision records why it was not.
    result = model_router.select_model(
        [candidate("flaky", "m3", cost="free"), candidate("proven", "kimi-k3", "subscription")],
        difficulty=3, kind="review", author_models=("opus",), profiles=profiles,
        capability_table=table)
    assert result["binding_ref"] == "proven" and result["reason"] != "prior_only_unproven"
    [row] = [c for c in result["candidates"] if c["binding_id"] == "flaky"]
    assert row["unproven"] and row["execution_reliability"]["consecutive_non_completions"] == 5
    assert row["execution_reliability"]["reliable"] is False
    # A reliable unproven route with a qualifying tier steps in when every proven
    # reviewer is degraded, keeping the strict review tier floor intact.
    cooling = {"decision": "switch", "reason": "liveness_cooldown", "until": "2026-11-16T10:15:00Z", "stalls": 1}
    result = model_router.select_model(
        [candidate("fresh", "m3", cost="free"),
         candidate("proven", "kimi-k3", "subscription", quota=cooling)],
        difficulty=3, kind="review", author_models=("opus",), capability_table=table)
    assert result["binding_ref"] == "fresh" and result["reason"] == "prior_only_unproven"
    # An underpowered unproven route (tier < difficulty) is never admitted as a
    # reviewer even when every proven reviewer is cooling.
    result = model_router.select_model(
        [candidate("underpowered-new", "new-model", cost="free"),
         candidate("proven", "kimi-k3", "subscription", quota=cooling)],
        difficulty=3, kind="review", author_models=("opus",), capability_table=table)
    assert result["binding_ref"] == "proven"
    # An unreliable one in the same degraded-proven pool is not: it stays out of
    # clean_unproven, so the cooling-but-proven reviewer still carries the review.
    result = model_router.select_model(
        [candidate("flaky", "m3", cost="free"),
         candidate("proven", "kimi-k3", "subscription", quota=cooling)],
        difficulty=3, kind="review", author_models=("opus",), profiles=profiles,
        capability_table=table)
    assert result["binding_ref"] == "proven"
    json.dumps(result, allow_nan=False)


def test_unreliable_route_explores_only_under_the_budget_with_growing_backoff():
    from reverse_agent.platform_v1 import model_router
    from reverse_agent.platform_v1.model_profiles import compute_agent_profiles
    from reverse_agent.platform_v1.run_store import TaskStore
    store = TaskStore(":memory:")
    try:
        for seq in range(5):
            task = store.create_task(title="t", executor_kind="opencode", binding_ref="flaky", repository="o/r")
            store._conn.execute("UPDATE tasks SET status='FAILED', failure_classification=? WHERE id=?",
                                ("model_review_abandoned_no_reply", task.id))
            store._conn.execute(
                "INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
                "VALUES (?, ?, 'MODEL_SELECTED', '', '', '', '', ?)",
                (f"sel-{task.id}", task.id, '{"kind":"code","difficulty":3}'))
        store._conn.commit()
        profile = compute_agent_profiles(store)["flaky"]
        assert profile["attempts"] == 0  # capability stays neutral
        reliability = profile["execution_reliability"]["code"]
        assert reliability["consecutive_non_completions"] == 5 and reliability["reliable"] is False
        streak = reliability["consecutive_non_completions"]
        slots = min(streak - 1, model_router.EXPLORATION_BACKOFF_MAX_SLOTS)
        threshold = 0.1 / 2 ** slots
        pool = [candidate("flaky", "new-model", cost="free")]
        kwargs = dict(difficulty=3, kind="code", profiles={"flaky": profile}, capability_table=FIXTURE_TABLE)
        # Outside the backoff threshold, sole unreliable route cannot bypass backoff (even on fallback).
        with pytest.raises(model_router.ModelSelectionError, match="no_runnable_model"):
            model_router.select_model(pool, exploration_draw=1.0, **kwargs)
        with pytest.raises(model_router.ModelSelectionError, match="review_not_independent"):
            model_router.select_model(
                [candidate("flaky", "m3", cost="free")], difficulty=3, kind="review",
                author_models=("opus",), profiles={"flaky": _unreliable_profile(kind="review")},
                capability_table=FIXTURE_TABLE, exploration_budget=0, exploration_draw=1.0)
        result = model_router.select_model(pool, exploration_draw=threshold / 2, **kwargs)
        assert result["binding_ref"] == "flaky" and result["reason"] == "exploration"
        # The backoff grows with the streak: a longer streak admits a smaller draw.
        longer = {**profile, "execution_reliability": {"code": {**reliability,
                    "consecutive_non_completions": streak + 2, "non_completions": streak + 2}}}
        slots_longer = min(streak + 1, model_router.EXPLORATION_BACKOFF_MAX_SLOTS)
        assert slots_longer > slots and 0.1 / 2 ** slots_longer < threshold
        with pytest.raises(model_router.ModelSelectionError, match="no_runnable_model"):
            model_router.select_model(pool, exploration_draw=threshold / 2,
                                      **{**kwargs, "profiles": {"flaky": longer}})
        assert model_router.select_model(pool, exploration_draw=0.1 / 2 ** slots_longer / 2,
                                         **{**kwargs, "profiles": {"flaky": longer}})["reason"] == "exploration"
        # One completed execution restores normal eligibility: it is clean unproven again.
        task = store.create_task(title="t", executor_kind="opencode", binding_ref="flaky", repository="o/r")
        store._conn.execute("UPDATE tasks SET status='COMPLETED' WHERE id=?", (task.id,))
        store._conn.execute(
            "INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
            "VALUES (?, ?, 'MODEL_SELECTED', '', '', '', '', ?)",
            (f"sel-{task.id}", task.id, '{"kind":"code","difficulty":3}'))
        store._conn.commit()
        restored = compute_agent_profiles(store)["flaky"]
        assert restored["execution_reliability"]["code"]["reliable"] is True
        result = model_router.select_model(pool, exploration_draw=1.0,
                                           **{**kwargs, "profiles": {"flaky": restored}})
        assert result["binding_ref"] == "flaky" and result["reason"] == "prior_only_unproven"
        store._conn.close()
    finally:
        store._conn.close()


def test_pinned_unreliable_unproven_route_cannot_bypass_backoff():
    from reverse_agent.platform_v1 import capability_benchmarks as cb
    from reverse_agent.platform_v1 import model_router
    from reverse_agent.platform_v1.routing_capabilities import CapabilityTable
    from tests.platform_v1.test_capability_benchmarks import five_models
    table = CapabilityTable({"kimi-k3": {"tiers": {"review": 4}}})
    table.benchmarks = cb.BenchmarkPriors(five_models(second_source=False))
    code_pool = [candidate("flaky", "m3", cost="free")]
    code_profiles = {"flaky": _unreliable_profile(kind="code")}
    with pytest.raises(model_router.ModelSelectionError, match="no_runnable_model") as exc_code:
        model_router.select_model(
            code_pool, difficulty=3, kind="code", pin="flaky",
            profiles=code_profiles, capability_table=table, exploration_budget=0,
        )
    assert exc_code.value.decision["excluded_summary"] == {"execution_reliability_backoff": 1}

    review_pool = [candidate("flaky", "m3", cost="free")]
    review_profiles = {"flaky": _unreliable_profile(kind="review")}
    for budget, draw in ((0, 1.0), (0.1, 0.0)):
        with pytest.raises(model_router.ModelSelectionError, match="review_not_independent") as exc_rev:
            model_router.select_model(
                review_pool, difficulty=3, kind="review", author_models=("opus",), pin="flaky",
                profiles=review_profiles, capability_table=table,
                exploration_budget=budget, exploration_draw=draw,
            )
        assert exc_rev.value.decision["excluded_summary"] == {"execution_reliability_backoff": 1}

    slots = min(5 - 1, model_router.EXPLORATION_BACKOFF_MAX_SLOTS)
    threshold = 0.1 / 2 ** slots
    probe = model_router.select_model(
        code_pool, difficulty=3, kind="code", pin="flaky",
        profiles=code_profiles, capability_table=table,
        exploration_budget=0.1, exploration_draw=threshold / 2,
    )
    assert probe["binding_ref"] == "flaky" and probe["reason"] == "exploration"
    with pytest.raises(model_router.ModelSelectionError, match="no_runnable_model"):
        model_router.select_model(
            code_pool, difficulty=3, kind="code", pin="flaky",
            profiles=code_profiles, capability_table=table,
            exploration_budget=0.1, exploration_draw=threshold * 2,
        )


def test_retry_narrowing_filters_unreliable_unproven_routes_before_discarding_healthy_peers():
    from reverse_agent.platform_v1 import capability_benchmarks as cb
    from reverse_agent.platform_v1 import model_router
    from reverse_agent.platform_v1.routing_capabilities import CapabilityTable
    from tests.platform_v1.test_capability_benchmarks import five_models
    table = CapabilityTable({"kimi-k3": {"tiers": {"code": 3, "review": 3}}})
    table.benchmarks = cb.BenchmarkPriors(five_models(second_source=False))

    code_result = model_router.select_model(
        [candidate("flaky-high", "m4", cost="free"), candidate("healthy-same", "kimi-k3", "subscription")],
        difficulty=3, kind="code", failed_model="opus", failed_tier=3,
        profiles={"flaky-high": _unreliable_profile(kind="code")},
        capability_table=table, exploration_budget=0,
    )
    assert code_result["binding_ref"] == "healthy-same"
    assert code_result["reason"] == "retry_different_model"

    review_result = model_router.select_model(
        [candidate("flaky-high", "m4", cost="free"), candidate("healthy-same", "kimi-k3", "subscription")],
        difficulty=3, kind="review", author_models=("glm-5.3",),
        failed_model="opus", failed_tier=3,
        profiles={"flaky-high": _unreliable_profile(kind="review")},
        capability_table=table, exploration_budget=0,
    )
    assert review_result["binding_ref"] == "healthy-same"
    assert review_result["reason"] == "retry_different_model"

    cooling_peer = candidate("healthy-cooling", "kimi-k3", "subscription")
    cooling_peer["quota"] = {"status": "cooldown", "until": "2099-01-01T00:00:00Z"}
    for kind, extra in (("code", {}), ("review", {"author_models": ("glm-5.3",)})):
        res = model_router.select_model(
            [candidate("flaky-high", "m4", cost="free"), cooling_peer],
            difficulty=3, kind=kind, failed_model="opus", failed_tier=3,
            profiles={"flaky-high": _unreliable_profile(kind=kind)},
            capability_table=table, exploration_budget=0, **extra,
        )
        assert res["binding_ref"] == "healthy-cooling"
        assert res["reason"] == "retry_different_model"


def test_missed_exploration_backoff_sets_temporary_resource_blocked():
    from reverse_agent.platform_v1 import capability_benchmarks as cb
    from reverse_agent.platform_v1 import goal_service, model_router
    from reverse_agent.platform_v1.routing_capabilities import CapabilityTable
    from tests.platform_v1.test_capability_benchmarks import five_models
    table = CapabilityTable()
    table.benchmarks = cb.BenchmarkPriors(five_models(second_source=False))
    pool = [candidate("flaky", "m4", cost="free")]
    profiles = {"flaky": _unreliable_profile(kind="code")}

    with pytest.raises(model_router.ModelSelectionError) as exc_info:
        model_router.select_model(
            pool, difficulty=3, kind="code", profiles=profiles,
            capability_table=table, exploration_budget=0.1, exploration_draw=1.0,
        )
    assert exc_info.value.decision["temporary_resource_blocked"] is True
    assert exc_info.value.decision["excluded_summary"] == {"execution_reliability_backoff": 1}

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED", "1")
        wait = goal_service._initial_resource_wait(exc_info.value.decision)
        assert wait is not None and wait["kind"] == "resource"

    with pytest.raises(model_router.ModelSelectionError) as exc_rev:
        model_router.select_model(
            pool, difficulty=3, kind="review", author_models=("glm-5.3",),
            profiles={"flaky": _unreliable_profile(kind="review")},
            capability_table=table, exploration_budget=0.1, exploration_draw=1.0,
        )
    assert "temporary_resource_blocked" not in exc_rev.value.decision


@pytest.mark.parametrize("options", [{}, {"quota_held_binding": "old", "quota_preferred_tier": 4},
                                      {"avoid_bindings": ("old",), "stall_tier": 4},
                                      {"failed_model": "glm-5.3", "failed_tier": 3}])
def test_review_outlook_selects_complete_qualifying_route(options):
    pool = [candidate("b", "kimi-k3"), candidate("a", "deepseek-v4-pro", "subscription")]
    seen = []
    def outlook(row):
        seen.append(row["binding_id"])
        return {"state": "ready" if row["binding_id"] == "a" else "held", "until": 123}
    original = choose(pool, difficulty=4, **options)["binding_ref"]
    result = choose(pool, difficulty=4, review_outlook=outlook, **options)
    assert result["binding_ref"] == "a"
    assert seen == (["a"] if original == "a" else ["b", "a"])
    assert result["review_outlook"]["state"] == "ready"
    assert result["score_breakdown"] == next(row["score_breakdown"] for row in result["candidates"]
                                              if row["binding_id"] == "a")
    assert result["model_id"] == "deepseek-v4-pro"


@pytest.mark.parametrize("pin", ["", "b"])
def test_review_outlook_does_not_check_alternatives_when_the_winner_is_ready(pin):
    pool = [candidate("a", "kimi-k3"), candidate("b", "deepseek-v4-pro", "subscription"),
            candidate("c", "opus", "subscription")]
    winner = choose(pool, difficulty=4, pin=pin)["binding_ref"]
    seen = []

    def outlook(row):
        seen.append(row["binding_id"])
        return {"state": "ready"}

    result = choose(pool, difficulty=4, pin=pin, review_outlook=outlook)
    assert result["binding_ref"] == winner
    assert result["review_outlook"] == {"state": "ready"}
    assert seen == [winner]


def test_review_outlook_stops_at_first_ready_qualifying_alternative():
    pool = [candidate("a-none", "kimi-k3")] + [
        candidate(ref, "kimi-k3", "subscription") for ref in ("b-held", "c-ready", "d-ready")
    ]
    seen = []

    def outlook(row):
        seen.append(row["binding_id"])
        return {"state": row["binding_id"].split("-")[1]}

    result = choose(pool, difficulty=4, review_outlook=outlook)
    assert result["binding_ref"] == "c-ready"
    assert result["review_outlook"] == {"state": "ready"}
    assert seen == ["a-none", "b-held", "c-ready"]


def test_review_outlook_never_weakens_implementation_and_does_not_block():
    pool = [candidate("weak", "glm-5.3"), candidate("strong", "kimi-k3")]
    result = choose(pool, difficulty=4, review_outlook=lambda row: {
        "state": "ready" if row["binding_id"] == "weak" else "held", "until": 123})
    assert result["binding_ref"] == "strong"
    assert result["tier"] == 4
    assert result["review_outlook"] == {"state": "held", "until": 123}


def test_review_outlook_considers_more_than_evidence_limit():
    pool = [candidate(str(i), "kimi-k3") for i in range(8)]
    result = choose(pool, difficulty=4, review_outlook=lambda row: {
        "state": "ready" if row["binding_id"] == "7" else "none"})
    assert result["binding_ref"] == "7"



def test_review_availability_earliest_wait_excludes_author_and_weak_routes():
    from reverse_agent.platform_v1.model_router import ModelSelectionError
    def held(ref, model, until):
        from datetime import datetime, timezone
        reset = datetime.fromtimestamp(until, timezone.utc).isoformat()
        return candidate(ref, model, quota={"reason": "quota_capacity", "until": reset})
    pool = [held("author", "opus", 1), held("weak", "glm-5.3", 2),
            held("later", "kimi-k3", 200), held("earlier", "deepseek-v4-pro", 100)]
    with pytest.raises(ModelSelectionError) as caught:
        choose(pool, difficulty=4, kind="review", author_models=("opus",))
    assert caught.value.decision["review_availability"] == {"state": "held", "until": 100}


def test_review_availability_unknown_reset_and_multiple_admitted_holds():
    pool = [candidate("later", "kimi-k3", quota_admission={"decision": "quota_wait", "until": 200}),
            candidate("earlier", "deepseek-v4-pro", quota_admission={"decision": "quota_wait", "until": 100})]
    result = choose(pool, difficulty=4, kind="review", author_models=("opus",))
    assert result["review_availability"] == {"state": "held", "until": 100}
    result = choose([dict(pool[0], quota_admission={"decision": "quota_wait", "until": None})],
                    difficulty=4, kind="review", author_models=("opus",))
    assert result["review_availability"] == {"state": "held"}



def test_review_preference_uses_plan_floor_not_original_implementer_tier():
    pool = [candidate("b", "opus"), candidate("a", "kimi-k3", "subscription")]
    result = choose(pool, difficulty=4, review_outlook=lambda row: {
        "state": "ready" if row["binding_id"] == "a" else "none"})
    assert result["binding_ref"] == "a"
    assert result["tier"] == 4


def test_review_outlook_prefers_ready_over_held_over_none():
    # Equal capability: held outranks none when no ready reviewer exists.
    pool_none_held = [candidate("a-none", "kimi-k3"), candidate("b-held", "deepseek-v4-pro", "subscription")]
    result = choose(pool_none_held, difficulty=4, review_outlook=lambda row: {
        "state": "held" if row["binding_id"] == "b-held" else "none",
        **({"until": 123} if row["binding_id"] == "b-held" else {}),
    })
    assert result["binding_ref"] == "b-held"
    assert result["review_outlook"] == {"state": "held", "until": 123}

    # With ready present, ready outranks held and none; weaker ready never displaces stronger held/none.
    pool_all = [candidate("a-none", "kimi-k3"), candidate("b-held", "deepseek-v4-pro", "subscription"),
                candidate("c-ready", "opus", "subscription")]
    result_all = choose(pool_all, difficulty=4, review_outlook=lambda row: {
        "state": row["binding_id"].split("-")[1],
        **({"until": 123} if row["binding_id"] == "b-held" else {}),
    })
    assert result_all["binding_ref"] == "c-ready"
    assert result_all["review_outlook"] == {"state": "ready"}

    pool_weak_held = [candidate("strong-none", "kimi-k3"), candidate("weak-held", "glm-5.3")]
    result_floor = choose(pool_weak_held, difficulty=4, review_outlook=lambda row: {
        "state": "held" if row["binding_id"] == "weak-held" else "none"})
    assert result_floor["binding_ref"] == "strong-none"


def test_review_outlook_does_not_swap_to_unreliable_unproven_route():
    from reverse_agent.platform_v1 import capability_benchmarks as cb
    from reverse_agent.platform_v1 import model_router
    from reverse_agent.platform_v1.routing_capabilities import CapabilityTable
    from tests.platform_v1.test_capability_benchmarks import five_models
    table = CapabilityTable({"kimi-k3": {"tiers": {"code": 3, "review": 3}}})
    table.benchmarks = cb.BenchmarkPriors(five_models(second_source=False))
    result = model_router.select_model(
        [candidate("healthy-none", "kimi-k3", "subscription"), candidate("flaky-ready", "m4", "free")],
        difficulty=3, kind="code", profiles={"flaky-ready": _unreliable_profile(kind="code")},
        capability_table=table, exploration_budget=0,
        review_outlook=lambda row: {"state": "ready" if row["binding_id"] == "flaky-ready" else "none"},
    )
    assert result["binding_ref"] == "healthy-none"

    flaky_quota = candidate("flaky-quota", "m3", "free", quota={"reason": "quota_capacity", "until": "2099-01-01T00:00:00Z"})
    table.benchmarks = cb.BenchmarkPriors(five_models(second_source=False))
    with pytest.raises(model_router.ModelSelectionError) as exc_q:
        model_router.select_model(
            [flaky_quota], difficulty=3, kind="review", author_models=("glm-5.3",),
            profiles={"flaky-quota": _unreliable_profile(kind="review")},
            capability_table=table,
        )
    assert exc_q.value.decision["review_availability"] == {"state": "none"}

    healthy_quota = candidate("healthy-quota", "m3", "free", quota={"reason": "quota_capacity", "until": "2099-01-01T00:00:00Z"})
    with pytest.raises(model_router.ModelSelectionError) as exc_h:
        model_router.select_model(
            [healthy_quota], difficulty=3, kind="review", author_models=("glm-5.3",),
            profiles={},
            capability_table=table,
        )
    assert exc_h.value.decision["review_availability"]["state"] == "held"


def test_review_availability_handles_mixed_iso_string_and_float_until_values():
    from datetime import datetime, timezone

    earlier_ts = 1_800_000_100.0
    later_iso = datetime.fromtimestamp(1_800_000_500.0, timezone.utc).isoformat().replace("+00:00", "Z")
    pool = [
        candidate("iso-held", "kimi-k3", quota_admission={"decision": "quota_wait", "until": later_iso}),
        candidate("float-held", "deepseek-v4-pro", quota={"reason": "quota_capacity", "until": datetime.fromtimestamp(earlier_ts, timezone.utc).isoformat()}),
        candidate("bad-until", "opus", quota_admission={"decision": "quota_wait", "until": "not-a-timestamp"}),
    ]
    result = choose(pool, difficulty=4, kind="review", author_models=("glm-5.3",))
    assert result["review_availability"] == {"state": "held", "until": earlier_ts}


def astra_pair(old_model):
    from reverse_agent.platform_v1.model_availability import observation
    from reverse_agent.platform_v1.routing_capabilities import CapabilityTable

    evidence = {"account_ref": "a", "observed_at": 1000, "valid_until": 1600,
                "basis": "native_subscription_included_usage"}
    rows = [candidate("a", old_model, "subscription", "codex", connection_id="c", account_ref="a",
                      native_account=True, native_subscription_evidence=evidence),
            candidate("z", "gpt-6.3-astra", "subscription", "codex", connection_id="c", account_ref="a",
                      native_account=True, native_subscription_evidence=evidence)]
    for row in rows:
        row["availability"] = observation(now=1080, success=True)
        row["review_connection"] = {"auth_method": "external_cli_session", "protocol_family": "codex-cli"}

    class Benchmarks:
        def lookup(self, model, kind):
            return {"family": model, "tier": 5, "percentile": .95 if model == "gpt-6.3-astra" else .9,
                    "confidence": "high", "snapshot_id": "synthetic", "sources": []}

    table = CapabilityTable()
    table.benchmarks = Benchmarks()
    profiles = {r["binding_id"]: {"task_buckets": {"code:4": {"attempts": 5, "success_rate": 1., "timeouts": 0}}} for r in rows}
    options = dict(difficulty=4, kind="code", profiles=profiles, capability_table=table, now=1100, exploration_draw=1)
    return rows, options


@pytest.mark.parametrize("old_model", ["gpt-6.2-astra", "gpt-6-astra"])
@pytest.mark.parametrize("reverse", [False, True])
def test_native_subscription_tie_in_router(old_model, reverse):
    rows, options = astra_pair(old_model)
    table = options["capability_table"]
    if reverse:
        rows.reverse()
    result = select_model(rows, **options)
    assert result["binding_ref"] == "z"
    detail = result["score_breakdown"]["native_subscription_tie_break"]
    assert ("included_usage_ratio" in detail) == (old_model == "gpt-6.2-astra")
    assert select_model(rows, **(options | {"pin": "a"}))["binding_ref"] == "a"
    for change in ({"account_ref": "other"}, {"connection_id": "other"},
                   {"native_subscription_evidence": {}}, {"native_account": False},
                   {"credit_multiplier": 1.0}, {"quota": {"decision": "switch", "reason": "quota_exhausted"}}):
        altered = [r | change if r["binding_id"] == "z" else r for r in rows]
        assert select_model(altered, **options)["binding_ref"] == "a"
    assert select_model(rows, **(options | {"now": 1600}))["binding_ref"] == "a"
    assert select_model(rows, **(options | {"overrides": {"z": {"credit_multiplier": 1.0}}}))["binding_ref"] == "a"
    if old_model == "gpt-6-astra":
        original = table.benchmarks.lookup
        table.benchmarks.lookup = lambda model, kind: original(model, kind) | {"confidence": "low"}
        assert select_model(rows, **options)["binding_ref"] == "a"


@pytest.mark.parametrize("reverse", [False, True])
def test_identified_subscription_from_quota_reading_to_selection(monkeypatch, reverse):
    from reverse_agent.model_access.subscription_quota import magpie_account_quotas
    from reverse_agent.platform_v1 import quota_reservation
    from reverse_agent.platform_v1.model_availability import observation
    from reverse_agent.platform_v1.resource_allowances import native_subscription_evidence
    from reverse_agent.platform_v1.trusted_host import _usable_quota

    connection = dict(connection_id="c", auth_method="external_cli_session", account_ref="a",
                      executor_provider_id="codex", upstream_provider_id="openai", protocol_family="codex-cli",
                      base_url="https://chatgpt.com")
    account = dict(account_ref="a", provider="codex", plan="prolite", account_identified=True, state="FRESH",
                   kind="subscription", observed_at="1970-01-01T00:18:10Z", windows=[
                       dict(name="7 days", used_percent=20, resets_at="1970-01-01T02:00:00Z")])
    quota = magpie_account_quotas({"status": "available", "accounts": [account]}, now=1100)["a"]
    monkeypatch.setattr("reverse_agent.platform_v1.trusted_host.time.time", lambda: 1100.)
    reading = _usable_quota("a", [quota])
    need = {"windows": {"weekly": {"p80": 1}}}
    admission = quota_reservation.admission(reading, need, now=1100)
    assert admission["decision"] == "ok"
    evidence = native_subscription_evidence(connection, reading, now=1100)
    rows, options = astra_pair("gpt-6.2-astra")
    for index, row in enumerate(rows):
        row.update(availability=observation(now=1080 + 10 * index, success=True),
                   native_subscription_evidence=evidence, quota_admission=admission)
    result = select_model(rows[::-1] if reverse else rows, **options)
    assert result["binding_ref"] == "z"
    assert result["score_breakdown"]["native_subscription_tie_break"]["included_usage_ratio"] == 3
    assert admission == quota_reservation.admission(reading, need, now=1100)
    for change in ({"source": "public_lead"}, {"provenance": "UNAVAILABLE"}, {"fresh": False},
                   {"account_identified": False}, {"aged_admission": True}, {"state": "UNKNOWN"}):
        assert not native_subscription_evidence(connection, reading | change, now=1100)


@pytest.mark.parametrize("damage", ["ready", "penalty", "unreliable", "future", "expired", "missing", "refusal"])
def test_native_tie_cannot_override_health_or_refusal_order(damage):
    rows, options = astra_pair("gpt-6.2-astra")
    if damage == "unreliable":
        options["profiles"]["z"]["execution_reliability"] = {
            "code": {"reliable": False, "consecutive_non_completions": 8}}
    elif damage == "refusal":
        options.update(needs=("tool_use",), refused_models=("unrelated",))
        for row, tool, risk in zip(rows, (.75, 1.), (0., .25)):
            row["metadata"] = {"tool_reliability": tool, "refusal_rates": {"code": risk}}
    else:
        for row in rows:
            row["availability"].update({"ready": dict(state="READY", reason="managed_login_ready"),
                                        "penalty": dict(penalty=.5), "future": dict(observed_at=1200),
                                        "expired": dict(expires_at=1100), "missing": dict(observed_at=None)}[damage])
    result = select_model(rows, **options)
    assert result["binding_ref"] == "a"
    assert "native_subscription_tie_break" not in result["score_breakdown"]


# --- #1937: rank by 7-day executed stall rate without erasing after a success ---------


def test_stall_rate_ranks_3_in_6_with_last_success_below_clean_pricier_candidate():
    now = 1_800_000_000.0
    attempts = [
        {"status": "READY_FOR_REVIEW", "failure_classification": None, "at": now - 600},
        {"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 1200, "duration_seconds": 2100},
        {"status": "FAILED", "failure_classification": "executor_stalled", "at": now - 1800, "duration_seconds": 1800},
        {"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 2400, "duration_seconds": 2400},
        {"status": "READY_FOR_REVIEW", "failure_classification": None, "at": now - 3000},
        {"status": "READY_FOR_REVIEW", "failure_classification": None, "at": now - 3600},
        # Pre-dispatch quota refusals do not reach execution and must not dilute the denominator.
        {"status": "FAILED", "failure_classification": "quota_exhausted:observed_exhausted", "at": now - 4200},
    ]
    pool = [
        candidate("stally-free", "glm-5.3", "free", liveness_attempts=attempts),
        candidate("clean-sub", "glm-5.3", "subscription"),
    ]
    result = choose(pool, difficulty=3, kind="code", now=now)
    assert result["binding_ref"] == "clean-sub"
    assert result["reason"] == "cheapest_qualifying"
    assert result["stall_rate"] == 0.0
    assert result["stall_attempts"] == 0
    assert result["stall_rate_demoted"] == [{"binding_id": "stally-free", "stall_rate": 0.5, "stall_attempts": 6}]
    stally_detail = next(row for row in result["candidates"] if row["binding_id"] == "stally-free")
    assert (stally_detail["stall_rate"], stally_detail["stall_attempts"], stally_detail["stall_count"]) == (0.5, 6, 3)
    assert stally_detail["score_breakdown"]["stall_rate_penalty"] > 0


def test_high_stall_binding_remains_eligible_when_only_qualifying_candidate():
    now = 1_800_000_000.0
    attempts = [
        {"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 600, "duration_seconds": 1800},
        {"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 1200, "duration_seconds": 1800},
        {"status": "FAILED", "failure_classification": "executor_stalled", "at": now - 1800, "duration_seconds": 1800},
        {"status": "READY_FOR_REVIEW", "failure_classification": None, "at": now - 2400},
    ]
    pool = [candidate("only-strong", "opus", "subscription", liveness_attempts=attempts),
            candidate("weak-clean", "flash-lite", "free")]
    result = choose(pool, difficulty=5, kind="code", now=now)
    assert result["binding_ref"] == "only-strong"
    assert not result["underpowered"]
    assert result["stall_rate"] == 0.75
    assert result["stall_attempts"] == 4


def test_single_stall_keeps_cooldown_without_stall_rate_penalty_below_4_attempts():
    from reverse_agent.platform_v1.quota_guard import liveness_cooldown, stall_rate_stats

    now = 1_800_000_000.0
    attempts = [{"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 300}]
    assert liveness_cooldown(attempts, now=now) is not None
    stats = stall_rate_stats(attempts, now=now, kind="code")
    assert stats["attempts"] == 1 and stats["stalls"] == 1 and stats["high_stall"] is False
    pool = [candidate("one-stall", "glm-5.3", "free", liveness_attempts=attempts),
            candidate("clean-sub", "glm-5.3", "subscription")]
    result = choose(pool, difficulty=3, kind="code", now=now)
    assert result["binding_ref"] == "one-stall"
    assert "stall_rate" not in result
    assert result["score_breakdown"]["stall_rate_penalty"] == 0.0


def test_review_stall_rate_and_step_avoidance_pick_third_qualifying_reviewer():
    now = 1_800_000_000.0
    bad_review_attempts = [
        {"status": "READY_FOR_REVIEW", "failure_classification": None, "at": now - 400},
        {"status": "FAILED", "failure_classification": "model_review_abandoned_no_reply", "at": now - 800},
        # Production stores the bare classification without the colon sub-reason suffix.
        {"status": "FAILED", "failure_classification": "model_review_invalid_output", "at": now - 1200},
        {"status": "READY_FOR_REVIEW", "failure_classification": None, "at": now - 1600},
        # Pre-execution failures must not dilute the executed denominator.
        {"status": "FAILED", "failure_classification": "orphaned_preparation", "at": now - 2000},
        {"status": "FAILED", "failure_classification": "binding_resolution_failed:binding_unavailable", "at": now - 2400},
        {"status": "FAILED", "failure_classification": "stream_budget_exhausted_before_dispatch", "at": now - 2800},
    ]
    pool = [
        candidate("rev-a", "kimi-k3", "free", liveness_attempts=bad_review_attempts),
        candidate("rev-b", "deepseek-v4-pro", "free"),
        candidate("rev-c", "sonnet", "subscription", quota={"decision": "warn", "reason": "near_limit"}),
    ]
    # Review stall rate (counting abandoned_no_reply + persisted bare model_review_invalid_output)
    # demotes rev-a below rev-c even when rev-c carries a soft quota warning.
    by_rate = choose([pool[0], pool[2]], difficulty=4, kind="review", author_models=("glm-5.3",), now=now)
    assert by_rate["binding_ref"] == "rev-c"
    assert by_rate["stall_rate_demoted"] == [{"binding_id": "rev-a", "stall_rate": 0.5, "stall_attempts": 4}]
    # A review step whose last two attempts failed on rev-a and rev-b picks qualifying rev-c before returning to rev-a.
    result = choose(pool, difficulty=4, kind="review", author_models=("glm-5.3",),
                    avoid_bindings=("rev-a", "rev-b"), now=now)
    assert result["binding_ref"] == "rev-c"
    assert result["liveness"]["fallback"] is False


def test_goal_service_review_retry_accumulates_failed_reviewers_to_pick_third(tmp_path):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1.autonomy import AutonomyService
    from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.goal_service import GoalService
    from reverse_agent.platform_v1.run_store import TaskStore

    store = TaskStore(str(tmp_path / "review_retry.sqlite3"))
    try:
        control = PlatformControlStore(store)
        autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
        now = datetime.now(timezone.utc)
        window = autonomy.activate({
            "policy_id": "review-retry-1937", "policy_revision": 1, "owner_identity": "owner",
            "starts_at": (now - timedelta(seconds=5)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(),
            "repositories": ["o/r"], "capabilities": ["execute_task", "validate_task"],
            "max_concurrent_tasks": 2, "max_tasks": 10, "max_retries": 5,
            "confirmation": "ACTIVATE",
        })
        # Include tier-5 rev-a alongside genuine tier-4 rev-b and tier-4 rev-c at difficulty 4:
        # capability escalation must not bounce back to failed tier-5 rev-a while tier-4 rev-c qualifies.
        assert FIXTURE_TIERS["opus"] == 5
        assert FIXTURE_TIERS["deepseek-v4-pro"] == 4
        assert FIXTURE_TIERS["kimi-k3"] == 4
        pool = [
            candidate("rev-a", "opus", "free"),
            candidate("rev-b", "deepseek-v4-pro", "free"),
            candidate("rev-c", "kimi-k3", "subscription"),
        ]
        seen_avoids: list[tuple[str, ...]] = []

        def resolver(plan_task, *, goal=None, failed_binding="", failed_tier=0, avoid_bindings=(), stall_tier=0, **kw):  # noqa: ARG001
            seen_avoids.append(tuple(avoid_bindings))
            if plan_task.kind != "review":
                return {"executor_kind": "opencode", "binding_ref": "coder-1", "model_id": "glm-5.3", "tier": 4, "reason": "fixture"}
            failed_model = next((c["model_id"] for c in pool if c["binding_id"] == failed_binding), "")
            return choose(pool, difficulty=4, kind="review", author_models=("glm-5.3",),
                          failed_model=failed_model, failed_tier=failed_tier,
                          avoid_bindings=avoid_bindings, stall_tier=stall_tier)

        goals = GoalService(store=store, control_store=control, task_resolver=resolver)
        goal = goals.create({"objective": "Review avoidance", "idempotency_key": "rev-avoid-1937",
                             "repository": "o/r", "executor_kind": "opencode", "orchestration_mode": "agent_team"})
        control.save_goal_plan(goal.id, expected_revision=1, spec_markdown="Spec", plan_markdown="Plan",
                               acceptance_criteria=["ok"], tasks=[
                                   {"id": "impl", "kind": "code", "title": "Implement", "instruction": "Edit", "difficulty": 4,
                                    "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
                                   {"id": "rev", "kind": "review", "agent_role": "reviewer", "title": "Review", "instruction": "Check",
                                    "difficulty": 4, "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"},
                                    "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
                               ])
        goals.approve(goal.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, goal.id))
        impl = store.create_task(title="impl", repository="o/r", executor_kind="opencode", binding_ref="coder-1")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(impl.id, st)
        store.append_usage_observation(impl.id, observation_id="obs-impl", execution_id=impl.execution_id,
            role="executor", model_id="glm-5.3", provider_id="local", source_kind="assistant_message", source_id="s1", status="UNKNOWN")
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="impl", task_id=impl.id, dependencies=(), seq=0)

        # Attempt 1 on rev-a fails with model_review_abandoned_no_reply.
        from reverse_agent.platform_v1 import artifact_handoff as artifacts
        rev1 = store.create_task(title="rev1", repository="o/r", executor_kind="opencode", binding_ref="rev-a")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev1.id, st)
        store._conn.execute("UPDATE tasks SET failure_classification = 'model_review_abandoned_no_reply' WHERE id = ?", (rev1.id,))
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="rev", task_id=rev1.id, dependencies=("impl",), seq=1)
        g_approved = control.get_goal(goal.id)
        store._bind_artifact_evidence(rev1.id, category=artifacts.CONTRACT_CATEGORY, label="approved_goal_artifact", document={
            "version": 2, "task_id": rev1.id, "repository": "o/r", "goal_id": goal.id, "goal_revision": 1,
            "goal_artifact_digest": g_approved.artifact_digest, "plan_task_id": "rev", "base_commit": "a" * 40,
            "artifact_input": {"plan_task_id": "impl"}, "export_required": False, "capability": "validate_task",
            "kind": "review", "agent_role": "reviewer", "validation_mode": "model_review",
        })
        store._conn.commit()
        created1 = goals.escalate_failed_tasks(goal.id)
        assert len(created1) == 1
        rev2_id = created1[0]["to_task_id"]
        assert store.get_task(rev2_id).binding_ref == "rev-b"

        # Attempt 2 on rev-b fails with persisted bare model_review_invalid_output -> must pick rev-c, not rev-a.
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev2_id, st)
        store._conn.execute("UPDATE tasks SET failure_classification = 'model_review_invalid_output' WHERE id = ?", (rev2_id,))
        store._conn.commit()
        created2 = goals.escalate_failed_tasks(goal.id)
        assert len(created2) == 1
        rev3_id = created2[0]["to_task_id"]
        assert store.get_task(rev3_id).binding_ref == "rev-c"
        assert set(seen_avoids[-1]) >= {"rev-a", "rev-b"}
    finally:
        store._conn.close()


def test_host_stall_rate_stats_tolerates_incomplete_sqlite_schema(monkeypatch, tmp_path):
    import sqlite3
    from types import SimpleNamespace

    host = fixture_host(monkeypatch, tmp_path)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE tasks (id TEXT, binding_ref TEXT, status TEXT, failure_classification TEXT, updated_at TEXT)")
    host._task_store = SimpleNamespace(_conn=conn)
    assert host._stall_rate_stats({"binding_id": "cheap"}, kind="code", now=1_800_000_000.0) is None
    conn.close()


def test_stall_rank_respects_hard_quota_wait_and_applies_during_refusal_redispatch():
    now = 1_800_000_000.0
    stalls = [
        {"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 600},
        {"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 1200},
        {"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 1800},
        {"status": "READY_FOR_REVIEW", "failure_classification": None, "at": now - 2400},
        {"status": "READY_FOR_REVIEW", "failure_classification": None, "at": now - 3000},
        {"status": "READY_FOR_REVIEW", "failure_classification": None, "at": now - 3600},
    ]
    # Hard quota_wait must never beat a dispatchable route during retry paths (both survive admission).
    hold = {"decision": "quota_wait", "reason": "quota_capacity", "state": "UNKNOWN"}
    retry_pool = [
        candidate("held-clean", "deepseek-v4-pro", "free", quota_admission=hold),
        candidate("runnable-stally", "kimi-k3", "free", liveness_attempts=stalls),
    ]
    retry_res = choose(retry_pool, difficulty=4, kind="code", failed_model="glm-5.3", failed_tier=3, now=now)
    assert retry_res["binding_ref"] == "runnable-stally"
    assert {c["binding_id"] for c in retry_res["candidates"]} == {"held-clean", "runnable-stally"}

    # During refusal redispatch, stall_rate_rank and quota_wait_rank beat unequal refusal_risk.
    profiles_unequal_refusal = {
        "stally-zero-refusal": {
            "task_buckets": {"code:4": {"attempts": 6, "success_rate": 1.0, "timeouts": 0}},
            "refusal_rates": {"code": 0.0},
        },
        "clean-one-refusal": {
            "task_buckets": {"code:4": {"attempts": 6, "success_rate": 1.0, "timeouts": 0}},
            "refusal_rates": {"code": 1 / 6},
        },
    }
    refusal_pool = [
        candidate("stally-zero-refusal", "deepseek-v4-pro", "free", liveness_attempts=stalls),
        candidate("clean-one-refusal", "kimi-k3", "subscription", quota={"decision": "warn", "reason": "near_limit"}),
    ]
    refusal_res = choose(
        refusal_pool, difficulty=4, kind="code", refused_models=("glm-5.3",),
        profiles=profiles_unequal_refusal, now=now,
    )
    assert refusal_res["binding_ref"] == "clean-one-refusal"
    risks = {c["binding_id"]: c["refusal_risk"] for c in refusal_res["candidates"]}
    assert risks["stally-zero-refusal"] == 0.0 and risks["clean-one-refusal"] > risks["stally-zero-refusal"]

    # A quota_wait candidate with zero refusals must not beat a dispatchable peer with one refusal.
    refusal_wait_pool = [
        candidate("stally-zero-refusal", "deepseek-v4-pro", "free", quota_admission=hold),
        candidate("clean-one-refusal", "kimi-k3", "subscription"),
    ]
    refusal_wait_res = choose(
        refusal_wait_pool, difficulty=4, kind="code", refused_models=("glm-5.3",),
        profiles=profiles_unequal_refusal, now=now,
    )
    assert refusal_wait_res["binding_ref"] == "clean-one-refusal"
    assert {c["binding_id"] for c in refusal_wait_res["candidates"]} == {"stally-zero-refusal", "clean-one-refusal"}
    wait_risks = {c["binding_id"]: c["refusal_risk"] for c in refusal_wait_res["candidates"]}
    assert wait_risks["stally-zero-refusal"] == 0.0 and wait_risks["clean-one-refusal"] > wait_risks["stally-zero-refusal"]


def test_stall_rate_pre_dispatch_failures_preserve_threshold_crossing(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1.quota_guard import stall_rate_stats
    from reverse_agent.platform_v1.run_store import TaskStore

    now = 1_800_000_000.0
    pre_dispatch = (
        "native_owner_execution_binding_changed_or_missing",
        "cli_unavailable",
        "model_review_runtime_inside_product",
        "model_review_input_changed",
        "server_process_start_failed",
        "server_process_exited_before_health",
        "server_health_timeout",
        "server_version_invalid",
        "server_event_connect_failed",
        "server_event_content_type_invalid",
        "server_model_provider_required",
    )
    rows = (
        [{"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 600 * (i + 1)} for i in range(3)]
        + [{"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 3600 * (i + 1)} for i in range(7)]
        + [{"status": "FAILED", "failure_classification": cls, "at": now - 50 * (i + 1)} for i, cls in enumerate(pre_dispatch)]
    )
    stats = stall_rate_stats(rows, now=now, kind="code")
    assert stats["stalls"] == 3
    assert stats["attempts"] == 10
    assert stats["rate"] == 0.3
    assert stats["high_stall"] is True

    # Verify through CombinedTrustedHost that adding pre-dispatch server startup failures
    # does not dilute 3/10 (0.30) to 3/11 (0.2727) or restore the stalled binding to first place.
    host = fixture_host(monkeypatch, tmp_path)
    store = TaskStore(tmp_path / "tasks_threshold.sqlite3")
    host._task_store = store
    now_dt = datetime.now(timezone.utc)
    hist = (
        [("FAILED", "server_stream_stalled")] * 3
        + [("READY_FOR_REVIEW", "")] * 7
        + [("FAILED", cls) for cls in ("server_event_connect_failed", "server_event_content_type_invalid", "server_version_invalid")]
    )
    for idx, (status, cls) in enumerate(hist):
        t = store.create_task(title=f"thr-{idx}", repository="owner/repo",
                              executor_kind="opencode", binding_ref="cheap")
        ts = (now_dt - timedelta(minutes=10 * (idx + 1))).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status = ?, failure_classification = ?, created_at = ?, updated_at = ?, failure_at = ? WHERE id = ?",
            (status, cls, ts, ts, ts if status == "FAILED" else "", t.id),
        )
    store._conn.commit()
    res = host._resolve_task_model(PlannedTask("T001", "t", "i", difficulty=2))
    assert res["binding_ref"] != "cheap"
    cheap_row = next(c for c in res["candidates"] if c["binding_id"] == "cheap")
    assert cheap_row["stall_attempts"] == 10
    assert cheap_row["stall_rate"] == 0.3


@pytest.mark.parametrize("task_kind", ["analysis", "writing", "research_design"])
def test_host_router_applies_review_stall_rank_for_reviewer_role_across_all_kinds(monkeypatch, tmp_path, task_kind):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1.run_store import TaskStore

    host = fixture_host(monkeypatch, tmp_path)
    # Give every fixture connection a supported loopback review endpoint so cheap
    # survives review_transport validation and competes purely on stall ranking.
    for conn in host._store.list_connections_public():
        if conn.get("auth_method") == "external_cli_session":
            continue
        clean_conn = {k: v for k, v in conn.items() if k != "external_session_status"}
        host._store.upsert_connection({
            **clean_conn,
            "base_url": "http://127.0.0.1:4000/v1",
            "auth_method": "none",
            "relay_required": False,
        })
    store = TaskStore(tmp_path / f"tasks_{task_kind}.sqlite3")
    host._task_store = store
    task = PlannedTask(
        "R001", "review", "check", kind=task_kind, agent_role="reviewer",
        difficulty=2, artifact_input={"plan_task_id": "impl"},
    )
    # Control case: without stall history, cheap wins.
    control = host._resolve_task_model(task, author_models=("glm-5.3",))
    assert control["binding_ref"] == "cheap"

    now_dt = datetime.now(timezone.utc)
    for idx, (status, cls) in enumerate([
        ("FAILED", "model_review_invalid_output"),
        ("FAILED", "model_review_invalid_output"),
        ("FAILED", "model_review_invalid_output"),
        ("READY_FOR_REVIEW", ""),
        ("READY_FOR_REVIEW", ""),
        ("READY_FOR_REVIEW", ""),
    ]):
        t = store.create_task(title=f"rev-{idx}", repository="owner/repo",
                              executor_kind="opencode", binding_ref="cheap")
        ts = (now_dt - timedelta(hours=6 - idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status = ?, failure_classification = ?, created_at = ?, updated_at = ?, failure_at = ? WHERE id = ?",
            (status, cls, ts, ts, ts if status == "FAILED" else "", t.id),
        )
    store._conn.commit()
    result = host._resolve_task_model(task, author_models=("glm-5.3",))
    assert result["binding_ref"] != "cheap"
    cheap_row = next(c for c in result["candidates"] if c["binding_id"] == "cheap")
    assert cheap_row["stall_rate"] == 0.5
    assert cheap_row["stall_attempts"] == 6


def test_pre_prompt_vs_post_prompt_server_transport_failures_in_stall_rate(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1 import opencode_server_transport as transport
    from reverse_agent.platform_v1.opencode_executor import OpenCodeExecutor
    from reverse_agent.platform_v1.quota_guard import is_executed_attempt
    from reverse_agent.platform_v1.run_store import TaskStore

    client = transport.OpenCodeServerClient(base_url="http://127.0.0.1:4096", username="u", password="p", timeout=5.0)
    monkeypatch.setattr(client, "health", lambda **kw: "1.0.0")

    class _DummyStream:
        def close(self):
            pass

    # 1. Pre-prompt failures in run_role (initial SSE disconnect, initial SSE timeout, session_directory_mismatch, malformed JSON)
    #    must all mark pre_prompt=True on OpenCodeServerTransportError and produce [dispatch_phase=pre_prompt] in executor result.
    pre_cases = [
        ("sse_disconnect", lambda *a, **k: (_ for _ in ()).throw(transport.OpenCodeServerTransportError("server_event_disconnected")), None),
        ("sse_timeout", lambda *a, **k: (_ for _ in ()).throw(transport.OpenCodeServerTransportError("server_event_timeout")), None),
        ("session_mismatch", lambda *a, **k: {"type": "server.connected"}, lambda **k: (_ for _ in ()).throw(transport.OpenCodeServerTransportError("session_directory_mismatch"))),
        ("session_malformed", lambda *a, **k: {"type": "server.connected"}, lambda **k: (_ for _ in ()).throw(transport.OpenCodeServerTransportError("server_json_malformed"))),
    ]
    executor = object.__new__(OpenCodeExecutor)
    persisted_pre_rows = []
    for label, read_fn, create_fn in pre_cases:
        monkeypatch.setattr(client, "_open_sse", lambda **kw: _DummyStream())
        monkeypatch.setattr(client, "_read_sse_event", read_fn)
        if create_fn is not None:
            monkeypatch.setattr(client, "create_session", create_fn)
        with pytest.raises(transport.OpenCodeServerTransportError) as exc_info:
            client.run_role(
                directory=str(tmp_path), title=label, prompt="hi",
                provider_id="p", model_id="m", agent="", usage_observer=lambda u: False,
            )
        assert getattr(exc_info.value, "pre_prompt", False) is True, label
        cls = str(exc_info.value)
        if not cls.startswith("server_"):
            cls = "server_transport_failed"
        res = executor._server_failure_result(
            task_id="t1", worktree=tmp_path, execution_id="e1", role="implementer",
            event_callback=None, classification=cls, abort_state="NOT_REQUESTED",
            pre_prompt=bool(getattr(exc_info.value, "pre_prompt", False)),
        )
        assert "[dispatch_phase=pre_prompt]" in res.error, label
        persisted_pre_rows.append((res.failure_classification, res.error))

    # 2. Post-prompt server_event_disconnected (after prompt_async ran) must NOT mark pre_prompt=True.
    read_calls = {"n": 0}
    def _post_prompt_read(*a, **k):
        read_calls["n"] += 1
        if read_calls["n"] == 1:
            return {"type": "server.connected"}
        raise transport.OpenCodeServerTransportError("server_event_disconnected")

    monkeypatch.setattr(client, "_open_sse", lambda **kw: _DummyStream())
    monkeypatch.setattr(client, "_read_sse_event", _post_prompt_read)
    monkeypatch.setattr(client, "create_session", lambda **kw: "ses_123456")
    monkeypatch.setattr(client, "prompt_async", lambda **kw: None)
    with pytest.raises(transport.OpenCodeServerTransportError) as post_exc:
        client.run_role(
            directory=str(tmp_path), title="post", prompt="hi",
            provider_id="p", model_id="m", agent="", usage_observer=lambda u: False,
        )
    assert getattr(post_exc.value, "pre_prompt", False) is False
    post_res = executor._server_failure_result(
        task_id="t2", worktree=tmp_path, execution_id="e2", role="implementer",
        event_callback=None, classification=str(post_exc.value), abort_state="NOT_REQUESTED",
        pre_prompt=bool(getattr(post_exc.value, "pre_prompt", False)),
    )
    assert "[dispatch_phase=pre_prompt]" not in post_res.error
    assert is_executed_attempt({"status": "FAILED", "failure_classification": post_res.failure_classification, "failure_detail": post_res.error}) is True

    # 3. Verify through CombinedTrustedHost: 3 stalls + 7 successes + all 4 persisted pre-prompt rows
    #    stays 3/10 (0.30) and demotes cheap; adding the post-prompt disconnect turns it into 3/11 (0.2727).
    host = fixture_host(monkeypatch, tmp_path)
    store = TaskStore(tmp_path / "tasks_phase.sqlite3")
    host._task_store = store
    now_dt = datetime.now(timezone.utc)
    hist = (
        [("FAILED", "server_stream_stalled", "opencode_server:server_stream_stalled")] * 3
        + [("READY_FOR_REVIEW", "", "")] * 7
        + [("FAILED", cls, detail) for cls, detail in persisted_pre_rows]
    )
    for idx, (status, cls, detail) in enumerate(hist):
        t = store.create_task(title=f"ph-{idx}", repository="owner/repo",
                              executor_kind="opencode", binding_ref="cheap")
        ts = (now_dt - timedelta(minutes=10 * (idx + 1))).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status = ?, failure_classification = ?, failure_detail = ?, created_at = ?, updated_at = ?, failure_at = ? WHERE id = ?",
            (status, cls, detail, ts, ts, ts if status == "FAILED" else "", t.id),
        )
    store._conn.commit()
    res_pre = host._resolve_task_model(PlannedTask("T001", "t", "i", difficulty=2))
    assert res_pre["binding_ref"] != "cheap"
    cheap_pre = next(c for c in res_pre["candidates"] if c["binding_id"] == "cheap")
    assert cheap_pre["stall_attempts"] == 10 and cheap_pre["stall_rate"] == 0.3

    # Now add the post-prompt disconnect -> denominator becomes 11 (3/11 = 0.2727 < 0.30), cheap is no longer demoted.
    t_post = store.create_task(title="ph-post", repository="owner/repo",
                               executor_kind="opencode", binding_ref="cheap")
    ts_post = (now_dt - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    store._conn.execute(
        "UPDATE tasks SET status = 'FAILED', failure_classification = ?, failure_detail = ?, created_at = ?, updated_at = ?, failure_at = ? WHERE id = ?",
        (post_res.failure_classification, post_res.error, ts_post, ts_post, ts_post, t_post.id),
    )
    store._conn.commit()
    res_post = host._resolve_task_model(PlannedTask("T001", "t", "i", difficulty=2))
    cheap_post = next(c for c in res_post["candidates"] if c["binding_id"] == "cheap")
    assert cheap_post["stall_attempts"] == 11 and cheap_post["stall_rate"] == 0.2727
    assert res_post["binding_ref"] == "cheap"

    # 4. Setup budget expiring during create_session (both idle deadline and role deadline) must fail
    #    as pre_prompt=True OpenCodeServerTransportError without calling prompt_async or turning into stall.
    for timeout_val, idle_val in ((60.0, 0.2), (0.2, 60.0)):
        t_client = transport.OpenCodeServerClient(
            base_url="http://127.0.0.1:4096", username="u", password="p",
            timeout=timeout_val, idle_timeout=idle_val,
        )
        now_box = {"t": 1000.0}
        monkeypatch.setattr(transport.time, "monotonic", lambda: now_box["t"])
        monkeypatch.setattr(t_client, "health", lambda **kw: "1.0.0")
        monkeypatch.setattr(t_client, "_open_sse", lambda **kw: _DummyStream())
        monkeypatch.setattr(t_client, "_read_sse_event", lambda *a, **k: {"type": "server.connected"})
        prompt_called = {"n": 0}
        def _slow_create(**kw):
            now_box["t"] += 1.0  # consume setup budget completely
            return "ses_late_123"
        def _fail_if_prompt(**kw):
            prompt_called["n"] += 1
            raise AssertionError("prompt_async must not be called after setup budget expired")
        monkeypatch.setattr(t_client, "create_session", _slow_create)
        monkeypatch.setattr(t_client, "prompt_async", _fail_if_prompt)
        with pytest.raises(transport.OpenCodeServerTransportError, match="server_event_timeout") as exp_exc:
            t_client.run_role(
                directory=str(tmp_path), title="setup-expire", prompt="hi",
                provider_id="p", model_id="m", agent="", usage_observer=lambda u: False,
            )
        assert getattr(exp_exc.value, "pre_prompt", False) is True
        assert prompt_called["n"] == 0

    # 5. Ordinary setup exception before entered_server_run (e.g. lease provider error) marks [dispatch_phase=pre_prompt].
    from types import SimpleNamespace as _NS
    setup_exec = object.__new__(OpenCodeExecutor)
    setup_exec._model_id = "p/m"
    setup_exec._timeout = 30
    setup_exec._binding_resolution = _NS(
        binding_ref="cheap", connection_id="c1", executor_id="opencode",
        provider_id="p", model_id="p/m", auth_method="api_key", relay_required=True,
    )
    setup_exec._binding_event_metadata = lambda: {}
    setup_exec._lease_provider = lambda res: (_ for _ in ()).throw(RuntimeError("connection_id_drift_before_lease"))
    setup_res = setup_exec._run_server_executor_core(
        task_id="t-lease", store=store, worktree=tmp_path, execution_id="exec-lease",
        cli_path="opencode", is_cmd=False, event_callback=None,
        role_context=_NS(role="implementer"), prompt="hi",
    )
    assert setup_res.failure_classification == "server_transport_internal_failure"
    assert "[dispatch_phase=pre_prompt]" in setup_res.error
    assert is_executed_attempt({
        "status": "FAILED", "failure_classification": setup_res.failure_classification,
        "failure_detail": setup_res.error,
    }) is False

    # 6. OSError during start_managed_server port reservation and generic HTTP errors during health/SSE setup
    #    must both carry pre_prompt=True so they never dilute the executed-attempt denominator.
    monkeypatch.setattr(transport, "_reserve_loopback_port", lambda: (_ for _ in ()).throw(OSError("port bind denied")))
    with pytest.raises(OSError) as port_exc:
        transport.start_managed_server(
            cli_path="opencode", is_cmd=False, cwd=str(tmp_path), child_env={}, timeout=5.0,
        )
    assert getattr(port_exc.value, "pre_prompt", False) is True

    import http.client
    bad_client = transport.OpenCodeServerClient(base_url="http://127.0.0.1:4096", username="u", password="p", timeout=5.0)
    monkeypatch.setattr(bad_client, "health", lambda **kw: (_ for _ in ()).throw(http.client.BadStatusLine("EOF")))
    with pytest.raises(http.client.BadStatusLine) as http_exc:
        bad_client.run_role(
            directory=str(tmp_path), title="bad-health", prompt="hi",
            provider_id="p", model_id="m", agent="", usage_observer=lambda u: False,
        )
    assert getattr(http_exc.value, "pre_prompt", False) is True


def test_codex_authored_review_transport_preference_respects_stall_rate_rank():
    now = 1_800_000_000.0
    stalls = [
        {"status": "FAILED", "failure_classification": "model_review_invalid_output", "at": now - 600},
        {"status": "FAILED", "failure_classification": "model_review_invalid_output", "at": now - 1200},
        {"status": "FAILED", "failure_classification": "model_review_invalid_output", "at": now - 1800},
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 2400},
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 3000},
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 3600},
    ]
    clean = [
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 600 * (i + 1)}
        for i in range(6)
    ]
    pool = [
        candidate("toolless-stally", "opus", "free", executor="opencode", liveness_attempts=stalls),
        candidate("codex-clean", "sonnet", "subscription", executor="codex", liveness_attempts=clean),
    ]
    res = choose(
        pool, difficulty=5, kind="review",
        author_models=("gpt-6.1-sol",), author_executors=("codex",), now=now,
    )
    assert res["binding_ref"] == "codex-clean"

    # Mixed-transport stall retry: a quota_wait 0/6-stall Claude reviewer must NOT beat a ready 0/6-stall Codex reviewer.
    hold = {"decision": "quota_wait", "reason": "quota_capacity", "state": "UNKNOWN"}
    retry_pool = [
        candidate("toolless-stally", "opus", "free", executor="opencode", liveness_attempts=stalls),
        candidate("codex-clean", "sonnet", "subscription", executor="codex", liveness_attempts=clean),
        {**candidate("claude-held", "claude-sonnet-4-6", "subscription", executor="claude_code",
                     quota_admission=hold, liveness_attempts=clean),
         "review_connection": {"auth_method": "external_cli_session", "relay_required": False}},
    ]
    retry_res = choose(
        retry_pool, difficulty=5, kind="review",
        author_models=("gpt-6.1-sol",), author_executors=("codex",),
        avoid_bindings=("other-failed",), stall_tier=5, now=now,
    )
    assert retry_res["binding_ref"] == "codex-clean"


def test_managed_server_close_preserves_pre_prompt_error_and_oversized_prompt_is_pre_prompt(monkeypatch, tmp_path):
    import http.client
    from reverse_agent.platform_v1 import opencode_server_transport as transport

    # 1. Oversized prompt fails inside local _request construction with pre_prompt=True before opener.open.
    monkeypatch.setattr(transport, "MAX_JSON_BYTES", 64)
    client = transport.OpenCodeServerClient(
        base_url="http://127.0.0.1:4096", username="u", password="p", timeout=5.0,
    )
    with pytest.raises(transport.OpenCodeServerTransportError, match="server_request_too_large") as exc_info:
        client.prompt_async(
            directory=str(tmp_path), session_id="ses_123", prompt="A" * 200,
            provider_id="p", model_id="m", agent="", timeout=5.0,
        )
    assert getattr(exc_info.value, "pre_prompt", False) is True

    # 2. ManagedOpenCodeServer.close() suppresses dispose BadStatusLine and still reaps the child process.
    waited = {"n": 0}
    class _FakeProc:
        def wait(self, timeout=None):  # noqa: ARG002
            waited["n"] += 1
            return 0
    bad_client = transport.OpenCodeServerClient(base_url="http://127.0.0.1:4096", username="u", password="p", timeout=5.0)
    monkeypatch.setattr(bad_client, "dispose", lambda **kw: (_ for _ in ()).throw(http.client.BadStatusLine("EOF")))
    managed = transport.ManagedOpenCodeServer(process=_FakeProc(), client=bad_client, directory=str(tmp_path))
    managed.close()
    assert waited["n"] == 1


def test_review_preparation_failures_do_not_dilute_stall_threshold(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1.quota_guard import is_executed_attempt
    from reverse_agent.platform_v1.run_store import TaskStore

    # Review preparation failures persisted before any reviewer RPC must never dilute 3/10 (0.30) to 3/11.
    prep_rows = [
        ("model_review_workspace_unavailable", "model_review_workspace_unavailable [dispatch_phase=pre_prompt]"),
        ("binding_disabled", "binding_disabled [dispatch_phase=pre_prompt]"),
        ("codex_managed_login_unavailable", "codex_managed_login_unavailable [dispatch_phase=pre_prompt]"),
        ("model_review_abandoned_no_reply",
         "model_review_abandoned_no_reply:codex_project_configuration_unapproved: reviewer call op1 ended with no reply [dispatch_phase=pre_prompt]"),
        # Also verify legacy rows without the [dispatch_phase=pre_prompt] tag stay excluded by classification prefix.
        ("model_review_workspace_unavailable", "model_review_workspace_unavailable"),
        ("binding_disabled", "binding_disabled"),
        ("codex_managed_login_unavailable", "codex_managed_login_unavailable"),
    ]
    for cls, detail in prep_rows:
        assert is_executed_attempt({"status": "FAILED", "failure_classification": cls, "failure_detail": detail}) is False

    host = fixture_host(monkeypatch, tmp_path)
    for conn in host._store.list_connections_public():
        if conn.get("auth_method") == "external_cli_session":
            continue
        clean_conn = {k: v for k, v in conn.items() if k != "external_session_status"}
        host._store.upsert_connection({
            **clean_conn,
            "base_url": "http://127.0.0.1:4000/v1",
            "auth_method": "none",
            "relay_required": False,
        })
    store = TaskStore(tmp_path / "tasks_rev_prep.sqlite3")
    host._task_store = store
    now_dt = datetime.now(timezone.utc)
    hist = (
        [("FAILED", "model_review_invalid_output", "model_review_invalid_output:not_json")] * 3
        + [("READY_FOR_REVIEW", "", "")] * 7
        + [("FAILED", cls, detail) for cls, detail in prep_rows]
    )
    for idx, (status, cls, detail) in enumerate(hist):
        t = store.create_task(title=f"rp-{idx}", repository="owner/repo",
                              executor_kind="opencode", binding_ref="cheap")
        ts = (now_dt - timedelta(minutes=10 * (idx + 1))).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status = ?, failure_classification = ?, failure_detail = ?, created_at = ?, updated_at = ?, failure_at = ? WHERE id = ?",
            (status, cls, detail, ts, ts, ts if status == "FAILED" else "", t.id),
        )
    store._conn.commit()
    task = PlannedTask("R002", "review", "check", kind="review", agent_role="reviewer",
                       difficulty=2, artifact_input={"plan_task_id": "impl"})
    res = host._resolve_task_model(task, author_models=("glm-5.3",))
    assert res["binding_ref"] != "cheap"
    cheap_row = next(c for c in res["candidates"] if c["binding_id"] == "cheap")
    assert cheap_row["stall_attempts"] == 10
    assert cheap_row["stall_rate"] == 0.3


def test_review_stall_retry_quota_wait_does_not_beat_dispatchable_shared_upstream_reviewer():
    from reverse_agent.platform_v1.model_router import upstream_keys

    now = 1_800_000_000.0
    clean = [
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 600 * (i + 1)}
        for i in range(6)
    ]
    hold = {"decision": "quota_wait", "reason": "quota_capacity", "state": "UNKNOWN"}
    # rev-failed (avoided) and codex-ready share account_ref="acct-shared"; claude-held is on a distinct upstream ("acct-claude") but quota_wait.
    rev_failed = {**candidate("rev-failed", "opus", "free", executor="opencode", liveness_attempts=clean),
                  "account_ref": "acct-shared"}
    codex_ready = {**candidate("codex-ready", "sonnet", "subscription", executor="codex", liveness_attempts=clean),
                   "account_ref": "acct-shared"}
    claude_held = {**candidate("claude-held", "claude-sonnet-4-6", "subscription", executor="claude_code",
                               quota_admission=hold, liveness_attempts=clean),
                   "account_ref": "acct-claude",
                   "review_connection": {"auth_method": "external_cli_session", "relay_required": False}}
    assert upstream_keys(rev_failed) == upstream_keys(codex_ready)
    assert upstream_keys(claude_held) != upstream_keys(codex_ready)

    pool = [rev_failed, codex_ready, claude_held]
    res = choose(
        pool, difficulty=5, kind="review",
        author_models=("gpt-6.1-sol",), author_executors=("codex",),
        avoid_bindings=("rev-failed",), stall_tier=5, now=now,
    )
    assert res["binding_ref"] == "codex-ready"

    # Also verify with genuine BenchmarkPriors (no owner_table entry for m4 -> tier_source="benchmark", unproven=True):
    # (a) benchmark-rated dispatchable Codex reviewer beats quota_wait proven Claude reviewer, and
    # (b) 0/6-stall benchmark-rated Codex reviewer beats 3/6-stall proven reviewer in BOTH input orders.
    from reverse_agent.platform_v1 import capability_benchmarks as cb, routing_capabilities
    from tests.platform_v1.test_capability_benchmarks import five_models

    bench_table = routing_capabilities.CapabilityTable({
        "opus": {"tiers": {"review": 4}},
        "claude-sonnet-4-6": {"tiers": {"review": 4}},
    })
    bench_table.benchmarks = cb.BenchmarkPriors(five_models(second_source=False))
    bench_codex = {**candidate("codex-bench", "m4", "subscription", executor="codex", liveness_attempts=clean),
                   "account_ref": "acct-shared"}
    bench_rev_failed = {**candidate("rev-failed", "opus", "free", executor="opencode", liveness_attempts=clean),
                        "account_ref": "acct-shared"}
    bench_claude_held = {**candidate("claude-held", "claude-sonnet-4-6", "subscription", executor="claude_code",
                                     quota_admission=hold, liveness_attempts=clean),
                         "account_ref": "acct-claude",
                         "review_connection": {"auth_method": "external_cli_session", "relay_required": False}}
    bench_profiles = {
        "rev-failed": {"task_buckets": {"review:4": {"attempts": 3, "success_rate": 1.0, "timeouts": 0}}},
        "claude-held": {"task_buckets": {"review:4": {"attempts": 3, "success_rate": 1.0, "timeouts": 0}}},
    }
    import itertools
    for perm in itertools.permutations([bench_rev_failed, bench_codex, bench_claude_held]):
        res_unproven = select_model(
            list(perm),
            difficulty=4, kind="review", author_models=("gpt-6.1-sol",), author_executors=("codex",),
            avoid_bindings=("rev-failed",), stall_tier=4,
            profiles=bench_profiles, capability_table=bench_table, allow_paid=True, now=now,
        )
        assert res_unproven["binding_ref"] == "codex-bench"
        by_id = {c["binding_id"]: c for c in res_unproven["candidates"]}
        assert by_id["codex-bench"]["tier_source"] == "benchmark" and by_id["codex-bench"]["unproven"] is True
        assert by_id["claude-held"]["unproven"] is False

    # (b) 3/6-stall proven reviewer (latest attempt successful, no cooldown/quota hold) vs 0/6-stall benchmark reviewer:
    stalls_latest_ok = [
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 600},
        {"status": "FAILED", "failure_classification": "model_review_invalid_output", "at": now - 1200},
        {"status": "FAILED", "failure_classification": "model_review_invalid_output", "at": now - 1800},
        {"status": "FAILED", "failure_classification": "model_review_invalid_output", "at": now - 2400},
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 3000},
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 3600},
    ]
    proven_stally = {**candidate("proven-stally", "claude-sonnet-4-6", "subscription", executor="claude_code",
                                 liveness_attempts=stalls_latest_ok),
                     "account_ref": "acct-claude",
                     "review_connection": {"auth_method": "external_cli_session", "relay_required": False}}
    stally_profiles = {
        "proven-stally": {"task_buckets": {"review:4": {"attempts": 6, "success_rate": 0.5, "timeouts": 0}}},
    }
    for ordered_pool in ([proven_stally, bench_codex], [bench_codex, proven_stally]):
        res_stall = select_model(
            ordered_pool, difficulty=4, kind="review",
            author_models=("gpt-6.1-sol",), author_executors=("codex",),
            profiles=stally_profiles, capability_table=bench_table, allow_paid=True, now=now,
        )
        assert res_stall["binding_ref"] == "codex-bench"
        s_by_id = {c["binding_id"]: c for c in res_stall["candidates"]}
        assert s_by_id["codex-bench"]["tier_source"] == "benchmark" and s_by_id["codex-bench"]["unproven"] is True
        assert s_by_id["proven-stally"]["unproven"] is False and s_by_id["proven-stally"]["stall_rate"] == 0.5

    # (c) Equally UNKNOWN availability (e.g. latest success 36h ago -> availability cache expired, 7d stall valid):
    #     0/6-stall benchmark candidate must still beat 3/6-stall proven candidate for both code and review in both orders.
    unknown_avail = {"state": "UNKNOWN", "reason": "stale"}
    stalls_36h = [
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 36 * 3600},
        {"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 40 * 3600},
        {"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 44 * 3600},
        {"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 48 * 3600},
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 52 * 3600},
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 56 * 3600},
    ]
    clean_36h = [
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - (36 + i * 4) * 3600}
        for i in range(6)
    ]
    unk_table = routing_capabilities.CapabilityTable({
        "claude-sonnet-4-6": {"tiers": {"code": 4, "review": 4}},
    })
    unk_table.benchmarks = cb.BenchmarkPriors(five_models(second_source=False))
    unk_proven = {
        **candidate("proven-unk-stally", "claude-sonnet-4-6", "subscription", executor="claude_code",
                    liveness_attempts=stalls_36h),
        "availability": unknown_avail,
        "account_ref": "acct-claude",
        "review_connection": {"auth_method": "external_cli_session", "relay_required": False},
    }
    unk_bench = {
        **candidate("bench-unk-clean", "m4", "subscription", executor="codex", liveness_attempts=clean_36h),
        "availability": unknown_avail,
        "account_ref": "acct-shared",
    }
    unk_profiles = {
        "proven-unk-stally": {"task_buckets": {
            "code:4": {"attempts": 6, "success_rate": 0.9, "timeouts": 0},
            "review:4": {"attempts": 6, "success_rate": 0.9, "timeouts": 0},
        }},
    }
    for task_kind in ("code", "review"):
        extra = {"author_models": ("gpt-6.1-sol",), "author_executors": ("codex",)} if task_kind == "review" else {}
        for ordered_pool in ([unk_proven, unk_bench], [unk_bench, unk_proven]):
            res_unk = select_model(
                ordered_pool, difficulty=4, kind=task_kind, exploration_budget=0,
                profiles=unk_profiles, capability_table=unk_table, allow_paid=True, now=now, **extra,
            )
            assert res_unk["binding_ref"] == "bench-unk-clean", (task_kind, res_unk["binding_ref"])

    # (d) Strict quality floor (R2/R3/low-verifiability) during Codex-authored review with two toolless reviewers:
    #     proven 3/6-stall toolless reviewer must beat unproven 0/6-stall toolless reviewer in both input orders
    #     and for both AVAILABLE and equally UNKNOWN availability.
    for avail in ({"state": "AVAILABLE", "reason": "fixture"}, unknown_avail):
        tl_proven = {
            **candidate("toolless-proven-stally", "claude-sonnet-4-6", "subscription", executor="opencode",
                        liveness_attempts=stalls_36h),
            "availability": avail,
            "account_ref": "acct-a",
        }
        tl_bench = {
            **candidate("toolless-bench-clean", "m4", "subscription", executor="opencode",
                        liveness_attempts=clean_36h),
            "availability": avail,
            "account_ref": "acct-b",
        }
        tl_profiles = {
            "toolless-proven-stally": {"task_buckets": {"review:4": {"attempts": 6, "success_rate": 0.9, "timeouts": 0}}},
        }
        for floor_kw in ({"change_risk": "R2"}, {"change_risk": "R3"}, {"verifiability": "low"}):
            for ordered_pool in ([tl_proven, tl_bench], [tl_bench, tl_proven]):
                res_floor = select_model(
                    ordered_pool, difficulty=4, kind="review",
                    author_models=("gpt-6.1-sol",), author_executors=("codex",),
                    exploration_budget=0, profiles=tl_profiles, capability_table=unk_table,
                    allow_paid=True, now=now, **floor_kw,
                )
                assert res_floor["binding_ref"] == "toolless-proven-stally", (avail, floor_kw, res_floor["binding_ref"])


def test_post_dispatch_review_not_independent_counts_as_executed_attempt():
    from reverse_agent.platform_v1.quota_guard import is_executed_attempt

    # Pre-dispatch review_not_independent carries [dispatch_phase=pre_prompt] -> excluded.
    assert is_executed_attempt({
        "status": "FAILED", "failure_classification": "review_not_independent",
        "failure_detail": "review_not_independent [dispatch_phase=pre_prompt]",
    }) is False
    # Post-dispatch review_not_independent (e.g. response echoed wrong model) has no pre_prompt marker -> counted.
    assert is_executed_attempt({
        "status": "FAILED", "failure_classification": "review_not_independent",
        "failure_detail": "review_not_independent",
    }) is True


def test_toolless_review_lease_failure_marks_pre_prompt():
    from reverse_agent.platform_v1 import model_review_transport

    resolution = SimpleNamespace(
        executor_id="opencode", provider_id="p", model_id="p/m",
        auth_method="api_key", relay_required=True, native_endpoint="/chat/completions",
        base_url="https://api.example.com/v1",
    )
    with pytest.raises(TaskStoreError, match="transport_error") as exc_info:
        model_review_transport.review(
            "prompt", resolution,
            lambda r: (_ for _ in ()).throw(RuntimeError("connection_id_drift_before_lease")),
        )
    assert getattr(exc_info.value, "pre_prompt", False) is True

    # Preflight connection validation failure before dispatch also marks pre_prompt=True.
    bad_resolution = SimpleNamespace(
        executor_id="opencode", provider_id="p", model_id="p/m",
        auth_method="none", relay_required=False, native_endpoint="/chat/completions",
        base_url="https://api.example.com/v1",
    )
    with pytest.raises(TaskStoreError, match="model_review_connection_unsupported") as preflight_exc:
        model_review_transport.review("prompt", bad_resolution, lambda r: None)
    assert getattr(preflight_exc.value, "pre_prompt", False) is True

    # Final _review_timeout() expiry inside _post before urlopen_direct must also mark pre_prompt=True
    # for both keyless gateway ([10, 0]) and relay ([10, 9, 0]) transports with zero HTTP calls.
    from unittest.mock import patch
    gw_res = SimpleNamespace(
        executor_id="opencode", provider_id="p", model_id="p/m",
        auth_method="none", relay_required=False, native_endpoint="/chat/completions",
        base_url="http://127.0.0.1:4000/v1",
    )
    gw_seq = iter([10, 0])
    with patch.object(model_review_transport, "remaining_arm_seconds", side_effect=lambda: next(gw_seq)), \
         patch.object(model_review_transport, "urlopen_direct", side_effect=AssertionError("no http call")) as send_gw:
        with pytest.raises(TaskStoreError, match="benchmark_arm_deadline_expired") as gw_exc:
            model_review_transport.review("prompt", gw_res, lambda r: None)
        assert getattr(gw_exc.value, "pre_prompt", False) is True
        assert send_gw.call_count == 0

    class _FakeLease:
        relay_url = "http://127.0.0.1:4099/v1"
        lease_id = "lease-1"
        model_id = "reverse-agent-relay/m"
        def bind_execution_deadline(self, seconds):  # noqa: ARG002
            pass
        def release(self):
            pass

    relay_seq = iter([10, 9, 0])
    with patch.object(model_review_transport, "remaining_arm_seconds", side_effect=lambda: next(relay_seq)), \
         patch.object(model_review_transport, "urlopen_direct", side_effect=AssertionError("no http call")) as send_rl:
        with pytest.raises(TaskStoreError, match="benchmark_arm_deadline_expired") as rl_exc:
            model_review_transport.review("prompt", resolution, lambda r: _FakeLease())
        assert getattr(rl_exc.value, "pre_prompt", False) is True
        assert send_rl.call_count == 0


def test_proven_high_stall_implementer_preserved_for_review_outlook_fallback():
    now = 1_800_000_000.0
    stalls_latest_ok = [
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 600},
        {"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 1200},
        {"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 1800},
        {"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 2400},
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 3000},
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 3600},
    ]
    clean = [
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 600 * (i + 1)}
        for i in range(6)
    ]
    # Implementer A (3/6 stalls, review tier 3) and Implementer B (0/6 stalls, review tier 4):
    # B is the only tier-4 reviewer, so review_outlook marks B as "none" and A as "ready".
    # proven_pool must keep A alongside B so the goal remains routable (A implements, B reviews) in both orders.
    table = {
        "deepseek-v4-pro": {"tiers": {"code": 4, "review": 3}},
        "kimi-k3": {"tiers": {"code": 4, "review": 4}},
    }
    impl_a = candidate("impl-a", "deepseek-v4-pro", "free", liveness_attempts=stalls_latest_ok)
    impl_b = candidate("impl-b", "kimi-k3", "free", liveness_attempts=clean)
    profiles = {
        "impl-a": {"task_buckets": {"code:4": {"attempts": 3, "success_rate": 1.0, "timeouts": 0}}},
        "impl-b": {"task_buckets": {"code:4": {"attempts": 3, "success_rate": 1.0, "timeouts": 0}}},
    }
    for ordered_pool in ([impl_a, impl_b], [impl_b, impl_a]):
        res = select_model(
            ordered_pool, difficulty=4, kind="code",
            profiles=profiles, capability_table=table, allow_paid=True, now=now,
            review_outlook=lambda row: {"state": "ready" if row["binding_id"] == "impl-a" else "none"},
        )
        assert res["binding_ref"] == "impl-a"


def test_goal_service_review_stall_retry_recognizes_agent_role_reviewer(tmp_path):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1.autonomy import AutonomyService
    from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.run_store import TaskStore
    from reverse_agent.platform_v1 import artifact_handoff as artifacts

    store = TaskStore(tmp_path / "tasks.sqlite3")
    try:
        control = PlatformControlStore(store)
        autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
        now = datetime.now(timezone.utc)
        window = autonomy.activate({
            "policy_id": "review-role-1937", "policy_revision": 1, "owner_identity": "owner",
            "starts_at": (now - timedelta(seconds=5)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(),
            "repositories": ["o/r"], "capabilities": ["execute_task", "validate_task"],
            "max_concurrent_tasks": 2, "max_tasks": 10, "max_retries": 5,
            "confirmation": "ACTIVATE",
        })
        pool = [
            candidate("rev-a", "opus", "free"),
            candidate("rev-b", "deepseek-v4-pro", "free"),
            candidate("rev-c", "kimi-k3", "subscription"),
        ]

        def resolver(plan_task, *, goal=None, failed_binding="", failed_tier=0, avoid_bindings=(), stall_tier=0, **kw):  # noqa: ARG001
            if not artifacts._review_identity(plan_task.kind, getattr(plan_task, "agent_role", "")):
                return {"executor_kind": "opencode", "binding_ref": "coder-1", "model_id": "glm-5.3", "tier": 4, "reason": "fixture"}
            failed_model = next((c["model_id"] for c in pool if c["binding_id"] == failed_binding), "")
            return choose(pool, difficulty=4, kind="review", author_models=("glm-5.3",),
                          failed_model=failed_model, failed_tier=failed_tier,
                          avoid_bindings=avoid_bindings, stall_tier=stall_tier)

        goals = GoalService(store=store, control_store=control, task_resolver=resolver)
        goal = goals.create({"objective": "Reviewer role avoidance", "idempotency_key": "rev-role-1937",
                             "repository": "o/r", "executor_kind": "opencode", "orchestration_mode": "agent_team"})
        control.save_goal_plan(goal.id, expected_revision=1, spec_markdown="Spec", plan_markdown="Plan",
                               acceptance_criteria=["ok"], tasks=[
                                   {"id": "impl", "kind": "code", "title": "Implement", "instruction": "Edit", "difficulty": 4,
                                    "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
                                   {"id": "rev", "kind": "code", "agent_role": "reviewer", "title": "Review", "instruction": "Check",
                                    "difficulty": 4, "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"},
                                    "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
                               ])
        goals.approve(goal.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, goal.id))
        impl = store.create_task(title="impl", repository="o/r", executor_kind="opencode", binding_ref="coder-1")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(impl.id, st)
        store.append_usage_observation(impl.id, observation_id="obs-impl", execution_id=impl.execution_id,
            role="executor", model_id="glm-5.3", provider_id="local", source_kind="assistant_message", source_id="s1", status="UNKNOWN")
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="impl", task_id=impl.id, dependencies=(), seq=0)

        rev1 = store.create_task(title="rev1", repository="o/r", executor_kind="opencode", binding_ref="rev-a")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev1.id, st)
        store._conn.execute("UPDATE tasks SET failure_classification = 'model_review_abandoned_no_reply' WHERE id = ?", (rev1.id,))
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="rev", task_id=rev1.id, dependencies=("impl",), seq=1)
        g_approved = control.get_goal(goal.id)
        store._bind_artifact_evidence(rev1.id, category=artifacts.CONTRACT_CATEGORY, label="approved_goal_artifact", document={
            "version": 2, "task_id": rev1.id, "repository": "o/r", "goal_id": goal.id, "goal_revision": 1,
            "goal_artifact_digest": g_approved.artifact_digest, "plan_task_id": "rev", "base_commit": "a" * 40,
            "artifact_input": {"plan_task_id": "impl"}, "export_required": False, "capability": "validate_task",
            "kind": "code", "agent_role": "reviewer", "validation_mode": "model_review",
        })
        store._conn.commit()
        created1 = goals.escalate_failed_tasks(goal.id)
        assert len(created1) == 1
        rev2_id = created1[0]["to_task_id"]
        assert store.get_task(rev2_id).binding_ref == "rev-b"

        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev2_id, st)
        store._conn.execute("UPDATE tasks SET failure_classification = 'model_review_invalid_output' WHERE id = ?", (rev2_id,))
        store._conn.commit()
        created2 = goals.escalate_failed_tasks(goal.id)
        assert len(created2) == 1
        assert store.get_task(created2[0]["to_task_id"]).binding_ref == "rev-c"
    finally:
        store._conn.close()


def test_host_router_wires_7d_stall_rate_even_after_later_success(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1.run_store import TaskStore

    host = fixture_host(monkeypatch, tmp_path)
    store = TaskStore(tmp_path / "tasks.sqlite3")
    host._task_store = store
    now_dt = datetime.now(timezone.utc)
    # Create 3 stalls + 3 successes (with a success newest!) on "cheap" within 7 days.
    for idx, (status, cls) in enumerate([
        ("READY_FOR_REVIEW", ""),
        ("READY_FOR_REVIEW", ""),
        ("FAILED", "server_stream_stalled"),
        ("FAILED", "executor_stalled"),
        ("FAILED", "server_stream_stalled"),
        ("READY_FOR_REVIEW", ""),
    ]):
        t = store.create_task(title=f"hist-{idx}", repository="owner/repo",
                              executor_kind="opencode", binding_ref="cheap")
        ts = (now_dt - timedelta(hours=6 - idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status = ?, failure_classification = ?, created_at = ?, updated_at = ?, failure_at = ? WHERE id = ?",
            (status, cls, ts, ts, ts if status == "FAILED" else "", t.id),
        )
    store._conn.commit()
    task = PlannedTask("T001", "t", "i", difficulty=2)
    result = host._resolve_task_model(task)
    assert result["binding_ref"] != "cheap"
    assert result["stall_rate_demoted"][0]["binding_id"] == "cheap"
    assert result["stall_rate_demoted"][0]["stall_rate"] == 0.5
    assert result["stall_rate_demoted"][0]["stall_attempts"] == 6


def test_native_process_start_failed_excluded_from_stall_rate_threshold():
    from reverse_agent.platform_v1.quota_guard import is_executed_attempt, stall_rate_stats

    now = 1_800_000_000.0
    for cls in ("codex_process_start_failed", "claude_code_process_start_failed"):
        assert is_executed_attempt({
            "status": "FAILED",
            "failure_classification": cls,
            "failure_detail": cls,
        }) is False
        # 3 stalls + 7 successes = 3/10 (0.30 -> high_stall=True).
        # Adding a failed native process start must NOT dilute to 3/11 (0.2727).
        history = (
            [{"status": "FAILED", "failure_classification": "executor_stalled", "at": now - 600 + i} for i in range(3)]
            + [{"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 500 + i} for i in range(7)]
            + [{"status": "FAILED", "failure_classification": cls, "failure_detail": cls, "at": now - 10}]
        )
        stats = stall_rate_stats(history, now=now, kind="code")
        assert stats["stalls"] == 3
        assert stats["attempts"] == 10
        assert stats["rate"] == 0.3
        assert stats["high_stall"] is True
        stalled = candidate("stalled-native", "m1", "subscription", executor="codex", liveness_attempts=history)
        clean = candidate("clean-native", "m2", "subscription", executor="codex",
                          liveness_attempts=[{"status": "READY_FOR_REVIEW", "at": now - 10}])
        res = select_model([stalled, clean], difficulty=2, kind="code", exploration_budget=0, allow_paid=True, now=now)
        assert res["binding_ref"] == "clean-native", cls


def test_native_review_launch_failure_marks_pre_prompt_while_post_launch_counts(tmp_path):
    from reverse_agent.platform_v1.claude_executor import ClaudeCodeExecutor
    from reverse_agent.platform_v1.codex_executor import CodexExecutor, CodexPreparedContext
    from reverse_agent.platform_v1.model_review import _redact_review_text
    from reverse_agent.platform_v1.quota_guard import is_executed_attempt, stall_rate_stats

    now = 1_800_000_000.0
    base_sha = "a" * 40
    wt = tmp_path / "task-rev-1"
    wt.mkdir()

    def _boom_popen(*args, **kwargs):  # noqa: ARG001
        raise FileNotFoundError("cli binary not found")

    for cls_type, kind, model in (
        (CodexExecutor, "codex", "gpt-5.4"),
        (ClaudeCodeExecutor, "claude_code", "claude-sonnet-4-6"),
    ):
        ex = cls_type(
            model_id=model,
            repo_dir=str(tmp_path),
            base_ref=base_sha,
            sandbox="read-only",
            process_factory=_boom_popen,
            readiness_probe=lambda _cli: "managed_login_ready",
            binding_resolution=SimpleNamespace(
                binding_ref=f"b-{kind}", executor_id=kind, provider_id=kind,
                model_id=model, auth_method="external_cli_session",
                external_session_status="available", relay_required=False,
            ),
        )
        ex._verify_workspace = lambda _w, _b: None
        prepared = CodexPreparedContext(wt, base_sha, "exec-task-rev-1", "cli.exe", kind)
        with pytest.raises(FileNotFoundError) as exc_info:
            ex.execute_review_prepared(prepared, store=None, task_id="task-rev-1", prompt="review")
        assert getattr(exc_info.value, "pre_prompt", False) is True

    # Setup failure in ClaudeCodeExecutor._gateway_env() before launch also marks pre_prompt=True.
    gw_ex = ClaudeCodeExecutor(
        model_id="claude-sonnet-4-6",
        repo_dir=str(tmp_path),
        base_ref=base_sha,
        sandbox="read-only",
        process_factory=_boom_popen,
        readiness_probe=lambda _cli: "managed_login_ready",
        binding_resolution=SimpleNamespace(
            binding_ref="b-claude-gw", executor_id="claude_code", provider_id="claude_code",
            model_id="claude-sonnet-4-6", auth_method="none",
            gateway_mode=True, base_url="http://127.0.0.1:4000", relay_required=False,
        ),
    )
    gw_ex._gateway_env = lambda: (_ for _ in ()).throw(RuntimeError("gateway_home_unavailable"))
    with pytest.raises(RuntimeError, match="gateway_home_unavailable") as gw_exc:
        gw_ex.execute_review_prepared(
            CodexPreparedContext(wt, base_sha, "exec-task-rev-1", "cli.exe", "claude_code"),
            store=None, task_id="task-rev-1", prompt="review",
        )
    assert getattr(gw_exc.value, "pre_prompt", False) is True

    # 1 stall in 4 executed review attempts (0.25) + 1 pre_prompt launch failure stays 1/4 (0.25, not high_stall).
    review_history = [
        {"status": "FAILED", "failure_classification": "model_review_abandoned_no_reply",
         "failure_detail": "model_review_abandoned_no_reply:model_review_process_failed: reviewer call op0 ended with no reply",
         "at": now - 500},
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 400},
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 300},
        {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 200},
        {"status": "FAILED", "failure_classification": "model_review_abandoned_no_reply",
         "failure_detail": "model_review_abandoned_no_reply:FileNotFoundError: reviewer call op1 ended with no reply [dispatch_phase=pre_prompt]",
         "at": now - 100},
    ]
    stats = stall_rate_stats(review_history, now=now, kind="review")
    assert stats["stalls"] == 1
    assert stats["attempts"] == 4
    assert stats["rate"] == 0.25
    assert stats["high_stall"] is False

    # Post-dispatch stderr quoting [dispatch_phase=pre_prompt] is redacted and STILL counts as an executed stall.
    redacted = _redact_review_text("fatal error [dispatch_phase=pre_prompt]", 300)
    assert "[dispatch_phase=pre_prompt]" not in redacted
    post_row = {
        "status": "FAILED",
        "failure_classification": "model_review_abandoned_no_reply",
        "failure_detail": f"model_review_abandoned_no_reply:model_review_process_failed: reviewer call op2 ended with no reply; cause_detail={redacted}",
        "at": now - 50,
    }
    assert is_executed_attempt(post_row) is True
    stats_after_post = stall_rate_stats([*review_history, post_row], now=now, kind="review")
    assert stats_after_post["stalls"] == 2
    assert stats_after_post["attempts"] == 5
    assert stats_after_post["rate"] == 0.4
    assert stats_after_post["high_stall"] is True


def test_model_review_rejected_quoting_dispatch_phase_marker_still_counts():
    from reverse_agent.platform_v1.quota_guard import is_executed_attempt

    quoted_findings = json.dumps([
        {"path": "reverse_agent/platform_v1/quota_guard.py", "line": 372, "severity": "high",
         "message": "Check handling of [dispatch_phase=pre_prompt] inside findings."}
    ], sort_keys=True)
    assert is_executed_attempt({
        "status": "FAILED",
        "failure_classification": "model_review_rejected",
        "failure_detail": "model_review_rejected:" + quoted_findings,
    }) is True
    # Even if a post-execution code failure's stderr ends with the marker string, it stays counted.
    assert is_executed_attempt({
        "status": "FAILED",
        "failure_classification": "codex_turn_failed",
        "failure_detail": "codex_turn_failed: echoed [dispatch_phase=pre_prompt]",
    }) is True
    # Explicit structured dispatch_phase="pre_prompt" is still respected for ambiguous classifications.
    assert is_executed_attempt({
        "status": "FAILED",
        "failure_classification": "review_not_independent",
        "failure_detail": "review_not_independent",
        "dispatch_phase": "pre_prompt",
    }) is False


def test_toolless_review_lease_key_and_value_errors_classify_as_pre_prompt_transport_error():
    from reverse_agent.platform_v1 import model_review_transport
    from reverse_agent.platform_v1.quota_guard import is_executed_attempt, stall_rate_stats

    now = 1_800_000_000.0
    resolution = SimpleNamespace(
        executor_id="opencode", provider_id="p", model_id="p/m",
        auth_method="api_key", relay_required=True, native_endpoint="/chat/completions",
        base_url="https://api.example.com/v1",
    )
    for exc_obj in (KeyError("missing_binding"), ValueError("vault_unavailable")):
        with pytest.raises(TaskStoreError) as exc_info:
            model_review_transport.review(
                "prompt", resolution,
                lambda _r, _e=exc_obj: (_ for _ in ()).throw(_e),
            )
        assert str(exc_info.value) == "transport_error"
        assert getattr(exc_info.value, "pre_prompt", False) is True
        persisted = {
            "status": "FAILED",
            "failure_classification": "transport_error",
            "failure_detail": "transport_error [dispatch_phase=pre_prompt]",
            "at": now - 10,
        }
        assert is_executed_attempt(persisted) is False
        history = [
            {"status": "FAILED", "failure_classification": "model_review_abandoned_no_reply",
             "failure_detail": "model_review_abandoned_no_reply:timeout: no reply", "at": now - 400},
            {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 300},
            {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 200},
            {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 100},
            persisted,
        ]
        stats = stall_rate_stats(history, now=now, kind="review")
        assert stats["stalls"] == 1 and stats["attempts"] == 4 and stats["high_stall"] is False


def test_blocked_native_reviewer_executor_stalled_counts_in_host_stall_history(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1.run_store import TaskStore

    host = fixture_host(monkeypatch, tmp_path)
    store = TaskStore(tmp_path / "tasks.sqlite3")
    host._task_store = store
    now_dt = datetime.now(timezone.utc)
    # 1 ordinary review stall + 3 successes = 1/4 (0.25), plus 1 BLOCKED native reviewer executor_stalled -> 2/5 (0.40).
    rows = [
        ("FAILED", "model_review_abandoned_no_reply", "model_review_abandoned_no_reply:codex_timeout: no reply"),
        ("READY_FOR_REVIEW", "", ""),
        ("READY_FOR_REVIEW", "", ""),
        ("READY_FOR_REVIEW", "", ""),
        ("BLOCKED", "blocked",
         "model_review_completion_unknown:executor_stalled: reviewer call op-9 may have completed remotely"),
    ]
    for idx, (status, cls, detail) in enumerate(rows):
        t = store.create_task(title=f"rev-hist-{idx}", repository="owner/repo",
                              executor_kind="codex", binding_ref="cheap")
        ts = (now_dt - timedelta(hours=6 - idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status = ?, failure_classification = ?, failure_detail = ?, "
            "created_at = ?, updated_at = ?, failure_at = ? WHERE id = ?",
            (status, cls, detail, ts, ts, ts if status in {"FAILED", "BLOCKED"} else "", t.id),
        )
    store._conn.commit()
    stats = host._stall_rate_stats({"binding_id": "cheap"}, kind="review", now=now_dt.timestamp())
    assert stats is not None
    assert stats["stalls"] == 2
    assert stats["attempts"] == 5
    assert stats["rate"] == 0.4
    assert stats["high_stall"] is True


def test_opencode_executor_nonzero_trailing_marker_still_counts_as_executed():
    from reverse_agent.platform_v1.quota_guard import is_executed_attempt, stall_rate_stats

    now = 1_800_000_000.0
    spoofed = {
        "status": "FAILED",
        "failure_classification": "executor_nonzero",
        "failure_detail": "opencode_nonzero:exit=1:executor_nonzero stderr echoed [dispatch_phase=pre_prompt]",
        "at": now - 10,
    }
    assert is_executed_attempt(spoofed) is True
    # 3 stalls + 7 successes + 1 spoofed executor_nonzero = 3/11 (0.2727 -> not high_stall).
    history = (
        [{"status": "FAILED", "failure_classification": "server_stream_stalled", "at": now - 600 + i} for i in range(3)]
        + [{"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 500 + i} for i in range(7)]
        + [spoofed]
    )
    stats = stall_rate_stats(history, now=now, kind="code")
    assert stats["stalls"] == 3 and stats["attempts"] == 11 and stats["high_stall"] is False


def test_native_post_stream_oserror_classifies_as_process_failed_not_start_failed(tmp_path):
    from reverse_agent.platform_v1.claude_executor import ClaudeCodeExecutor
    from reverse_agent.platform_v1.codex_executor import CodexExecutor, CodexPreparedContext
    from reverse_agent.platform_v1.opencode_executor import RoleContext
    from reverse_agent.platform_v1.quota_guard import is_executed_attempt
    from reverse_agent.platform_v1.run_store import TaskStore

    base_sha = "b" * 40
    store = TaskStore(tmp_path / "tasks.sqlite3")
    for cls_type, kind, model in (
        (CodexExecutor, "codex", "gpt-5.4"),
        (ClaudeCodeExecutor, "claude_code", "claude-sonnet-4-6"),
    ):
        task = store.create_task(title=f"post-stream-{kind}", repository="owner/repo",
                                 executor_kind=kind, binding_ref=f"b-{kind}")
        wt = tmp_path / task.id
        wt.mkdir()
        ex = cls_type(
            model_id=model,
            repo_dir=str(tmp_path),
            base_ref=base_sha,
            sandbox="workspace-write",
            readiness_probe=lambda _cli: "managed_login_ready",
            binding_resolution=SimpleNamespace(
                binding_ref=f"b-{kind}", executor_id=kind, provider_id=kind,
                model_id=model, auth_method="external_cli_session",
                external_session_status="available", relay_required=False,
            ),
        )
        calls = {"n": 0}
        def _verify(_w, _b, _calls=calls):
            _calls["n"] += 1
            if _calls["n"] >= 2:
                raise OSError("post-stream git verification I/O error")
        ex._verify_workspace = _verify
        fake_turn = SimpleNamespace(
            failed=False, failure_classification="", failure_detail="",
            failure_reset_at=None, tool_launch_failed=False, terminal_pool_no_match=False,
            thread_id="t1", models=[model], usage=None, final_text="ok",
            rate_limits=None, reported_cost_usd=None,
        )
        ex._parser = lambda _cb, _t=fake_turn: SimpleNamespace(turn=_t, finish=lambda: _t)
        ex._stream = lambda _prep, _prompt, _parser, **kw: 0
        prepared = CodexPreparedContext(wt, base_sha, f"exec-{task.id}", "cli.exe", kind)
        res = ex.execute_role_prepared(
            prepared, store, role_context=RoleContext("executor", task.id, wt),
        )
        assert res.success is False
        assert res.process_exit_code == 0
        assert res.failure_classification == f"{kind}_process_failed"
        assert is_executed_attempt({
            "status": "FAILED",
            "failure_classification": res.failure_classification,
            "failure_detail": res.error,
        }) is True


def test_binding_resolution_and_lease_refusals_through_execute_review_preserve_stall_rate(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch
    from reverse_agent.platform_v1 import model_review, model_review_transport
    from reverse_agent.platform_v1.binding_resolver import BindingResolutionError
    from reverse_agent.platform_v1.run_store import TaskStore

    host = fixture_host(monkeypatch, tmp_path)
    store = TaskStore(tmp_path / "tasks.sqlite3")
    host._task_store = store
    now_dt = datetime.now(timezone.utc)

    # 3 stalls + 7 successes = 3/10 (0.30 -> high_stall=True) on "cheap".
    base_rows = (
        [("FAILED", "model_review_abandoned_no_reply", "model_review_abandoned_no_reply:timeout: no reply")] * 3
        + [("READY_FOR_REVIEW", "", "")] * 7
    )
    for idx, (st, cls, det) in enumerate(base_rows):
        t = store.create_task(title=f"seed-{idx}", repository="owner/repo",
                              executor_kind="opencode", binding_ref="cheap")
        ts = (now_dt - timedelta(hours=12 - idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status=?, failure_classification=?, failure_detail=?, "
            "created_at=?, updated_at=?, failure_at=? WHERE id=?",
            (st, cls, det, ts, ts, ts if st == "FAILED" else "", t.id),
        )
    store._conn.commit()

    def _run_review_with_error(exc_obj, *, in_lease: bool = False):
        task = store.create_task(title="rev-probe", repository="owner/repo",
                                 executor_kind="opencode", binding_ref="cheap")
        lease = store._acquire_durable_lease(
            task_id=task.id, execution_id=task.execution_id, lease_owner="test-owner",
        )
        res_obj = SimpleNamespace(
            binding_ref="cheap", connection_id="c1", executor_id="opencode",
            provider_id="p", model_id="p/reviewer-model", auth_method="api_key",
            relay_required=True, native_endpoint="/chat/completions",
            base_url="https://api.example.com/v1",
        )
        binding = {
            "goal_id": "g1", "plan_task_id": "T2", "base_commit": "a" * 40,
            "producer": {"task_id": task.id, "commit": "b" * 40, "tree": "c" * 40},
        }
        planned = SimpleNamespace(instruction="review", validation_checks=())
        goal = SimpleNamespace(objective="obj", spec_markdown="spec")
        service = SimpleNamespace(
            store=store,
            lease_provider=lambda _r: (_ for _ in ()).throw(exc_obj),
            _build_executor_kwargs=(
                (lambda _t: {"binding_resolution": res_obj})
                if in_lease else (lambda _t: (_ for _ in ()).throw(exc_obj))
            ),
            _trusted_authority_sha=lambda: "a" * 40,
            _trusted_planning_sha=lambda: "a" * 40,
        )
        ws = tmp_path / f"ws-{task.id}"
        ws.mkdir()
        ws_id = {"head": "b" * 40, "tree": "c" * 40, "status": "", "diff": ""}
        with patch.object(model_review.artifacts, "bind_consumer_input", return_value=binding), \
             patch.object(model_review.artifacts, "model_review_input", return_value=binding), \
             patch.object(model_review, "review_authors", return_value=(goal, planned, ("author/m",))), \
             patch.object(model_review_transport, "validate_connection", return_value=None), \
             patch.object(model_review, "prepare_artifact", return_value=ws), \
             patch.object(model_review, "workspace_identity", return_value=ws_id), \
             patch.object(model_review, "exact_diff", return_value="diff"), \
             patch.object(model_review, "_base_agents_context", return_value=""), \
             patch.object(model_review_transport, "urlopen_direct", side_effect=AssertionError("no http")):
            model_review.execute_review(service, task.id, str(tmp_path), lease)
        return store.get_task(task.id)

    # 1. Pre-dispatch BindingResolutionError: magpie_unreachable and QUOTA_WAIT:quota_capacity
    for err in (BindingResolutionError("magpie_unreachable"), BindingResolutionError("QUOTA_WAIT:quota_capacity")):
        row = _run_review_with_error(err, in_lease=False)
        assert row.status == "FAILED"
        assert "[dispatch_phase=pre_prompt]" in row.failure_detail
        stats = host._stall_rate_stats({"binding_id": "cheap"}, kind="review", now=datetime.now(timezone.utc).timestamp())
        assert stats is not None and stats["stalls"] == 3 and stats["attempts"] == 10 and stats["high_stall"] is True

    # 2. Pre-dispatch lease KeyError / ValueError through real execute_review persists
    #    model_review_abandoned_no_reply:transport_error ... [dispatch_phase=pre_prompt] and keeps 3/10.
    for lease_err in (KeyError("missing"), ValueError("vault_unavailable")):
        row = _run_review_with_error(lease_err, in_lease=True)
        assert row.status == "FAILED"
        assert row.failure_classification == "model_review_abandoned_no_reply"
        assert "transport_error" in row.failure_detail
        assert row.failure_detail.rstrip().endswith(" [dispatch_phase=pre_prompt]")
        stats = host._stall_rate_stats({"binding_id": "cheap"}, kind="review", now=datetime.now(timezone.utc).timestamp())
        assert stats is not None and stats["stalls"] == 3 and stats["attempts"] == 10 and stats["high_stall"] is True


def test_pre_dispatch_artifact_admission_and_structured_phase_preserve_review_selection(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch
    from reverse_agent.platform_v1 import model_review, model_review_transport
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.run_store import TaskStore

    host = fixture_host(monkeypatch, tmp_path)
    store = TaskStore(tmp_path / "tasks.sqlite3")
    control = PlatformControlStore(store)
    host._task_store = store
    now_dt = datetime.now(timezone.utc)

    # Seed 3 stalls + 7 successes = 3/10 (0.30 -> high_stall=True) on "cheap".
    base_rows = (
        [("FAILED", "model_review_abandoned_no_reply", "model_review_abandoned_no_reply:timeout: no reply")] * 3
        + [("READY_FOR_REVIEW", "", "")] * 7
    )
    for idx, (st, cls, det) in enumerate(base_rows):
        t = store.create_task(title=f"art-seed-{idx}", repository="owner/repo",
                              executor_kind="opencode", binding_ref="cheap")
        ts = (now_dt - timedelta(hours=12 - idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status=?, failure_classification=?, failure_detail=?, "
            "created_at=?, updated_at=?, failure_at=? WHERE id=?",
            (st, cls, det, ts, ts, ts if st == "FAILED" else "", t.id),
        )
    store._conn.commit()

    # Build a real goal with a READY_FOR_REVIEW producer that lacks verified functional evidence,
    # then run real model_review.execute_review -> real bind_consumer_input -> artifact_producer_not_verified.
    from reverse_agent.platform_v1 import artifact_handoff, functional_validation

    goal = control.create_goal(title="g", objective="obj", repository="owner/repo",
                               executor_kind="opencode", binding_ref="cheap",
                               idempotency_key="art-test-1")
    checks = ({"profile_id": "python_pytest", "working_directory": "."},)
    planned_goal = control.save_goal_plan(
        goal.id, expected_revision=1, spec_markdown="spec", plan_markdown="plan",
        acceptance_criteria=["ok"],
        tasks=[
            {"id": "T1", "title": "prod", "instruction": "impl", "kind": "implementation",
             "agent_role": "executor", "capability": "execute_task",
             "validation_checks": list(checks)},
            {"id": "T2", "title": "rev", "instruction": "review", "kind": "review",
             "agent_role": "reviewer", "capability": "validate_task",
             "dependencies": ["T1"], "artifact_input": {"plan_task_id": "T1"},
             "validation_checks": list(checks)},
        ],
    )
    approved_goal = control.approve_goal(goal.id, expected_revision=planned_goal.revision)
    prod = store.create_task(title="prod", repository="owner/repo", executor_kind="opencode", binding_ref="producer-b")
    for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
        store.transition_to(prod.id, st)
    rev = store.create_task(title="rev", repository="owner/repo", executor_kind="opencode", binding_ref="cheap")
    control.link_goal_task(goal.id, goal_revision=approved_goal.revision, plan_task_id="T1", task_id=prod.id, dependencies=(), seq=0)
    control.link_goal_task(goal.id, goal_revision=approved_goal.revision, plan_task_id="T2", task_id=rev.id, dependencies=("T1",), seq=1)
    prod_plan = SimpleNamespace(
        id="T1", kind="implementation", agent_role="executor", capability="execute_task",
        artifact_input=None, validation_checks=checks, allowed_paths=(),
    )
    artifact_handoff.freeze_handoff_contract(
        store, prod, goal=approved_goal, plan_task=prod_plan, base_commit="a" * 40,
    )
    functional_validation.freeze_contract(
        store, prod, goal=approved_goal, plan_task=prod_plan, base_commit="a" * 40,
    )
    rev_plan = SimpleNamespace(
        id="T2", kind="review", agent_role="reviewer", capability="validate_task",
        artifact_input={"plan_task_id": "T1"}, validation_checks=checks, allowed_paths=(),
    )
    artifact_handoff.freeze_handoff_contract(
        store, rev, goal=approved_goal, plan_task=rev_plan, base_commit="a" * 40,
    )
    functional_validation.freeze_contract(
        store, rev, goal=approved_goal, plan_task=rev_plan, base_commit="a" * 40,
    )

    lease = store._acquire_durable_lease(
        task_id=rev.id, execution_id=rev.execution_id, lease_owner="test-owner",
    )
    service = SimpleNamespace(
        store=store,
        lease_provider=lambda _r: (_ for _ in ()).throw(AssertionError("no lease")),
        _build_executor_kwargs=lambda _t: (_ for _ in ()).throw(AssertionError("no executor build")),
    )
    with patch.object(model_review_transport, "urlopen_direct", side_effect=AssertionError("no http")):
        model_review.execute_review(service, rev.id, str(tmp_path), lease)

    persisted = store.get_task(rev.id)
    assert persisted.status == "FAILED"
    assert persisted.failure_classification == "artifact_producer_not_verified"
    events = store.get_events(rev.id)
    assert any(ev.metadata.get("dispatch_phase") == "pre_prompt" for ev in events)

    # Also verify an unlisted custom pre-dispatch TaskStoreError stays excluded via structured task_events metadata.
    rev2 = store.create_task(title="rev-custom", repository="owner/repo", executor_kind="opencode", binding_ref="cheap")
    lease2 = store._acquire_durable_lease(
        task_id=rev2.id, execution_id=rev2.execution_id, lease_owner="test-owner",
    )
    with patch.object(model_review.artifacts, "bind_consumer_input",
                      side_effect=TaskStoreError("unlisted_custom_pre_dispatch_gate")):
        model_review.execute_review(service, rev2.id, str(tmp_path), lease2)
    assert store.get_task(rev2.id).failure_classification == "unlisted_custom_pre_dispatch_gate"
    assert any(ev.metadata.get("dispatch_phase") == "pre_prompt" for ev in store.get_events(rev2.id))

    now_ts = datetime.now(timezone.utc).timestamp()
    stats = host._stall_rate_stats({"binding_id": "cheap"}, kind="review", now=now_ts)
    assert stats is not None
    assert stats["stalls"] == 3
    assert stats["attempts"] == 10
    assert stats["rate"] == 0.3
    assert stats["high_stall"] is True

    # Confirm review routing still selects the clean reviewer over the stalled cheaper reviewer in both orders.
    stalled_cand = {
        **candidate("cheap", "m1", "free", executor="opencode"),
        "stall_stats": stats,
        "account_ref": "acct-a",
    }
    clean_cand = {
        **candidate("clean", "m2", "subscription", executor="opencode"),
        "stall_stats": {"stalls": 0, "attempts": 6, "rate": 0.0, "high_stall": False, "median_stall_seconds": None},
        "account_ref": "acct-b",
    }
    for ordered in ([stalled_cand, clean_cand], [clean_cand, stalled_cand]):
        chosen = select_model(
            ordered, difficulty=2, kind="review", author_models=("author/m",),
            exploration_budget=0, allow_paid=True, now=now_ts,
        )
        assert chosen["binding_ref"] == "clean"


def test_post_prompt_workspace_unverifiable_counts_as_executed_attempt(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch
    from reverse_agent.platform_v1 import model_review, model_review_transport
    from reverse_agent.platform_v1.quota_guard import is_executed_attempt
    from reverse_agent.platform_v1.run_store import TaskStore

    host = fixture_host(monkeypatch, tmp_path)
    store = TaskStore(tmp_path / "tasks.sqlite3")
    host._task_store = store
    now_dt = datetime.now(timezone.utc)

    # Seed 3 stalls + 7 successes = 3/10 (0.30 -> high_stall=True) on "cheap".
    base_rows = (
        [("FAILED", "model_review_abandoned_no_reply", "model_review_abandoned_no_reply:timeout: no reply")] * 3
        + [("READY_FOR_REVIEW", "", "")] * 7
    )
    for idx, (st, cls, det) in enumerate(base_rows):
        t = store.create_task(title=f"post-ws-{idx}", repository="owner/repo",
                              executor_kind="opencode", binding_ref="cheap")
        ts = (now_dt - timedelta(hours=12 - idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status=?, failure_classification=?, failure_detail=?, "
            "created_at=?, updated_at=?, failure_at=? WHERE id=?",
            (st, cls, det, ts, ts, ts if st == "FAILED" else "", t.id),
        )
    store._conn.commit()

    task = store.create_task(title="rev-post-ws", repository="owner/repo",
                             executor_kind="opencode", binding_ref="cheap")
    lease = store._acquire_durable_lease(
        task_id=task.id, execution_id=task.execution_id, lease_owner="test-owner",
    )
    res_obj = SimpleNamespace(
        binding_ref="cheap", connection_id="c1", executor_id="opencode",
        provider_id="p", model_id="p/reviewer-model", auth_method="api_key",
        relay_required=True, native_endpoint="/chat/completions",
        base_url="https://api.example.com/v1",
    )
    binding = {
        "goal_id": "g1", "plan_task_id": "T2", "base_commit": "a" * 40,
        "producer": {"task_id": task.id, "commit": "b" * 40, "tree": "c" * 40},
    }
    planned = SimpleNamespace(instruction="review", validation_checks=())
    goal = SimpleNamespace(objective="obj", spec_markdown="spec")
    service = SimpleNamespace(
        store=store,
        lease_provider=lambda _r: None,
        _build_executor_kwargs=lambda _t: {"binding_resolution": res_obj},
        _trusted_authority_sha=lambda: "a" * 40,
        _trusted_planning_sha=lambda: "a" * 40,
    )
    ws = tmp_path / f"ws-{task.id}"
    ws.mkdir()
    ws_id = {"head": "b" * 40, "tree": "c" * 40, "status": "", "diff": ""}
    ws_calls = {"n": 0}

    def _ws_identity(_root):
        ws_calls["n"] += 1
        if ws_calls["n"] == 1:
            return ws_id
        raise TaskStoreError("model_review_workspace_unverifiable")

    reply = {
        "response": json.dumps({"verdict": "ACCEPT", "findings": []}),
        "actual_models": ["p/reviewer-model"],
        "request_id": "req-post-ws-1",
        "usage": {
            "input_units": 100, "output_units": 10,
            "reasoning_units": 0, "cache_read_units": 0, "cache_write_units": 0,
        },
        "quota_observations": [],
    }
    with patch.object(model_review.artifacts, "bind_consumer_input", return_value=binding), \
         patch.object(model_review.artifacts, "model_review_input", return_value=binding), \
         patch.object(model_review, "review_authors", return_value=(goal, planned, ("author/m",))), \
         patch.object(model_review_transport, "validate_connection", return_value=None), \
         patch.object(model_review, "prepare_artifact", return_value=ws), \
         patch.object(model_review, "workspace_identity", side_effect=_ws_identity), \
         patch.object(model_review, "exact_diff", return_value="diff"), \
         patch.object(model_review, "_base_agents_context", return_value=""), \
         patch.object(model_review_transport, "review", return_value=dict(reply)):
        model_review.execute_review(service, task.id, str(tmp_path), lease)

    persisted = store.get_task(task.id)
    assert persisted.status == "FAILED"
    assert persisted.failure_classification == "model_review_workspace_unverifiable"
    assert any(ev.metadata.get("dispatch_phase") == "post_prompt" for ev in store.get_events(task.id))

    now_ts = datetime.now(timezone.utc).timestamp()
    stats = host._stall_rate_stats({"binding_id": "cheap"}, kind="review", now=now_ts)
    assert stats is not None and stats["stalls"] == 3 and stats["attempts"] == 11 and stats["high_stall"] is False

    stalled_cand = {**candidate("cheap", "m1", "free", executor="opencode"), "stall_stats": stats, "account_ref": "acct-a"}
    clean_cand = {
        **candidate("clean", "m2", "subscription", executor="opencode"),
        "stall_stats": {"stalls": 0, "attempts": 6, "rate": 0.0, "high_stall": False, "median_stall_seconds": None},
        "account_ref": "acct-b",
    }
    for ordered in ([stalled_cand, clean_cand], [clean_cand, stalled_cand]):
        chosen = select_model(
            ordered, difficulty=2, kind="review", author_models=("author/m",),
            exploration_budget=0, allow_paid=True, now=now_ts,
        )
        assert chosen["binding_ref"] == "cheap"

    # Quota/unavailable refusals remain excluded even with post_prompt metadata.
    for cls in ("api_error_429", "quota_exhausted", "MODEL_UNAVAILABLE:review_http_404"):
        assert is_executed_attempt({
            "status": "FAILED", "failure_classification": cls, "dispatch_phase": "post_prompt",
        }) is False


def test_sandbox_1326_retry_exhaustion_preserves_pre_prompt_while_post_session_counts(monkeypatch, tmp_path):
    import io
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch
    from reverse_agent.platform_v1 import codex_executor, model_review
    from reverse_agent.platform_v1.codex_executor import CodexExecutor, CodexPreparedContext
    from reverse_agent.platform_v1.run_store import TaskStore

    monkeypatch.setattr("reverse_agent.platform_v1.functional_validation._terminate", lambda proc, job: None)
    monkeypatch.setattr("reverse_agent.platform_v1.codex_executor._new_job", lambda: None)
    monkeypatch.setattr("reverse_agent.platform_v1.codex_executor._SANDBOX_1326_BACKOFF_SECONDS", (0.0, 0.0))

    class _FakeProc:
        def __init__(self, rc, stdout=b"", stderr=b""):
            self._rc = rc
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO(stdout)
            self.stderr = io.BytesIO(stderr)
            self.pid = 4321
        def poll(self):
            return self._rc
        def wait(self, timeout=None):  # noqa: ARG002
            return self._rc
        def kill(self):
            pass

    base_sha = "a" * 40
    host = fixture_host(monkeypatch, tmp_path)
    store = TaskStore(tmp_path / "tasks.sqlite3")
    host._task_store = store
    now_dt = datetime.now(timezone.utc)

    # Seed 1 stall + 3 successes = 1/4 (0.25 -> high_stall=False) on "cheap".
    seed_rows = [
        ("FAILED", "model_review_abandoned_no_reply", "model_review_abandoned_no_reply:codex_timeout: no reply"),
        ("READY_FOR_REVIEW", "", ""),
        ("READY_FOR_REVIEW", "", ""),
        ("READY_FOR_REVIEW", "", ""),
    ]
    for idx, (st, cls, det) in enumerate(seed_rows):
        t = store.create_task(title=f"s1326-{idx}", repository="owner/repo",
                              executor_kind="codex", binding_ref="cheap")
        ts = (now_dt - timedelta(hours=8 - idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status=?, failure_classification=?, failure_detail=?, "
            "created_at=?, updated_at=?, failure_at=? WHERE id=?",
            (st, cls, det, ts, ts, ts if st == "FAILED" else "", t.id),
        )
    store._conn.commit()

    def _run_native_review(stdout_seq):
        if isinstance(stdout_seq, bytes):
            stdout_seq = [stdout_seq]
        idx_box = {"i": 0, "calls": 0}

        def _factory(*a, **kw):  # noqa: ARG001
            idx_box["calls"] += 1
            out = stdout_seq[min(idx_box["i"], len(stdout_seq) - 1)]
            idx_box["i"] += 1
            return _FakeProc(1, stdout=out, stderr=b"CreateProcessWithLogonW failed: os error 1326\n")

        task = store.create_task(title="rev-1326", repository="owner/repo",
                                 executor_kind="codex", binding_ref="cheap")
        ws = tmp_path / task.id
        ws.mkdir()
        lease = store._acquire_durable_lease(
            task_id=task.id, execution_id=task.execution_id, lease_owner="test-owner",
        )
        res_obj = SimpleNamespace(
            binding_ref="cheap", connection_id="c1", executor_id="codex",
            provider_id="openai", model_id="gpt-5.4", auth_method="external_cli_session",
            external_session_status="available", relay_required=False,
        )
        ex = CodexExecutor(
            model_id="gpt-5.4", repo_dir=str(tmp_path), base_ref=base_sha,
            sandbox="read-only",
            process_factory=_factory,
            readiness_probe=lambda _cli: "managed_login_ready",
            binding_resolution=res_obj,
        )
        ex._verify_workspace = lambda _w, _b: None
        ex.prepare_worktree_once = lambda tid, _root: CodexPreparedContext(ws, base_sha, f"exec-{tid}", "codex", "codex")
        binding = {
            "goal_id": "g1", "plan_task_id": "T2", "base_commit": base_sha,
            "producer": {"task_id": task.id, "commit": base_sha, "tree": "c" * 40},
        }
        planned = SimpleNamespace(instruction="review", validation_checks=())
        goal = SimpleNamespace(objective="obj", spec_markdown="spec")
        service = SimpleNamespace(
            store=store,
            router=SimpleNamespace(create_executor=lambda **kw: ex),
            _build_executor_kwargs=lambda _t: {"binding_resolution": res_obj},
            _trusted_authority_sha=lambda: base_sha,
            _trusted_planning_sha=lambda: base_sha,
        )
        ws_id = {"head": base_sha, "tree": "c" * 40, "status": "", "diff": ""}
        with patch.object(model_review.artifacts, "bind_consumer_input", return_value=binding), \
             patch.object(model_review.artifacts, "model_review_input", return_value=binding), \
             patch.object(model_review, "review_authors", return_value=(goal, planned, ("claude-sonnet-4-6",))), \
             patch.object(model_review, "workspace_identity", return_value=ws_id), \
             patch.object(model_review, "exact_diff", return_value="diff"), \
             patch.object(model_review, "_base_agents_context", return_value=""):
            model_review.execute_review(service, task.id, str(tmp_path), lease)
        return store.get_task(task.id), idx_box["calls"]

    # 1. Exhausted pre-session 1326 retries (zero stdout events) -> pre_prompt, rate stays 1/4 (0.25).
    pre_row, pre_calls = _run_native_review(b"")
    assert pre_calls == 3
    assert pre_row.status == "FAILED"
    assert pre_row.failure_classification == "model_review_abandoned_no_reply"
    assert "codex_process_start_failed" in pre_row.failure_detail
    assert any(ev.metadata.get("dispatch_phase") == "pre_prompt" for ev in store.get_events(pre_row.id))
    now_ts = datetime.now(timezone.utc).timestamp()
    stats_pre = host._stall_rate_stats({"binding_id": "cheap"}, kind="review", now=now_ts)
    assert stats_pre is not None and stats_pre["stalls"] == 1 and stats_pre["attempts"] == 4 and stats_pre["high_stall"] is False

    # 2. Unterminated thread.started frame (no trailing newline) on 1st attempt must NOT retry and persists post_prompt.
    unterminated = json.dumps({"type": "thread.started", "thread_id": "thr-unterm-1"}).encode()
    u1_row, u1_calls = _run_native_review([unterminated])
    assert u1_calls == 1
    assert u1_row.status == "FAILED"
    assert any(ev.metadata.get("dispatch_phase") == "post_prompt" for ev in store.get_events(u1_row.id))
    stats_u1 = host._stall_rate_stats({"binding_id": "cheap"}, kind="review", now=datetime.now(timezone.utc).timestamp())
    assert stats_u1 is not None and stats_u1["stalls"] == 2 and stats_u1["attempts"] == 5 and stats_u1["high_stall"] is True

    # 3. Two empty 1326 launches followed by unterminated thread.started on the 3rd (final) attempt
    #    must persist post_prompt (not codex_process_start_failed) -> 3/6 (0.50, high_stall=True).
    unterminated_final = json.dumps({"type": "thread.started", "thread_id": "thr-unterm-3"}).encode()
    u3_row, u3_calls = _run_native_review([b"", b"", unterminated_final])
    assert u3_calls == 3
    assert u3_row.status == "FAILED"
    assert "codex_process_start_failed" not in u3_row.failure_detail
    assert any(ev.metadata.get("dispatch_phase") == "post_prompt" for ev in store.get_events(u3_row.id))
    stats_u3 = host._stall_rate_stats({"binding_id": "cheap"}, kind="review", now=datetime.now(timezone.utc).timestamp())
    assert stats_u3 is not None and stats_u3["stalls"] == 3 and stats_u3["attempts"] == 6 and stats_u3["high_stall"] is True

    # 4. ClaudeStreamJson thinking_tokens progress frame (increments progress_seq, not _events) on
    #    1st attempt (no retry) and 3rd/final attempt must BOTH persist post_prompt, not pre_prompt.
    from reverse_agent.platform_v1.claude_executor import ClaudeCodeExecutor

    def _run_claude_review(stdout_seq):
        idx_box = {"i": 0, "calls": 0}

        def _factory(*a, **kw):  # noqa: ARG001
            idx_box["calls"] += 1
            out = stdout_seq[min(idx_box["i"], len(stdout_seq) - 1)]
            idx_box["i"] += 1
            return _FakeProc(1, stdout=out, stderr=b"CreateProcessWithLogonW failed: os error 1326\n")

        task = store.create_task(title="rev-claude-1326", repository="owner/repo",
                                 executor_kind="claude_code", binding_ref="cheap")
        ws = tmp_path / task.id
        ws.mkdir()
        lease = store._acquire_durable_lease(
            task_id=task.id, execution_id=task.execution_id, lease_owner="test-owner",
        )
        res_obj = SimpleNamespace(
            binding_ref="cheap", connection_id="c1", executor_id="claude_code",
            provider_id="anthropic", model_id="claude-sonnet-4-6", auth_method="external_cli_session",
            external_session_status="available", relay_required=False,
        )
        ex = ClaudeCodeExecutor(
            model_id="claude-sonnet-4-6", repo_dir=str(tmp_path), base_ref=base_sha,
            sandbox="read-only",
            process_factory=_factory,
            readiness_probe=lambda _cli: "managed_login_ready",
            binding_resolution=res_obj,
        )
        ex._verify_workspace = lambda _w, _b: None
        ex.prepare_worktree_once = lambda tid, _root: CodexPreparedContext(ws, base_sha, f"exec-{tid}", "claude", "claude_code")
        binding = {
            "goal_id": "g1", "plan_task_id": "T2", "base_commit": base_sha,
            "producer": {"task_id": task.id, "commit": base_sha, "tree": "c" * 40},
        }
        planned = SimpleNamespace(instruction="review", validation_checks=())
        goal = SimpleNamespace(objective="obj", spec_markdown="spec")
        service = SimpleNamespace(
            store=store,
            router=SimpleNamespace(create_executor=lambda **kw: ex),
            _build_executor_kwargs=lambda _t: {"binding_resolution": res_obj},
            _trusted_authority_sha=lambda: base_sha,
            _trusted_planning_sha=lambda: base_sha,
        )
        ws_id = {"head": base_sha, "tree": "c" * 40, "status": "", "diff": ""}
        with patch.object(model_review.artifacts, "bind_consumer_input", return_value=binding), \
             patch.object(model_review.artifacts, "model_review_input", return_value=binding), \
             patch.object(model_review, "review_authors", return_value=(goal, planned, ("gpt-5.4",))), \
             patch.object(model_review, "workspace_identity", return_value=ws_id), \
             patch.object(model_review, "exact_diff", return_value="diff"), \
             patch.object(model_review, "_base_agents_context", return_value=""):
            model_review.execute_review(service, task.id, str(tmp_path), lease)
        return store.get_task(task.id), idx_box["calls"]

    thinking = json.dumps({"type": "system", "subtype": "thinking_tokens", "tokens": 64}).encode() + b"\n"
    c1_row, c1_calls = _run_claude_review([thinking])
    assert c1_calls == 1
    assert "claude_code_process_start_failed" not in c1_row.failure_detail
    assert any(ev.metadata.get("dispatch_phase") == "post_prompt" for ev in store.get_events(c1_row.id))
    stats_c1 = host._stall_rate_stats({"binding_id": "cheap"}, kind="review", now=datetime.now(timezone.utc).timestamp())
    assert stats_c1 is not None and stats_c1["stalls"] == 4 and stats_c1["attempts"] == 7

    c3_row, c3_calls = _run_claude_review([b"", b"", thinking])
    assert c3_calls == 3
    assert "claude_code_process_start_failed" not in c3_row.failure_detail
    assert any(ev.metadata.get("dispatch_phase") == "post_prompt" for ev in store.get_events(c3_row.id))
    stats_c3 = host._stall_rate_stats({"binding_id": "cheap"}, kind="review", now=datetime.now(timezone.utc).timestamp())
    assert stats_c3 is not None and stats_c3["stalls"] == 5 and stats_c3["attempts"] == 8


@pytest.mark.parametrize("http_code", [404, 400])
def test_goal_service_review_retry_preserves_prior_stalled_binding_across_model_unavailable(tmp_path, http_code):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1 import artifact_handoff as artifacts
    from reverse_agent.platform_v1.autonomy import AutonomyService
    from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.goal_service import GoalService
    from reverse_agent.platform_v1.quota_guard import is_executed_attempt
    from reverse_agent.platform_v1.run_store import TaskStore

    now = 1_800_000_000.0
    now_dt = datetime.now(timezone.utc)
    store = TaskStore(tmp_path / f"tasks-{http_code}.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = autonomy.activate({
        "policy_id": f"mixed-abc-{http_code}", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now_dt - timedelta(seconds=5)).isoformat(),
        "expires_at": (now_dt + timedelta(hours=1)).isoformat(),
        "repositories": ["o/r"], "capabilities": ["execute_task", "validate_task"],
        "max_concurrent_tasks": 2, "max_tasks": 10, "max_retries": 5,
        "confirmation": "ACTIVATE",
    })
    avoid_seen = []

    # Reviewer A (tier 5) has 1/6 historical stalls (not high_stall, no cooldown) and would beat C (tier 4)
    # unless A is preserved in avoid_bindings after B returns MODEL_UNAVAILABLE.
    history_a = (
        [{"status": "FAILED", "failure_classification": "model_review_invalid_output", "at": now - 600}]
        + [{"status": "READY_FOR_REVIEW", "failure_classification": "", "at": now - 500 + i} for i in range(5)]
    )
    b_unavailable = {"flag": False}

    def resolver(plan_task, **kw):
        avoid_seen.append(tuple(kw.get("avoid_bindings", ())))
        pool = [
            {**candidate("rev-a", "opus", "subscription", executor="opencode", liveness_attempts=history_a),
             "account_ref": "acct-a"},
            {**candidate("rev-b", "deepseek-v4-pro", "subscription", executor="opencode"),
             "account_ref": "acct-b",
             "availability": {"state": "UNAVAILABLE", "reason": f"review_http_{http_code}"}
             if b_unavailable["flag"] else {"state": "AVAILABLE", "reason": "fixture"}},
            {**candidate("rev-c", "kimi-k3", "subscription", executor="opencode"),
             "account_ref": "acct-c"},
        ]
        return choose(
            pool, difficulty=plan_task.difficulty, kind="review",
            author_models=("glm-5.3",), avoid_bindings=kw.get("avoid_bindings", ()),
            stall_tier=kw.get("stall_tier", 0), now=now,
        )

    goals = GoalService(store=store, control_store=control, task_resolver=resolver)
    try:
        goal = goals.create({
            "objective": "Mixed reviewer failure avoidance", "idempotency_key": f"mixed-abc-{http_code}",
            "repository": "o/r", "executor_kind": "opencode", "orchestration_mode": "agent_team",
        })
        control.save_goal_plan(
            goal.id, expected_revision=1, spec_markdown="spec", plan_markdown="plan",
            acceptance_criteria=["ok"],
            tasks=[
                {"id": "impl", "kind": "code", "title": "impl", "instruction": "code", "difficulty": 4,
                 "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
                {"id": "rev", "kind": "review", "agent_role": "reviewer", "title": "rev", "instruction": "review",
                 "difficulty": 4, "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"},
                 "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
            ],
        )
        goals.approve(goal.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, goal.id))
        prod = store.create_task(title="impl", repository="o/r", executor_kind="opencode", binding_ref="coder-1")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(prod.id, st)
        store.append_usage_observation(
            prod.id, observation_id=f"obs-impl-{http_code}", execution_id=prod.execution_id,
            role="executor", model_id="glm-5.3", provider_id="local",
            source_kind="assistant_message", source_id="s1", status="UNKNOWN",
        )
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="impl", task_id=prod.id, dependencies=(), seq=0)

        rev1 = store.create_task(title="rev1", repository="o/r", executor_kind="opencode", binding_ref="rev-a")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev1.id, st)
        store._conn.execute(
            "UPDATE tasks SET failure_classification='model_review_invalid_output', "
            "failure_detail='model_review_invalid_output:not_json' WHERE id=?",
            (rev1.id,),
        )
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="rev", task_id=rev1.id, dependencies=("impl",), seq=1)
        g_approved = control.get_goal(goal.id)
        store._bind_artifact_evidence(rev1.id, category=artifacts.CONTRACT_CATEGORY, label="approved_goal_artifact", document={
            "version": 2, "task_id": rev1.id, "repository": "o/r", "goal_id": goal.id, "goal_revision": 1,
            "goal_artifact_digest": g_approved.artifact_digest, "plan_task_id": "rev", "base_commit": "a" * 40,
            "artifact_input": {"plan_task_id": "impl"}, "export_required": False, "capability": "validate_task",
            "kind": "review", "agent_role": "reviewer", "validation_mode": "model_review",
        })
        store._conn.commit()
        created1 = goals.escalate_failed_tasks(goal.id)
        assert len(created1) == 1
        rev2_id = created1[0]["to_task_id"]
        assert store.get_task(rev2_id).binding_ref == "rev-b"

        # 2. Reviewer B fails with MODEL_UNAVAILABLE:review_http_<404|400> -> must preserve rev-a in avoid_bindings and pick rev-c.
        b_unavailable["flag"] = True
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev2_id, st)
        cls_unavail = f"MODEL_UNAVAILABLE:review_http_{http_code}"
        store._conn.execute(
            "UPDATE tasks SET failure_classification='MODEL_UNAVAILABLE', failure_detail=? WHERE id=?",
            (cls_unavail, rev2_id),
        )
        store._conn.commit()
        assert is_executed_attempt({
            "status": "FAILED", "failure_classification": "MODEL_UNAVAILABLE",
            "failure_detail": cls_unavail, "dispatch_phase": "post_prompt",
        }) is False

        created2 = goals.escalate_failed_tasks(goal.id)
        assert len(created2) == 1
        assert store.get_task(created2[0]["to_task_id"]).binding_ref == "rev-c"
        assert "rev-a" in avoid_seen[-1]
    finally:
        store._conn.close()


@pytest.mark.parametrize("second_cls", ["model_review_workspace_unverifiable", "model_review_input_mutation"])
def test_goal_service_review_model_escalation_preserves_prior_stalled_reviewer(tmp_path, second_cls):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1 import artifact_handoff as artifacts
    from reverse_agent.platform_v1.autonomy import AutonomyService
    from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.goal_service import GoalService
    from reverse_agent.platform_v1.run_store import TaskStore

    now = 1_800_000_000.0
    now_dt = datetime.now(timezone.utc)
    store = TaskStore(tmp_path / f"tasks-{second_cls}.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = autonomy.activate({
        "policy_id": f"mixed-esc-{second_cls}", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now_dt - timedelta(seconds=5)).isoformat(),
        "expires_at": (now_dt + timedelta(hours=1)).isoformat(),
        "repositories": ["o/r"], "capabilities": ["execute_task", "validate_task"],
        "max_concurrent_tasks": 2, "max_tasks": 10, "max_retries": 5,
        "confirmation": "ACTIVATE",
    })
    calls_seen = []

    def resolver(plan_task, **kw):
        calls_seen.append(dict(kw))
        pool = [
            {**candidate("rev-a", "opus", "free", executor="opencode"), "account_ref": "acct-a"},
            {**candidate("rev-b", "kimi-k3", "free", executor="opencode"), "account_ref": "acct-b"},
            {**candidate("rev-c", "gpt-6.1-sol", "subscription", executor="opencode"), "account_ref": "acct-c"},
        ]
        failed_model = next((c["model_id"] for c in pool if c["binding_id"] == kw.get("failed_binding", "")), "")
        return choose(
            pool, difficulty=plan_task.difficulty, kind="review",
            author_models=("glm-5.3",), failed_model=failed_model,
            failed_tier=kw.get("failed_tier", 0),
            avoid_bindings=kw.get("avoid_bindings", ()),
            stall_tier=kw.get("stall_tier", 0), now=now,
        )

    goals = GoalService(store=store, control_store=control, task_resolver=resolver)
    try:
        goal = goals.create({
            "objective": "Mixed stall then model escalation", "idempotency_key": f"mixed-esc-{second_cls}",
            "repository": "o/r", "executor_kind": "opencode", "orchestration_mode": "agent_team",
        })
        control.save_goal_plan(
            goal.id, expected_revision=1, spec_markdown="spec", plan_markdown="plan",
            acceptance_criteria=["ok"],
            tasks=[
                {"id": "impl", "kind": "code", "title": "impl", "instruction": "code", "difficulty": 4,
                 "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
                {"id": "rev", "kind": "review", "agent_role": "reviewer", "title": "rev", "instruction": "review",
                 "difficulty": 4, "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"},
                 "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
            ],
        )
        goals.approve(goal.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, goal.id))
        prod = store.create_task(title="impl", repository="o/r", executor_kind="opencode", binding_ref="coder-1")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(prod.id, st)
        store.append_usage_observation(
            prod.id, observation_id=f"obs-esc-{second_cls}", execution_id=prod.execution_id,
            role="executor", model_id="glm-5.3", provider_id="local",
            source_kind="assistant_message", source_id="s1", status="UNKNOWN",
        )
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="impl", task_id=prod.id, dependencies=(), seq=0)

        rev1 = store.create_task(title="rev1", repository="o/r", executor_kind="opencode", binding_ref="rev-a")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev1.id, st)
        store._conn.execute(
            "UPDATE tasks SET failure_classification='model_review_invalid_output', "
            "failure_detail='model_review_invalid_output:not_json' WHERE id=?",
            (rev1.id,),
        )
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="rev", task_id=rev1.id, dependencies=("impl",), seq=1)
        g_approved = control.get_goal(goal.id)
        store._bind_artifact_evidence(rev1.id, category=artifacts.CONTRACT_CATEGORY, label="approved_goal_artifact", document={
            "version": 2, "task_id": rev1.id, "repository": "o/r", "goal_id": goal.id, "goal_revision": 1,
            "goal_artifact_digest": g_approved.artifact_digest, "plan_task_id": "rev", "base_commit": "a" * 40,
            "artifact_input": {"plan_task_id": "impl"}, "export_required": False, "capability": "validate_task",
            "kind": "review", "agent_role": "reviewer", "validation_mode": "model_review",
        })
        store._conn.commit()
        created1 = goals.escalate_failed_tasks(goal.id)
        rev2_id = created1[0]["to_task_id"]
        assert store.get_task(rev2_id).binding_ref == "rev-b"
        store.add_event(rev2_id, event_type="MODEL_SELECTED", title="sel", description="", metadata={"tier": 4})

        # Second reviewer fails with ordinary model escalation (workspace_unverifiable / input_mutation).
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev2_id, st)
        store._conn.execute(
            "UPDATE tasks SET failure_classification=?, failure_detail=? WHERE id=?",
            (second_cls, second_cls, rev2_id),
        )
        store._conn.commit()
        created2 = goals.escalate_failed_tasks(goal.id)
        assert len(created2) == 1
        assert store.get_task(created2[0]["to_task_id"]).binding_ref == "rev-c"
        assert calls_seen[-1].get("failed_binding") == "rev-b"
        assert calls_seen[-1].get("failed_tier") == 4
        assert "rev-a" in calls_seen[-1].get("avoid_bindings", ())
    finally:
        store._conn.close()


def test_goal_service_review_retry_avoids_earlier_unavailable_reviewer_after_recovery(tmp_path):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1 import artifact_handoff as artifacts
    from reverse_agent.platform_v1.autonomy import AutonomyService
    from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.goal_service import GoalService
    from reverse_agent.platform_v1.run_store import TaskStore

    now = 1_800_000_000.0
    now_dt = datetime.now(timezone.utc)
    store = TaskStore(tmp_path / "tasks-rev-order.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = autonomy.activate({
        "policy_id": "rev-order-unavail", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now_dt - timedelta(seconds=5)).isoformat(),
        "expires_at": (now_dt + timedelta(hours=1)).isoformat(),
        "repositories": ["o/r"], "capabilities": ["execute_task", "validate_task"],
        "max_concurrent_tasks": 2, "max_tasks": 10, "max_retries": 5,
        "confirmation": "ACTIVATE",
    })
    avoid_seen = []
    a_available = {"flag": False}

    def resolver(plan_task, **kw):
        avoid_seen.append(tuple(kw.get("avoid_bindings", ())))
        pool = [
            {**candidate("rev-a", "opus", "free", executor="opencode"), "account_ref": "acct-a",
             "availability": {"state": "AVAILABLE", "reason": "recovered"}
             if a_available["flag"] else {"state": "UNAVAILABLE", "reason": "review_http_400"}},
            {**candidate("rev-b", "deepseek-v4-pro", "free", executor="opencode"), "account_ref": "acct-b"},
            {**candidate("rev-c", "kimi-k3", "subscription", executor="opencode"), "account_ref": "acct-c"},
        ]
        return choose(
            pool, difficulty=plan_task.difficulty, kind="review",
            author_models=("glm-5.3",), avoid_bindings=kw.get("avoid_bindings", ()),
            stall_tier=kw.get("stall_tier", 0), now=now,
        )

    goals = GoalService(store=store, control_store=control, task_resolver=resolver)
    try:
        goal = goals.create({
            "objective": "Reverse mixed review order", "idempotency_key": "rev-order-unavail",
            "repository": "o/r", "executor_kind": "opencode", "orchestration_mode": "agent_team",
        })
        control.save_goal_plan(
            goal.id, expected_revision=1, spec_markdown="spec", plan_markdown="plan",
            acceptance_criteria=["ok"],
            tasks=[
                {"id": "impl", "kind": "code", "title": "impl", "instruction": "code", "difficulty": 4,
                 "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
                {"id": "rev", "kind": "review", "agent_role": "reviewer", "title": "rev", "instruction": "review",
                 "difficulty": 4, "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"},
                 "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
            ],
        )
        goals.approve(goal.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, goal.id))
        prod = store.create_task(title="impl", repository="o/r", executor_kind="opencode", binding_ref="coder-1")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(prod.id, st)
        store.append_usage_observation(
            prod.id, observation_id="obs-rev-order", execution_id=prod.execution_id,
            role="executor", model_id="glm-5.3", provider_id="local",
            source_kind="assistant_message", source_id="s1", status="UNKNOWN",
        )
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="impl", task_id=prod.id, dependencies=(), seq=0)

        # 1. A fails MODEL_UNAVAILABLE:review_http_400 -> escalates to B.
        rev1 = store.create_task(title="rev1", repository="o/r", executor_kind="opencode", binding_ref="rev-a")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev1.id, st)
        store._conn.execute(
            "UPDATE tasks SET failure_classification='MODEL_UNAVAILABLE', "
            "failure_detail='MODEL_UNAVAILABLE:review_http_400' WHERE id=?",
            (rev1.id,),
        )
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="rev", task_id=rev1.id, dependencies=("impl",), seq=1)
        g_approved = control.get_goal(goal.id)
        store._bind_artifact_evidence(rev1.id, category=artifacts.CONTRACT_CATEGORY, label="approved_goal_artifact", document={
            "version": 2, "task_id": rev1.id, "repository": "o/r", "goal_id": goal.id, "goal_revision": 1,
            "goal_artifact_digest": g_approved.artifact_digest, "plan_task_id": "rev", "base_commit": "a" * 40,
            "artifact_input": {"plan_task_id": "impl"}, "export_required": False, "capability": "validate_task",
            "kind": "review", "agent_role": "reviewer", "validation_mode": "model_review",
        })
        store._conn.commit()
        created1 = goals.escalate_failed_tasks(goal.id)
        rev2_id = created1[0]["to_task_id"]
        assert store.get_task(rev2_id).binding_ref == "rev-b"

        # 2. A recovers to AVAILABLE, then B fails model_review_invalid_output -> must still avoid A & B and pick C.
        a_available["flag"] = True
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev2_id, st)
        store._conn.execute(
            "UPDATE tasks SET failure_classification='model_review_invalid_output', "
            "failure_detail='model_review_invalid_output:not_json' WHERE id=?",
            (rev2_id,),
        )
        store._conn.commit()
        created2 = goals.escalate_failed_tasks(goal.id)
        assert len(created2) == 1
        assert store.get_task(created2[0]["to_task_id"]).binding_ref == "rev-c"
        assert "rev-a" in avoid_seen[-1] and "rev-b" in avoid_seen[-1]
    finally:
        store._conn.close()


@pytest.mark.parametrize("second_cls", ["model_review_workspace_unverifiable", "model_review_input_mutation"])
def test_host_ordinary_review_escalation_does_not_infer_stall_tier_from_prior_tier5_avoidance(monkeypatch, tmp_path, second_cls):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1 import artifact_handoff as artifacts
    from reverse_agent.platform_v1.autonomy import AutonomyService
    from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.goal_service import GoalService
    from reverse_agent.platform_v1.run_store import TaskStore

    host = fixture_host(monkeypatch, tmp_path)
    store = TaskStore(tmp_path / f"host-esc-{second_cls}.sqlite3")
    control = PlatformControlStore(store)
    host._task_store = store
    host._control_store = control
    now_dt = datetime.now(timezone.utc)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = autonomy.activate({
        "policy_id": f"host-esc-{second_cls}", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now_dt - timedelta(seconds=5)).isoformat(),
        "expires_at": (now_dt + timedelta(hours=1)).isoformat(),
        "repositories": ["o/r"], "capabilities": ["execute_task", "validate_task"],
        "max_concurrent_tasks": 2, "max_tasks": 10, "max_retries": 5,
        "confirmation": "ACTIVATE",
    })
    # Configure 3 distinct review bindings on host: A (tier 5 opus), B (tier 3 gemini-flash), C (tier 4 deepseek-v4-pro).
    conns = [
        {"connection_id": f"c-{tag}", "name": tag, "provider": "openai-compatible",
         "upstream_provider_id": None, "protocol_family": "openai",
         "executor_provider_id": "openai-compatible", "account_ref": f"acct-{tag}",
         "base_url": f"http://127.0.0.1:{port}/v1", "anthropic_base_url": None,
         "auth_method": "none", "enabled": True, "credential_configured": False,
         "secret_status": "not_applicable", "external_session_status": "not_applicable"}
        for tag, port in (("a", 4001), ("b", 4002), ("c", 4003))
    ]
    bindings = [
        {"binding_id": f"rev-{tag}", "name": f"rev-{tag}", "connection_id": f"c-{tag}",
         "executor_id": "opencode", "model_id": model, "enabled": True,
         "dispatch_block": "", "native_endpoint": "/chat/completions"}
        for tag, model in (("a", "opus"), ("b", "gemini-flash"), ("c", "deepseek-v4-pro"))
    ]
    monkeypatch.setattr(host._store, "list_bindings_public", lambda: list(bindings))
    monkeypatch.setattr(host._store, "list_connections_public", lambda: list(conns))
    monkeypatch.setattr(host._store, "list_executors_public", lambda: [{"executor_id": "opencode", "operational": True}])
    monkeypatch.setattr(host._store, "get_agent_roster_public", lambda: {"roles": {}})
    monkeypatch.setattr(host, "_runnable_bindings", lambda: {"rev-a", "rev-b", "rev-c"})
    monkeypatch.setattr(host, "_usage_profiles", lambda: {})
    host._quota_check = lambda b, **kw: None

    goals = GoalService(store=store, control_store=control, task_resolver=host._resolve_task_model)
    try:
        goal = goals.create({
            "objective": "Host ordinary escalation without tier-5 floor leak",
            "idempotency_key": f"host-esc-{second_cls}",
            "repository": "o/r", "executor_kind": "opencode", "orchestration_mode": "agent_team",
        })
        control.save_goal_plan(
            goal.id, expected_revision=1, spec_markdown="spec", plan_markdown="plan",
            acceptance_criteria=["ok"],
            tasks=[
                {"id": "impl", "kind": "code", "title": "impl", "instruction": "code", "difficulty": 3,
                 "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
                {"id": "rev", "kind": "review", "agent_role": "reviewer", "title": "rev", "instruction": "review",
                 "difficulty": 3, "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"},
                 "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
            ],
        )
        goals.approve(goal.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, goal.id))
        prod = store.create_task(title="impl", repository="o/r", executor_kind="opencode", binding_ref="coder-1")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(prod.id, st)
        store.append_usage_observation(
            prod.id, observation_id=f"obs-hesc-{second_cls}", execution_id=prod.execution_id,
            role="executor", model_id="glm-5.3", provider_id="local",
            source_kind="assistant_message", source_id="s1", status="UNKNOWN",
        )
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="impl", task_id=prod.id, dependencies=(), seq=0)

        # A (tier 5) fails invalid_output -> B (tier 3) selected -> B fails workspace_unverifiable/input_mutation -> must select C (tier 4), NOT block!
        rev1 = store.create_task(title="rev1", repository="o/r", executor_kind="opencode", binding_ref="rev-a")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev1.id, st)
        store._conn.execute(
            "UPDATE tasks SET failure_classification='model_review_invalid_output', "
            "failure_detail='model_review_invalid_output:not_json' WHERE id=?",
            (rev1.id,),
        )
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="rev", task_id=rev1.id, dependencies=("impl",), seq=1)
        g_approved = control.get_goal(goal.id)
        store._bind_artifact_evidence(rev1.id, category=artifacts.CONTRACT_CATEGORY, label="approved_goal_artifact", document={
            "version": 2, "task_id": rev1.id, "repository": "o/r", "goal_id": goal.id, "goal_revision": 1,
            "goal_artifact_digest": g_approved.artifact_digest, "plan_task_id": "rev", "base_commit": "a" * 40,
            "artifact_input": {"plan_task_id": "impl"}, "export_required": False, "capability": "validate_task",
            "kind": "review", "agent_role": "reviewer", "validation_mode": "model_review",
        })
        store._conn.commit()

        created1 = goals.escalate_failed_tasks(goal.id)
        rev2_id = created1[0]["to_task_id"]
        assert store.get_task(rev2_id).binding_ref == "rev-b"
        store.add_event(rev2_id, event_type="MODEL_SELECTED", title="sel", description="", metadata={"tier": 3, "binding_ref": "rev-b"})

        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev2_id, st)
        store._conn.execute(
            "UPDATE tasks SET failure_classification=?, failure_detail=? WHERE id=?",
            (second_cls, second_cls, rev2_id),
        )
        store._conn.commit()
        created2 = goals.escalate_failed_tasks(goal.id)
        assert len(created2) == 1
        assert store.get_task(created2[0]["to_task_id"]).binding_ref == "rev-c"
        assert store.get_task(rev2_id).status == "FAILED"
    finally:
        store._conn.close()


def test_quota_held_review_reroute_preserves_prior_unavailable_reviewer_avoidance(tmp_path):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1 import artifact_handoff as artifacts
    from reverse_agent.platform_v1.autonomy import AutonomyService
    from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.goal_service import GoalService
    from reverse_agent.platform_v1.run_store import TaskStore

    now = 1_800_000_000.0
    now_dt = datetime.now(timezone.utc)
    store = TaskStore(tmp_path / "tasks-quota-reroute-rev.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = autonomy.activate({
        "policy_id": "quota-reroute-rev", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now_dt - timedelta(seconds=5)).isoformat(),
        "expires_at": (now_dt + timedelta(hours=1)).isoformat(),
        "repositories": ["o/r"], "capabilities": ["execute_task", "validate_task"],
        "max_concurrent_tasks": 2, "max_tasks": 10, "max_retries": 5,
        "confirmation": "ACTIVATE",
    })
    avoid_seen = []
    a_available = {"flag": False}

    def resolver(plan_task, **kw):
        avoid_seen.append(tuple(kw.get("avoid_bindings", ())))
        held = kw.get("quota_held_binding", "")
        pool = [
            {**candidate("rev-a", "opus", "free", executor="opencode"), "account_ref": "acct-a",
             "availability": {"state": "AVAILABLE", "reason": "recovered"}
             if a_available["flag"] else {"state": "UNAVAILABLE", "reason": "review_http_400"}},
            {**candidate("rev-b", "deepseek-v4-pro", "free", executor="opencode"), "account_ref": "acct-b"},
            {**candidate("rev-c", "kimi-k3", "subscription", executor="opencode"), "account_ref": "acct-c",
             **({"quota_admission": {"decision": "quota_wait", "reason": "quota_capacity"}} if held == "rev-c" else {})},
            {**candidate("rev-d", "sonnet", "subscription", executor="opencode"), "account_ref": "acct-d"},
        ]
        if held:
            pool = [c for c in pool if c["binding_id"] != held]
        return choose(
            pool, difficulty=plan_task.difficulty, kind="review",
            author_models=("glm-5.3",), avoid_bindings=kw.get("avoid_bindings", ()),
            stall_tier=kw.get("stall_tier", 0), now=now,
        )

    goals = GoalService(store=store, control_store=control, task_resolver=resolver)
    try:
        goal = goals.create({
            "objective": "Quota reroute preserves prior unavailable reviewer",
            "idempotency_key": "quota-reroute-rev",
            "repository": "o/r", "executor_kind": "opencode", "orchestration_mode": "agent_team",
        })
        control.save_goal_plan(
            goal.id, expected_revision=1, spec_markdown="spec", plan_markdown="plan",
            acceptance_criteria=["ok"],
            tasks=[
                {"id": "impl", "kind": "code", "title": "impl", "instruction": "code", "difficulty": 4,
                 "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
                {"id": "rev", "kind": "review", "agent_role": "reviewer", "title": "rev", "instruction": "review",
                 "difficulty": 4, "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"},
                 "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
            ],
        )
        goals.approve(goal.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, goal.id))
        prod = store.create_task(title="impl", repository="o/r", executor_kind="opencode", binding_ref="coder-1")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(prod.id, st)
        store.append_usage_observation(
            prod.id, observation_id="obs-qrr", execution_id=prod.execution_id,
            role="executor", model_id="glm-5.3", provider_id="local",
            source_kind="assistant_message", source_id="s1", status="UNKNOWN",
        )
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="impl", task_id=prod.id, dependencies=(), seq=0)

        # 1. A unavailable -> B selected.
        rev1 = store.create_task(title="rev1", repository="o/r", executor_kind="opencode", binding_ref="rev-a")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev1.id, st)
        store._conn.execute(
            "UPDATE tasks SET failure_classification='MODEL_UNAVAILABLE', failure_detail='MODEL_UNAVAILABLE:review_http_400' WHERE id=?",
            (rev1.id,),
        )
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="rev", task_id=rev1.id, dependencies=("impl",), seq=1)
        g_approved = control.get_goal(goal.id)
        store._bind_artifact_evidence(rev1.id, category=artifacts.CONTRACT_CATEGORY, label="approved_goal_artifact", document={
            "version": 2, "task_id": rev1.id, "repository": "o/r", "goal_id": goal.id, "goal_revision": 1,
            "goal_artifact_digest": g_approved.artifact_digest, "plan_task_id": "rev", "base_commit": "a" * 40,
            "artifact_input": {"plan_task_id": "impl"}, "export_required": False, "capability": "validate_task",
            "kind": "review", "agent_role": "reviewer", "validation_mode": "model_review",
        })
        store._conn.commit()
        rev2_id = goals.escalate_failed_tasks(goal.id)[0]["to_task_id"]
        assert store.get_task(rev2_id).binding_ref == "rev-b"

        # 2. A recovers, B fails invalid_output -> C selected.
        a_available["flag"] = True
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev2_id, st)
        store._conn.execute(
            "UPDATE tasks SET failure_classification='model_review_invalid_output', failure_detail='model_review_invalid_output:not_json' WHERE id=?",
            (rev2_id,),
        )
        store._conn.commit()
        rev3_id = goals.escalate_failed_tasks(goal.id)[0]["to_task_id"]
        assert store.get_task(rev3_id).binding_ref == "rev-c"

        # 3. C becomes quota-held -> _reroute_quota_held must avoid BOTH A and B and pick D!
        store.add_event(rev3_id, event_type="MODEL_SELECTED", title="sel", description="",
                        metadata={"binding_ref": "rev-c", "model_id": "kimi-k3", "tier": 4})
        control.quota_hold = lambda tid: (
            {"reason": "quota_capacity", "retry_after": (now_dt + timedelta(hours=1)).isoformat()}
            if tid == rev3_id else None
        )
        planned_map = {raw["id"]: goals._normalize_task(raw, seq=seq) for seq, raw in enumerate(control.get_goal(goal.id).tasks)}
        rerouted = goals._reroute_quota_held(control.get_goal(goal.id), planned_map)
        assert len(rerouted) == 1
        assert store.get_task(rev3_id).binding_ref == "rev-d"
        assert "rev-a" in avoid_seen[-1] and "rev-b" in avoid_seen[-1]
    finally:
        store._conn.close()


def test_stall_reroute_excludes_softly_avoided_unavailable_reviewer_from_recorded_tier_floor(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1 import artifact_handoff as artifacts
    from reverse_agent.platform_v1.autonomy import AutonomyService
    from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.goal_service import GoalService, STALL_REROUTED
    from reverse_agent.platform_v1.run_store import TaskStore

    host = fixture_host(monkeypatch, tmp_path)
    store = TaskStore(tmp_path / "stall-floor-rev.sqlite3")
    control = PlatformControlStore(store)
    host._task_store = store
    host._control_store = control
    now_dt = datetime.now(timezone.utc)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    window = autonomy.activate({
        "policy_id": "stall-floor-rev", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now_dt - timedelta(seconds=5)).isoformat(),
        "expires_at": (now_dt + timedelta(hours=1)).isoformat(),
        "repositories": ["o/r"], "capabilities": ["execute_task", "validate_task"],
        "max_concurrent_tasks": 2, "max_tasks": 10, "max_retries": 5,
        "confirmation": "ACTIVATE",
    })
    conns = [
        {"connection_id": f"c-{tag}", "name": tag, "provider": "openai-compatible",
         "upstream_provider_id": None, "protocol_family": "openai",
         "executor_provider_id": "openai-compatible", "account_ref": f"acct-{tag}",
         "base_url": f"http://127.0.0.1:{port}/v1", "anthropic_base_url": None,
         "auth_method": "none", "enabled": True, "credential_configured": False,
         "secret_status": "not_applicable", "external_session_status": "not_applicable"}
        for tag, port in (("a", 4011), ("b", 4012), ("c", 4013), ("d", 4014))
    ]
    # A: tier 5 (opus, recovered), B: tier 3 (gemini-flash), C: tier 4 (deepseek-v4-pro), D: tier 4 (kimi-k3, fresh)
    bindings = [
        {"binding_id": f"rev-{tag}", "name": f"rev-{tag}", "connection_id": f"c-{tag}",
         "executor_id": "opencode", "model_id": model, "enabled": True,
         "dispatch_block": "", "native_endpoint": "/chat/completions"}
        for tag, model in (("a", "opus"), ("b", "gemini-flash"), ("c", "deepseek-v4-pro"), ("d", "kimi-k3"))
    ]
    monkeypatch.setattr(host._store, "list_bindings_public", lambda: list(bindings))
    monkeypatch.setattr(host._store, "list_connections_public", lambda: list(conns))
    monkeypatch.setattr(host._store, "list_executors_public", lambda: [{"executor_id": "opencode", "operational": True}])
    monkeypatch.setattr(host._store, "get_agent_roster_public", lambda: {"roles": {}})
    monkeypatch.setattr(host, "_runnable_bindings", lambda: {"rev-a", "rev-b", "rev-c", "rev-d"})
    monkeypatch.setattr(host, "_usage_profiles", lambda: {})
    host._quota_check = lambda b, **kw: None

    goals = GoalService(store=store, control_store=control, task_resolver=host._resolve_task_model)
    try:
        goal = goals.create({
            "objective": "Stall reroute ignores unavailable tier-5 floor",
            "idempotency_key": "stall-floor-rev",
            "repository": "o/r", "executor_kind": "opencode", "orchestration_mode": "agent_team",
        })
        control.save_goal_plan(
            goal.id, expected_revision=1, spec_markdown="spec", plan_markdown="plan",
            acceptance_criteria=["ok"],
            tasks=[
                {"id": "impl", "kind": "code", "title": "impl", "instruction": "code", "difficulty": 3,
                 "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
                {"id": "rev", "kind": "review", "agent_role": "reviewer", "title": "rev", "instruction": "review",
                 "difficulty": 3, "dependencies": ["impl"], "artifact_input": {"plan_task_id": "impl"},
                 "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}]},
            ],
        )
        goals.approve(goal.id, expected_revision=1)
        control._conn.execute("UPDATE platform_goals SET status='RUNNING', window_id=? WHERE id=?", (window.id, goal.id))
        prod = store.create_task(title="impl", repository="o/r", executor_kind="opencode", binding_ref="coder-1")
        for st in ("PREPARING_WORKSPACE", "RUNNING", "VALIDATING", "READY_FOR_REVIEW"):
            store.transition_to(prod.id, st)
        store.append_usage_observation(
            prod.id, observation_id="obs-sfr", execution_id=prod.execution_id,
            role="executor", model_id="glm-5.3", provider_id="local",
            source_kind="assistant_message", source_id="s1", status="UNKNOWN",
        )
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="impl", task_id=prod.id, dependencies=(), seq=0)

        # Tier-5 A failed MODEL_UNAVAILABLE (with recorded MODEL_SELECTED tier=5),
        # Tier-3 B failed model_review_abandoned_no_reply (tier=3),
        # Tier-4 C failed host_version_changed (tier=4).
        rev_a = store.create_task(title="rev-a", repository="o/r", executor_kind="opencode", binding_ref="rev-a")
        store.add_event(rev_a.id, event_type="MODEL_SELECTED", title="sel", description="", metadata={"binding_ref": "rev-a", "tier": 5})
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev_a.id, st)
        store._conn.execute("UPDATE tasks SET failure_classification='MODEL_UNAVAILABLE', failure_detail='MODEL_UNAVAILABLE:review_http_404' WHERE id=?", (rev_a.id,))

        rev_b = store.create_task(title="rev-b", repository="o/r", executor_kind="opencode", binding_ref="rev-b")
        store.add_event(rev_b.id, event_type="MODEL_SELECTED", title="sel", description="", metadata={"binding_ref": "rev-b", "tier": 3})
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev_b.id, st)
        store._conn.execute("UPDATE tasks SET failure_classification='model_review_abandoned_no_reply', failure_detail='model_review_abandoned_no_reply:timeout' WHERE id=?", (rev_b.id,))

        rev_c = store.create_task(title="rev-c", repository="o/r", executor_kind="opencode", binding_ref="rev-c")
        store.add_event(rev_c.id, event_type="MODEL_SELECTED", title="sel", description="", metadata={"binding_ref": "rev-c", "tier": 4})
        for st in ("PREPARING_WORKSPACE", "RUNNING", "FAILED"):
            store.transition_to(rev_c.id, st)
        store._conn.execute("UPDATE tasks SET failure_classification='host_version_changed', failure_detail='host_version_changed' WHERE id=?", (rev_c.id,))
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="rev", task_id=rev_c.id, dependencies=("impl",), seq=1)
        store._conn.commit()

        history = [
            {"plan_task_id": "rev", "goal_revision": 1, "from_task_id": rev_a.id, "to_task_id": rev_b.id,
             "reason": "failed:MODEL_UNAVAILABLE", "step": 1},
            {"plan_task_id": "rev", "goal_revision": 1, "from_task_id": rev_b.id, "to_task_id": rev_c.id,
             "reason": "failed:model_review_abandoned_no_reply", "step": 2},
        ]
        g_live = control.get_goal(goal.id)
        planned_map = {raw["id"]: goals._normalize_task(raw, seq=seq) for seq, raw in enumerate(g_live.tasks)}
        decision, status = goals._stall_reroute(planned_map["rev"], g_live, planned_map, store.get_task(rev_c.id), history)
        assert status == STALL_REROUTED
        assert decision is not None and decision["binding_ref"] == "rev-d"
    finally:
        store._conn.close()


@pytest.mark.parametrize("refusal_cls", [
    "provider_quota_limit",
    "provider_no_credits",
    "provider_overloaded",
    "model_provider_unavailable",
])
def test_provider_quota_and_capacity_refusals_excluded_before_dispatch_phase(monkeypatch, tmp_path, refusal_cls):
    from datetime import datetime, timedelta, timezone
    from reverse_agent.platform_v1.quota_guard import is_executed_attempt
    from reverse_agent.platform_v1.run_store import TaskStore

    assert is_executed_attempt({
        "status": "FAILED", "failure_classification": refusal_cls,
        "failure_detail": f"opencode_server:{refusal_cls}", "dispatch_phase": "post_prompt",
    }) is False

    host = fixture_host(monkeypatch, tmp_path)
    store = TaskStore(tmp_path / f"quota-refusal-{refusal_cls}.sqlite3")
    host._task_store = store
    now_dt = datetime.now(timezone.utc)
    # 3 stalls + 7 successes = 3/10 (0.30 -> high_stall=True), plus 1 provider refusal row -> must stay 3/10 and stay demoted!
    rows = (
        [("FAILED", "server_stream_stalled", "opencode_server:server_stream_stalled")] * 3
        + [("READY_FOR_REVIEW", "", "")] * 7
        + [("FAILED", refusal_cls, f"opencode_server:{refusal_cls}")]
    )
    for idx, (st, cls, det) in enumerate(rows):
        t = store.create_task(title=f"qr-{idx}", repository="owner/repo",
                              executor_kind="opencode", binding_ref="cheap")
        ts = (now_dt - timedelta(hours=12 - idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._conn.execute(
            "UPDATE tasks SET status=?, failure_classification=?, failure_detail=?, "
            "created_at=?, updated_at=?, failure_at=? WHERE id=?",
            (st, cls, det, ts, ts, ts if st == "FAILED" else "", t.id),
        )
    store._conn.commit()
    stats = host._stall_rate_stats({"binding_id": "cheap"}, kind="code", now=now_dt.timestamp())
    assert stats is not None and stats["stalls"] == 3 and stats["attempts"] == 10 and stats["high_stall"] is True
    result = host._resolve_task_model(PlannedTask("T001", "t", "i", difficulty=2))
    assert result["binding_ref"] != "cheap"
    assert result["stall_rate_demoted"][0]["binding_id"] == "cheap"
    assert result["stall_rate_demoted"][0]["stall_rate"] == 0.3
