"""A quota-held task can move to another dispatchable binding at its task floor."""
import json

import pytest

from test_agent_escalation import _fail, _launched, _link
from reverse_agent.platform_v1.run_store import TaskStoreError


def _hold(store, control, task_id, *, binding="codex-bind", tier=4):
    store._conn.execute("UPDATE tasks SET binding_ref=?, executor_kind='codex' WHERE id=?", (binding, task_id))
    store._conn.execute(
        "INSERT OR REPLACE INTO platform_quota_admissions (task_id,binding_ref,account_ref,evidence_json,need_json,"
        "small_task,safety_buffer,verdict_json) VALUES (?,?,?,?,?,?,?,?)",
        (task_id, binding, "acct", "{}", "{}", 0, 10,
         json.dumps({"decision": "quota_wait", "reason": "quota_capacity", "until": "2026-10-21T09:16:37Z"})))
    store._conn.commit()
    store.add_event(task_id, event_type="MODEL_SELECTED", title="Model selected", description=binding,
                    metadata={"binding_ref": binding, "tier": tier, "model_id": "gpt-6.1-sol", "reason": "cheapest"})


def _resolver(choice, calls):
    def resolve(plan_task, *, goal, quota_held_binding="", **kwargs):
        calls.append((plan_task.id, quota_held_binding, plan_task.difficulty, kwargs))
        if isinstance(choice, Exception):
            raise choice
        return dict(choice)
    return resolve


ALTERNATIVE = {"binding_ref": "kimi-bind", "executor_kind": "opencode", "model_id": "kimi-k3", "tier": 4,
               "reason": "retry_different_model", "context_window": 256000}


def test_held_task_moves_once_to_a_model_meeting_the_task_floor(monkeypatch):
    store, control, goals, goal = _launched(monkeypatch, role="coder")
    task_id = _link(control, goal.id, "T001")["task_id"]
    _hold(store, control, task_id, tier=5)
    calls = []
    goals.task_resolver = _resolver(ALTERNATIVE, calls)
    [moved] = goals.escalate_failed_tasks(goal.id)
    assert moved["reason"] == "quota_hold_reroute" and moved["to_binding"] == "kimi-bind"
    assert calls == [("T001", "codex-bind", 3, {"probe_availability": False, "quota_preferred_tier": 5})]
    task = store.get_task(task_id)
    assert (task.binding_ref, task.executor_kind, task.status) == ("kimi-bind", "opencode", "QUEUED")
    assert control.quota_hold(task_id) is None  # stale admission for the old binding is gone
    latest = [e for e in store.get_events(task_id) if e.type == "MODEL_SELECTED"][-1]
    assert latest.metadata["binding_ref"] == "kimi-bind" and latest.metadata["reroute_reason"] == "quota_hold"
    assert (latest.metadata["held_tier"], latest.metadata["required_tier"]) == (5, 3)
    assert control.list_task_escalations(goal.id) == ()  # not a retry: no budget spent
    # A second hold on the new model never flips the task back.
    _hold(store, control, task_id, binding="kimi-bind", tier=4)
    assert goals.escalate_failed_tasks(goal.id) == ()


@pytest.mark.parametrize("explicit", [True, False])
def test_preclaim_hold_preserves_owner_retry_choice_after_reopen(monkeypatch, tmp_path, explicit):
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.goal_service import GoalService
    from reverse_agent.platform_v1.run_store import TaskStore
    from test_model_router import candidate, choose

    db = str(tmp_path / "retry.sqlite")
    monkeypatch.setattr("test_agent_escalation.TaskStore", lambda _: TaskStore(db))
    store, control, goals, goal = _launched(monkeypatch, role="coder")
    original = _link(control, goal.id, "T001")["task_id"]
    _fail(store, original)
    control.refresh_goal_status(goal.id)
    a, b = "retry-a", "retry-b"
    pool = {a, b}
    calls = []

    def resolve(plan_task, *, goal, quota_held_binding="", quota_preferred_tier=0, **kwargs):
        calls.append((goal.binding_ref, quota_held_binding))
        return choose(
            [candidate(a, "kimi-k3"), candidate(b, "deepseek-v4-pro", "subscription")],
            difficulty=plan_task.difficulty, kind=plan_task.kind, role=plan_task.agent_role,
            pin=goal.binding_ref, window_pool=pool, exploration_draw=1.0,
            quota_held_binding=quota_held_binding, quota_preferred_tier=quota_preferred_tier,
        )

    goals.task_resolver = resolve
    monkeypatch.setattr(goals, "_owner_window_pool", lambda *_: tuple(
        {"binding_ref": ref, "model_id": model}
        for ref, model in ((a, "kimi-k3"), (b, "deepseek-v4-pro"))))
    result = goals.owner_retry(goal.id, "T001", expected_revision=goal.revision,
                               binding_ref=a if explicit else "")
    retry_id = result["to_task_id"]
    assert calls == [(a if explicit else "", "")]
    assert store.get_task(retry_id).binding_ref == a
    assert control.get_goal(goal.id).binding_ref == ""
    # Record only the claim-time quota hold. _hold() would overwrite the task and
    # append new selection evidence instead of preserving the actual owner_retry receipt.
    store._conn.execute(
        "INSERT INTO platform_quota_admissions (task_id,binding_ref,account_ref,evidence_json,need_json,"
        "small_task,safety_buffer,verdict_json) VALUES (?,?,?,?,?,?,?,?)",
        (retry_id, a, "acct", "{}", "{}", 0, 10,
         json.dumps({"decision": "quota_wait", "reason": "quota_capacity", "until": "2026-10-21T09:16:37Z"})))
    store._conn.close()

    # Restore both host service and DB connection; an in-memory flag cannot pass.
    store = TaskStore(db)
    control = PlatformControlStore(store)
    goals = GoalService(store=store, control_store=control, task_resolver=resolve)
    calls.clear()
    try:
        moved = goals.reroute_quota_held(goal.id)
        task = store.get_task(retry_id)
        assert _link(control, goal.id, "T001")["task_id"] == retry_id
        assert task.status == "QUEUED"
        if explicit:
            assert moved == () and calls == []
            assert control.explicit_owner_retry_binding(retry_id) == a
            assert task.binding_ref == a and control.quota_hold(retry_id)
            for require_hold in (True, False):
                assert not control.reroute_held_task(
                    retry_id, expected_binding=a, binding_ref=b, executor_kind="opencode",
                    branch="", selection={}, require_hold=require_hold)
            assert store.get_task(retry_id).binding_ref == a and control.quota_hold(retry_id)
        else:
            assert calls == [("", a)]
            assert control.explicit_owner_retry_binding(retry_id) == ""
            assert len(moved) == 1 and moved[0]["task_id"] == retry_id
            assert task.binding_ref == b and control.quota_hold(retry_id) is None
        assert store._conn.execute(
            "SELECT COUNT(*) FROM platform_coordinator_claims WHERE task_id=?", (retry_id,)).fetchone()[0] == 0
        assert len(control.list_task_escalations(goal.id)) == 1
    finally:
        store._conn.close()


@pytest.mark.parametrize("choice", [
    dict(ALTERNATIVE, binding_ref="codex-bind"),                                 # only the held model
    dict(ALTERNATIVE, tier=2),                                                    # below the task floor
    dict(ALTERNATIVE, liveness={"fallback": True}),
    TaskStoreError("no_runnable_model"),
])
def test_held_task_waits_without_a_qualifying_alternative(monkeypatch, choice):
    store, control, goals, goal = _launched(monkeypatch, role="coder")
    task_id = _link(control, goal.id, "T001")["task_id"]
    _hold(store, control, task_id)
    goals.task_resolver = _resolver(choice, [])
    assert goals.escalate_failed_tasks(goal.id) == ()
    assert store.get_task(task_id).binding_ref == "codex-bind"
    assert control.quota_hold(task_id) is not None


def test_replay_1805_aligns_task_traits_claim_and_quota_reroute(monkeypatch, tmp_path):
    from test_model_router import fixture_host

    checks = [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["tests/test_x.py"]}]
    store, control, goals, created = _launched(monkeypatch, role="coder", checks=checks,
        roster={"coder": ("claude_code", "strong"), "simple": ("opencode", "cheap")})
    goal = control.get_goal(created.id)
    host = fixture_host(monkeypatch, tmp_path)
    host._task_store, host._control_store = store, control
    goals.task_resolver = host._resolve_task_model
    task = store.get_task(_link(control, goal.id, "T001")["task_id"])
    planned = goals._normalize_task(goal.tasks[0], seq=0)

    # #1805 used a tier-5 native route for a tier-3 task, then reached claim
    # with both quota windows unknown. Rebuild that state without provider calls.
    first = host._resolve_task_model(planned, goal=goal, probe_availability=False)
    assert first["binding_ref"] == task.binding_ref == "strong"
    assert (first["difficulty"], first["tier"]) == (3, 5)
    goals._record_model_selection(task, first)
    host._prepare_task_quota(task)
    estimate = store._conn.execute("SELECT need_json FROM platform_quota_admissions WHERE task_id=?", (task.id,)).fetchone()
    assert json.loads(estimate[0])["estimate"]["difficulty"] == "3"
    with pytest.raises(TaskStoreError, match="QUOTA_WAIT:unknown_reset"):
        control.claim_task(window_id=goal.window_id, task_id=task.id, owner="fixture", lease_ms=60_000)
    hold = control.quota_hold(task.id)
    assert hold == first["quota_admission"]
    assert hold["state"] == "UNKNOWN" and hold["blocking_windows"] == ["five_hour", "weekly"]
    assert not goals.reroute_quota_held(goal.id)  # existing weaker routes cannot satisfy the task

    host._store.upsert_binding({"binding_id": "mid", "name": "Alternative", "executor_id": "opencode",
        "connection_id": "free-api", "model_id": "kimi-k3", "enabled": True})
    assert host._resolve_task_model(planned, goal=goal, probe_availability=False)["binding_ref"] == "mid"
    [moved] = goals.reroute_quota_held(goal.id)
    assert moved["task_id"] == task.id and moved["to_binding"] == "mid"
    assert store.get_task(task.id).status == "QUEUED"
    assert control.quota_hold(task.id) is None
    with pytest.raises(TaskStoreError, match="quota_reservation_identity_changed"):
        control.claim_task(window_id=goal.window_id, task_id=task.id, owner="fixture", lease_ms=60_000,
                           expected_binding=task.binding_ref)  # delayed claim of the previous binding
    with pytest.raises(TaskStoreError, match="quota_reservation_identity_changed"):
        host._prepare_task_quota(task)  # delayed preparation of the previous binding
    assert not control.quota_reservations()
    assert store._conn.execute("SELECT COUNT(*) FROM platform_coordinator_claims WHERE task_id=?", (task.id,)).fetchone()[0] == 0


def test_started_or_unheld_or_unselected_tasks_are_never_moved(monkeypatch):
    store, control, goals, goal = _launched(monkeypatch)
    task_id = _link(control, goal.id, "T001")["task_id"]
    calls = []
    goals.task_resolver = _resolver(ALTERNATIVE, calls)
    assert goals.escalate_failed_tasks(goal.id) == () and calls == []  # no hold
    _hold(store, control, task_id)
    store._conn.execute("DELETE FROM task_events WHERE task_id=? AND type='MODEL_SELECTED'", (task_id,))
    store._conn.commit()
    assert goals.escalate_failed_tasks(goal.id) == () and calls == []  # no recorded selection
    _hold(store, control, task_id)
    store._conn.execute("INSERT INTO durable_runs (run_id, task_id, execution_id, worktree_path, lease_epoch, "
                        "lease_expiry_ms, created_at, updated_at) VALUES ('run-x', ?, 'e', 'w', 1, 1, 'x', 'x')",
                        (task_id,))
    store._conn.commit()
    assert goals.escalate_failed_tasks(goal.id) == ()
    assert store.get_task(task_id).binding_ref == "codex-bind"


def test_another_binding_of_the_held_model_is_not_a_move(monkeypatch):
    store, control, goals, goal = _launched(monkeypatch)
    task_id = _link(control, goal.id, "T001")["task_id"]
    _hold(store, control, task_id)
    same = dict(ALTERNATIVE, binding_ref="codex-via-magpie", model_id="codex/gpt-6.1-sol", tier=4)
    goals.task_resolver = _resolver(same, [])
    assert goals.escalate_failed_tasks(goal.id) == ()
    # Not marked as rerouted: a genuinely different model can still be chosen later.
    goals.task_resolver = _resolver(ALTERNATIVE, [])
    [moved] = goals.escalate_failed_tasks(goal.id)
    assert moved["to_binding"] == "kimi-bind"


def test_native_target_needs_an_exact_launch_base(monkeypatch):
    native = dict(ALTERNATIVE, binding_ref="claude-bind", executor_kind="claude_code", model_id="claude-opus", tier=5)
    store, control, goals, goal = _launched(monkeypatch)  # no checks: launch froze no base
    task_id = _link(control, goal.id, "T001")["task_id"]
    _hold(store, control, task_id)
    goals.task_resolver = _resolver(native, [])
    assert goals.escalate_failed_tasks(goal.id) == ()
    assert store.get_task(task_id).binding_ref == "codex-bind"
    checks = [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["tests/test_x.py"]}]
    store, control, goals, goal = _launched(monkeypatch, checks=checks)
    task_id = _link(control, goal.id, "T001")["task_id"]
    _hold(store, control, task_id)
    goals.task_resolver = _resolver(native, [])
    [moved] = goals.escalate_failed_tasks(goal.id)
    task = store.get_task(task_id)
    assert moved["to_binding"] == "claude-bind" and task.executor_kind == "claude_code" and len(task.branch) == 40


def test_coordinator_offers_fully_held_goals_to_the_rerouter(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator
    store, control, goals, goal = _launched(monkeypatch)
    rerouted = []
    def held(task):
        raise TaskStoreError("QUOTA_WAIT:2026-10-21T09:16:37Z")
    coordinator = UnattendedCoordinator(store=store, control_store=control,
        autonomy=SimpleNamespace(authorize=lambda **kwargs: True), router=SimpleNamespace(),
        workspace_root=tmp_path, quota_preparer=held, quota_rerouter=rerouted.append)
    assert coordinator.tick() == 0
    assert rerouted == [goal.id]


# --- #1596: liveness cool-down on a stalled binding, derived from its attempt rows -------

from datetime import datetime, timezone  # noqa: E402

from reverse_agent.platform_v1 import quota_guard  # noqa: E402

NOW = 1_800_000_000.0
MIN = 60


def _stall(at):
    return {"status": "FAILED", "failure_classification": "executor_stalled", "at": at}


def _ok(at):
    return {"status": "READY_FOR_REVIEW", "failure_classification": "", "at": at}


def test_one_stall_cools_the_binding_down_for_the_base_time_then_expires():
    hold = quota_guard.liveness_cooldown([_stall(NOW - 5 * MIN)], now=NOW)
    assert hold["reason"] == "liveness_cooldown" and hold["stalls"] == 1
    assert hold["seconds"] == quota_guard.LIVENESS_COOLDOWN_SECONDS == 15 * MIN
    assert hold["until"] == NOW + 10 * MIN
    assert quota_guard.liveness_cooldown([_stall(NOW - 5 * MIN)], now=NOW + 10 * MIN) is None  # expired


def test_repeated_stalls_lengthen_the_cooldown_up_to_the_cap():
    seconds = [quota_guard.liveness_cooldown([_stall(NOW - i) for i in range(n)], now=NOW)["seconds"]
               for n in range(1, 7)]
    assert seconds == [15 * MIN, 30 * MIN, 60 * MIN, 120 * MIN, 120 * MIN, 120 * MIN]
    assert quota_guard.LIVENESS_COOLDOWN_MAX_SECONDS == 120 * MIN


def test_a_success_clears_earlier_stalls_and_other_failures_do_not_count():
    assert quota_guard.liveness_cooldown([_ok(NOW - MIN), _stall(NOW - 2 * MIN)], now=NOW) is None
    # A stall after the success counts alone; the stalls before it are cleared.
    hold = quota_guard.liveness_cooldown([_stall(NOW - MIN), _ok(NOW - 2 * MIN), _stall(NOW - 3 * MIN)], now=NOW)
    assert hold["stalls"] == 1
    other = {"status": "FAILED", "failure_classification": "deterministic_validation_failure", "at": NOW - MIN}
    assert quota_guard.liveness_cooldown([other], now=NOW) is None
    assert quota_guard.liveness_cooldown([other, _stall(NOW - 2 * MIN)], now=NOW)["stalls"] == 1
    # Stalls older than the look-back are history, not a reason to grow the cool-down.
    old = NOW - quota_guard.LIVENESS_LOOKBACK_SECONDS - 1
    assert quota_guard.liveness_cooldown([_stall(NOW - MIN), _stall(old)], now=NOW)["stalls"] == 1


def _iso(at):
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_host_hold_comes_from_task_rows_and_routes_other_goals_away(monkeypatch, tmp_path):
    """No second ledger: the hold is read from the binding's attempts, like a limit-hit hold."""
    from test_model_router import fixture_host
    from reverse_agent.platform_v1 import trusted_host
    from reverse_agent.platform_v1.goal_service import PlannedTask
    from reverse_agent.platform_v1.run_store import TaskStore
    host = fixture_host(monkeypatch, tmp_path)
    monkeypatch.delattr(host, "_quota_check")  # the real check, with the real hold
    monkeypatch.setattr(host, "_limit_hit_until", lambda connection, binding=None: None)
    host._task_store = TaskStore(":memory:")
    clock = {"now": NOW}
    monkeypatch.setattr(trusted_host.time, "time", lambda: clock["now"])

    def attempt(binding, status, classification, at):
        task = host._task_store.create_task(title="attempt", binding_ref=binding, executor_kind="opencode")
        host._task_store._conn.execute(
            "UPDATE tasks SET status=?, failure_classification=?, updated_at=? WHERE id=?",
            (status, classification, _iso(at), task.id))
        host._task_store._conn.commit()

    task = PlannedTask("T009", "another goal", "i", difficulty=2)
    assert host._resolve_task_model(task)["binding_ref"] == "cheap"
    attempt("cheap", "FAILED", "executor_stalled", NOW - MIN)
    verdict = host._quota_check(host._store.get_binding_public("cheap"))
    assert verdict["decision"] == "switch" and verdict["reason"] == "liveness_cooldown"
    assert verdict["until"] == _iso(NOW - MIN + 15 * MIN) and verdict["stalls"] == 1
    # Another goal now avoids the cooling binding and the decision records why.
    result = host._resolve_task_model(task)
    assert result["binding_ref"] != "cheap"
    assert any(row["binding_id"] == "cheap" and row["filter"] == "liveness_cooldown"
               for row in result["excluded_candidates"])
    # It expires on the fake clock ...
    clock["now"] = NOW + 15 * MIN
    assert host._quota_check(host._store.get_binding_public("cheap")) is None
    assert host._resolve_task_model(task)["binding_ref"] == "cheap"
    # ... and a successful attempt on the binding clears a fresh one at once.
    attempt("cheap", "FAILED", "executor_stalled", NOW + 15 * MIN)
    assert host._quota_check(host._store.get_binding_public("cheap"))["reason"] == "liveness_cooldown"
    attempt("cheap", "READY_FOR_REVIEW", "", NOW + 15 * MIN + 1)
    clock["now"] = NOW + 15 * MIN + 2
    assert host._quota_check(host._store.get_binding_public("cheap")) is None


def _stall_host(monkeypatch, tmp_path):
    from test_model_router import fixture_host
    from reverse_agent.platform_v1 import trusted_host
    from reverse_agent.platform_v1.run_store import TaskStore
    host = fixture_host(monkeypatch, tmp_path)
    monkeypatch.delattr(host, "_quota_check")
    monkeypatch.setattr(host, "_limit_hit_until", lambda connection, binding=None: None)
    host._task_store = TaskStore(":memory:")
    monkeypatch.setattr(trusted_host.time, "time", lambda: NOW)

    def attempt(binding, status="FAILED", classification="executor_stalled", at=NOW - MIN):
        task = host._task_store.create_task(title="attempt", binding_ref=binding, executor_kind="opencode")
        host._task_store._conn.execute("UPDATE tasks SET status=?, failure_classification=?, updated_at=? WHERE id=?",
                                       (status, classification, _iso(at), task.id))
        host._task_store._conn.commit()
    return host, attempt


def test_a_cooldown_never_masks_real_quota_exhaustion(monkeypatch, tmp_path):
    from reverse_agent.platform_v1.goal_service import PlannedTask
    host, attempt = _stall_host(monkeypatch, tmp_path)
    verdicts = {"cheap": {"decision": "switch", "reason": "observed_exhausted", "provider": "fixture", "window": "5h"}}
    monkeypatch.setattr(quota_guard, "check", lambda connection, quotas, need: verdicts.get("current"))
    binding = host._store.get_binding_public("cheap")
    attempt("cheap")
    verdicts["current"] = verdicts["cheap"]
    exhausted = host._quota_check(binding)
    assert exhausted["reason"] == "observed_exhausted"  # exactly the verdict main returns, stall or not
    # Router: excluded as exhausted, never offered as a cooling fallback.
    monkeypatch.setattr(host, "_quota_check", lambda b: exhausted if b["binding_id"] == "cheap" else None)
    result = host._resolve_task_model(PlannedTask("T001", "t", "i", difficulty=2))
    assert result["binding_ref"] != "cheap"
    assert any(row["binding_id"] == "cheap" and row["filter"] == "quota_exhausted"
               for row in result["excluded_candidates"])
    # Role guard: still refuses with no alternative instead of warning and running.
    monkeypatch.setattr(host, "_runnable_bindings", lambda: {"cheap"})
    with pytest.raises(TaskStoreError, match="quota_exhausted:observed_exhausted:no_alternative"):
        host._quota_guarded("simple", "opencode", "cheap", {})
    monkeypatch.undo()
    # Only an ok/warn account verdict is replaced by the cool-down, which keeps it.
    host, attempt = _stall_host(monkeypatch, tmp_path)
    attempt("cheap")
    warn = {"decision": "warn", "reason": "pessimistic_insufficient", "window": "weekly"}
    monkeypatch.setattr(quota_guard, "check", lambda connection, quotas, need: warn)
    cooling = host._quota_check(host._store.get_binding_public("cheap"))
    assert cooling["reason"] == "liveness_cooldown" and cooling["quota_verdict"]["reason"] == "pessimistic_insufficient"


def test_a_stall_cools_its_whole_upstream_like_a_limit_hit_hold(monkeypatch, tmp_path):
    host, attempt = _stall_host(monkeypatch, tmp_path)
    gateway = {"connection_id": "magpie", "base_url": "http://127.0.0.1:3425/v1"}
    account = {"connection_id": "acct-a", "base_url": "https://a.invalid", "account_ref": "team"}
    account_b = {"connection_id": "acct-b", "base_url": "https://b.invalid", "account_ref": "team"}
    bindings = [{"binding_id": "m3", "connection_id": "magpie", "model_id": "minimax/m3"},
                {"binding_id": "m3-fast", "connection_id": "magpie", "model_id": "minimax/m3-fast"},
                {"binding_id": "glm", "connection_id": "magpie", "model_id": "zai/glm-5.3"},
                {"binding_id": "a1", "connection_id": "acct-a", "model_id": "x"},
                {"binding_id": "b1", "connection_id": "acct-b", "model_id": "y"}]
    monkeypatch.delenv("REVERSE_AGENT_MAGPIE_URL", raising=False)
    monkeypatch.setattr(host._store, "list_connections_public", lambda: [gateway, account, account_b])
    monkeypatch.setattr(host._store, "list_bindings_public", lambda: bindings)
    attempt("m3")
    attempt("a1")
    cooled = {b["binding_id"] for b in bindings if host._liveness_cooldown(b)}
    # Siblings on the stalled gateway upstream and on the stalled account cool too; other upstreams do not.
    assert cooled == {"m3", "m3-fast", "a1", "b1"}
    assert host._liveness_cooldown(bindings[1])["upstream"] == "gateway:magpie:minimax"
    # A success on any binding of that upstream clears it.
    attempt("m3-fast", status="READY_FOR_REVIEW", classification="", at=NOW - 1)
    assert host._liveness_cooldown(bindings[0]) is None


def test_a_stall_on_one_magpie_group_cools_no_other_group_or_binding(monkeypatch, tmp_path):
    """Owner decision 2026-11-17: each group/* id is its own upstream on the gateway."""
    host, attempt = _stall_host(monkeypatch, tmp_path)
    gateway = {"connection_id": "magpie", "base_url": "http://127.0.0.1:3425/v1", "auth_method": "none"}
    bindings = [{"binding_id": "g-glm", "connection_id": "magpie", "model_id": "group/nerelan-glm-5-3"},
                {"binding_id": "g-kimi", "connection_id": "magpie", "model_id": "group/nerelan-kimi"},
                {"binding_id": "glm", "connection_id": "magpie", "model_id": "trae-cn/glm-5.3"}]
    monkeypatch.delenv("REVERSE_AGENT_MAGPIE_URL", raising=False)
    monkeypatch.setattr(host._store, "list_connections_public", lambda: [gateway])
    monkeypatch.setattr(host._store, "list_bindings_public", lambda: bindings)
    attempt("g-glm")
    assert {b["binding_id"] for b in bindings if host._liveness_cooldown(b)} == {"g-glm"}
    assert host._liveness_cooldown(bindings[0])["upstream"] == "gateway:magpie:group:nerelan-glm-5-3"


def test_cooldown_reads_the_task_table_once_per_routing_pass(monkeypatch, tmp_path):
    """~170 bindings and ~20k task rows: one indexed query, well under 250 ms."""
    import time as real_time
    host, _ = _stall_host(monkeypatch, tmp_path)
    connections = [{"connection_id": f"c{i}", "base_url": f"https://{i}.invalid"} for i in range(17)]
    bindings = [{"binding_id": f"b{i}", "connection_id": f"c{i % 17}", "model_id": f"m{i}"} for i in range(170)]
    monkeypatch.setattr(host._store, "list_connections_public", lambda: connections)
    monkeypatch.setattr(host._store, "list_bindings_public", lambda: bindings)
    conn = host._task_store._conn
    template = conn.execute("SELECT * FROM tasks LIMIT 0").description
    columns = [d[0] for d in template]
    seed = host._task_store.create_task(title="seed", binding_ref="b0", executor_kind="opencode")
    row = dict(zip(columns, conn.execute("SELECT * FROM tasks WHERE id=?", (seed.id,)).fetchone()))
    rows = []
    for i in range(20_000):
        recent = i % 10 == 0  # most history is older than the look-back
        rows.append(tuple({**row, "id": f"t{i}", "execution_id": f"e{i}", "idempotency_key": f"k{i}",
                           "binding_ref": f"b{i % 170}", "status": "FAILED" if i % 50 else "READY_FOR_REVIEW",
                           "failure_classification": "executor_stalled" if i % 50 else "",
                           "updated_at": _iso(NOW - (i % 600) * 60 - (0 if i % 50 else 43200) if recent
                                             else NOW - 3 * 86400 - i)}[c]
                          for c in columns))
    conn.executemany(f"INSERT INTO tasks ({','.join(columns)}) VALUES ({','.join('?' * len(columns))})", rows)
    conn.commit()
    assert {r[1] for r in conn.execute("PRAGMA index_list(tasks)")} >= {"idx_tasks_binding_updated", "idx_tasks_updated"}
    queries = []
    conn.set_trace_callback(lambda sql: queries.append(sql) if "FROM tasks" in sql else None)
    try:
        started = real_time.perf_counter()
        holds = [host._liveness_cooldown(b) for b in bindings]
        elapsed = real_time.perf_counter() - started
    finally:
        conn.set_trace_callback(None)
    assert len(queries) == 1
    # The one-query assertion is the guard. The wall-clock bound only catches a
    # pathological per-binding scan; 0.25 s failed twice on shared CI (0.27 s).
    assert elapsed < 2.0, elapsed
    assert len(holds) == 170 and any(holds)
    plan = " ".join(str(r[-1]) for r in conn.execute(
        "EXPLAIN QUERY PLAN SELECT binding_ref FROM tasks WHERE updated_at >= 'x' "
        "AND status IN ('FAILED', 'READY_FOR_REVIEW') AND binding_ref != ''"))
    assert "idx_tasks_updated" in plan


@pytest.mark.parametrize("classification", ["model_review_abandoned_no_reply", "api_error_429",
                                            "server_session_error", "network_provider_failure",
                                            "MODEL_UNAVAILABLE", "MODEL_UNAVAILABLE:model_not_supported"])
def test_a_route_fault_cools_the_pool_down_like_a_stall(classification):
    # #1533: a pool that did not serve the attempt is avoided for a while, so
    # routing stops choosing a free pool that keeps failing. MODEL_UNAVAILABLE
    # (and its durable "<marker>" form) is the upstream refusing the attempt (#1871).
    fault = {"status": "FAILED", "failure_classification": classification, "at": NOW - MIN}
    hold = quota_guard.liveness_cooldown([fault], now=NOW)
    assert hold is not None and hold["stalls"] == 1
    assert quota_guard.liveness_cooldown([_ok(NOW), fault], now=NOW) is None
    # Stall-specific retry rules keep their own, narrower set.
    assert classification not in quota_guard.LIVENESS_STALL_CLASSES


def test_a_parked_budget_attempt_still_cools_its_pool(monkeypatch, tmp_path):
    """#1871: a routing-retry-budget park still counts as its parked attempt."""
    host, attempt = _stall_host(monkeypatch, tmp_path)

    def park(binding, attempt_class):
        task = host._task_store.create_task(title="parked", binding_ref=binding, executor_kind="opencode")
        host._task_store._conn.execute(
            "UPDATE tasks SET status='BLOCKED', failure_classification='routing_retry_budget_exhausted', "
            "failure_detail=?, updated_at=? WHERE id=?",
            (json.dumps({"reason": "routing_retry_budget_exhausted", "attempt_classification": attempt_class}),
             _iso(NOW - MIN), task.id))
        host._task_store._conn.commit()

    park("cheap", "MODEL_UNAVAILABLE:model_not_supported")
    verdict = host._quota_check(host._store.get_binding_public("cheap"))
    assert verdict["reason"] == "liveness_cooldown" and verdict["stalls"] == 1
    # A later success on the binding still clears the parked attempt's fault.
    attempt("cheap", status="READY_FOR_REVIEW", classification="", at=NOW - 1)
    assert host._quota_check(host._store.get_binding_public("cheap")) is None

    host, _ = _stall_host(monkeypatch, tmp_path)

    def park_raw(binding, *, classification="routing_retry_budget_exhausted", detail):
        task = host._task_store.create_task(title="parked", binding_ref=binding, executor_kind="opencode")
        host._task_store._conn.execute(
            "UPDATE tasks SET status='BLOCKED', failure_classification=?, failure_detail=?, updated_at=? WHERE id=?",
            (classification, json.dumps(detail), _iso(NOW - MIN), task.id))
        host._task_store._conn.commit()

    park_raw("cheap", detail={"reason": "routing_retry_budget_exhausted"})
    assert host._quota_check(host._store.get_binding_public("cheap")) is None  # no attempt class recorded
    park_raw("cheap", classification="policy_blocked", detail={"reason": "policy_blocked"})
    assert host._quota_check(host._store.get_binding_public("cheap")) is None  # not a budget park


def test_a_parked_budget_attempt_keeps_its_availability_evidence(monkeypatch, tmp_path):
    """#1871: parking must not erase the parked attempt's own availability evidence."""
    import time
    from test_model_router import fixture_host
    from reverse_agent.platform_v1.model_availability import AvailabilityCache
    from reverse_agent.platform_v1.run_store import TaskStore
    host = fixture_host(monkeypatch, tmp_path)
    monkeypatch.delattr(host, "_routing_availability")
    host._availability_cache = AvailabilityCache()
    host._task_store = TaskStore(":memory:")
    for binding_id in ("blocked", "other-block"):
        host._store.upsert_binding({"binding_id": binding_id, "name": binding_id, "executor_id": "opencode",
                                    "connection_id": "free-api", "model_id": "flash-lite", "enabled": True})

    def park(binding, *, classification="routing_retry_budget_exhausted", detail):
        task = host._task_store.create_task(title="parked", binding_ref=binding, executor_kind="opencode")
        host._task_store._conn.execute(
            "UPDATE tasks SET status='BLOCKED', failure_classification=?, failure_detail=?, updated_at=? WHERE id=?",
            (classification, json.dumps(detail), _iso(time.time() - 60), task.id))
        host._task_store._conn.commit()

    park("cheap", detail={"reason": "routing_retry_budget_exhausted",
                          "attempt_classification": "MODEL_UNAVAILABLE:model_not_supported"})
    park("mid", detail={"reason": "routing_retry_budget_exhausted", "attempt_classification": "MODEL_REFUSED"})
    park("blocked", detail={"reason": "routing_retry_budget_exhausted"})  # no attempt class recorded
    park("other-block", classification="policy_blocked", detail={"reason": "policy_blocked"})

    def verdict(binding_id):
        binding = host._store.get_binding_public(binding_id)
        connection = host._store.get_connection_public(binding["connection_id"])
        return host._routing_availability(binding, connection, allow_paid=False, cost_class="free",
                                          probe_allowed=False)

    unavailable = verdict("cheap")
    assert (unavailable["state"], unavailable["reason"]) == ("UNAVAILABLE", "model_not_supported")
    assert verdict("mid")["state"] == "AVAILABLE"  # a parked refusal is still success evidence
    for binding_id in ("blocked", "other-block"):
        result = verdict(binding_id)
        assert (result["state"], result["reason"]) == ("UNKNOWN", "unverified")


def test_a_parked_attempt_replays_at_its_own_failure_time(monkeypatch, tmp_path):
    """#1876 review: parking later must not let an old failure override a newer success."""
    import time
    from test_model_router import fixture_host
    from reverse_agent.platform_v1.model_availability import AvailabilityCache
    from reverse_agent.platform_v1.run_store import TaskStore
    host = fixture_host(monkeypatch, tmp_path)
    monkeypatch.delattr(host, "_routing_availability")
    host._availability_cache = AvailabilityCache()
    host._task_store = TaskStore(":memory:")
    now = time.time()

    def row(*, status, classification="", detail="", updated, failed=""):
        task = host._task_store.create_task(title="attempt", binding_ref="cheap", executor_kind="opencode")
        host._task_store._conn.execute(
            "UPDATE tasks SET status=?, failure_classification=?, failure_detail=?, updated_at=?, failure_at=? "
            "WHERE id=?", (status, classification, detail, _iso(updated), _iso(failed) if failed else "", task.id))
        host._task_store._conn.commit()

    parked = json.dumps({"reason": "routing_retry_budget_exhausted",
                         "attempt_classification": "MODEL_UNAVAILABLE:model_not_supported"})
    # The attempt failed at now-300, a newer task succeeded at now-120, the park landed at now-60.
    row(status="BLOCKED", classification="routing_retry_budget_exhausted", detail=parked,
        updated=now - 60, failed=now - 300)
    row(status="COMPLETED", updated=now - 120)
    binding = host._store.get_binding_public("cheap")
    connection = host._store.get_connection_public(binding["connection_id"])
    history = host._routing_availability_history()["cheap"]
    assert [item["status"] for item in history] == ["BLOCKED", "COMPLETED"]  # oldest first
    assert history[0]["updated_at"] == _iso(now - 300)
    result = host._routing_availability(binding, connection, allow_paid=False, cost_class="free",
                                        probe_allowed=False)
    assert result["state"] == "AVAILABLE"


def test_parking_keeps_the_attempt_class_for_the_next_route(monkeypatch, tmp_path):
    """#1871 end to end: a parked MODEL_UNAVAILABLE attempt still rests its binding."""
    import time
    from test_model_router import fixture_host
    from tests.platform_v1.test_agent_team import _team, _window_payload
    from reverse_agent.platform_v1.model_availability import AvailabilityCache, observation
    host = fixture_host(monkeypatch, tmp_path)
    monkeypatch.delattr(host, "_routing_availability")
    store, control, autonomy, goals = _team(monkeypatch, {})
    host._task_store = store
    host._availability_cache = AvailabilityCache()
    for row in host._store.list_bindings_public():
        connection = host._store.get_connection_public(row["connection_id"])
        host._availability_cache.remember(row, connection, observation(now=time.time() - 10, success=True))
    goals.task_resolver = host._resolve_task_model
    goal = goals.create({"objective": "Authorized work", "repository": "dddd2024/Nerelan",
        "idempotency_key": "parked-evidence", "executor_kind": "opencode", "orchestration_mode": "agent_team"})
    goals.plan(goal.id, expected_revision=1, tasks=[{"id": "T1", "title": "Edit", "instruction": "Edit", "difficulty": 2}])
    goals.approve(goal.id, expected_revision=1)
    goals.launch(goal.id, expected_revision=1,
                 window_id=autonomy.activate({**_window_payload(goal.repository), "max_retries": 0}).id)
    task = store.get_task(control.list_goal_tasks(goal.id)[0]["task_id"])
    assert task.binding_ref == "cheap"
    store._conn.execute("UPDATE tasks SET status='FAILED', "
                        "failure_classification='MODEL_UNAVAILABLE:model_not_supported' WHERE id=?", (task.id,))
    store._conn.commit()
    assert not goals.escalate_failed_tasks(goal.id)  # the budget is spent: parked, not retried
    parked = store.get_task(task.id)
    assert (parked.status, parked.failure_classification) == ("BLOCKED", "routing_retry_budget_exhausted")
    assert json.loads(parked.failure_detail)["attempt_classification"] == "MODEL_UNAVAILABLE:model_not_supported"
    # The park did not erase the evidence: the next routing still rests the binding.
    result = host._resolve_task_model(goals._normalize_task(control.get_goal(goal.id).tasks[0], seq=0),
                                      goal=control.get_goal(goal.id), probe_availability=False)
    assert result["binding_ref"] != "cheap"
    assert any(row["binding_id"] == "cheap" and row["filter"] == "availability:model_not_supported"
               for row in result["excluded_candidates"])


# --- #1533: shared-pool refusals before claim feed the same reroute ----------------------

def _pool_selected(store, task_id, *, binding="codex-bind", tier=4):
    store._conn.execute("UPDATE tasks SET binding_ref=?, executor_kind='codex' WHERE id=?", (binding, task_id))
    store._conn.commit()
    store.add_event(task_id, event_type="MODEL_SELECTED", title="Model selected", description=binding,
                    metadata={"binding_ref": binding, "tier": tier, "model_id": "gpt-6.1-sol", "reason": "cheapest"})


def test_pool_concurrency_refusal_before_claim_lets_the_task_move(monkeypatch):
    store, control, goals, goal = _launched(monkeypatch, role="coder")
    task_id = _link(control, goal.id, "T001")["task_id"]
    _pool_selected(store, task_id)
    goals.task_resolver = _resolver(ALTERNATIVE, [])
    assert control.quota_hold(task_id) is None and goals.escalate_failed_tasks(goal.id) == ()
    control.note_dispatch_hold(task_id, binding_ref="codex-bind",
        verdict={"decision": "quota_wait", "reason": "pool_concurrency_limit", "pool": "codex", "used": 1, "cap": 1})
    assert control.quota_hold(task_id)["reason"] == "pool_concurrency_limit"
    [moved] = goals.escalate_failed_tasks(goal.id)
    assert moved["to_binding"] == "kimi-bind"
    latest = [e for e in store.get_events(task_id) if e.type == "MODEL_SELECTED"][-1]
    assert latest.metadata["hold"]["reason"] == "pool_concurrency_limit"
    assert control.quota_hold(task_id) is None  # the hold named the old binding


def test_pool_rate_hold_moves_only_after_lasting_its_window_and_expires(monkeypatch):
    store, control, goals, goal = _launched(monkeypatch, role="coder")
    task_id = _link(control, goal.id, "T001")["task_id"]
    _pool_selected(store, task_id)
    verdict = {"decision": "quota_wait", "reason": "pool_rpm_limit", "pool": "codex", "used": 2, "cap": 2}
    control.note_dispatch_hold(task_id, binding_ref="codex-bind", verdict=verdict, now=1000.0)
    control.note_dispatch_hold(task_id, binding_ref="codex-bind", verdict=verdict, now=1030.0)
    with control._lock:
        assert control._dispatch_hold_locked(task_id, now=1030.0) is None  # shorter than one rate window
        assert control._dispatch_hold_locked(task_id, now=1061.0)["held_seconds"] == 61.0
        assert control._dispatch_hold_locked(task_id, now=1151.0) is None  # not refused again for 120 s
    # Another binding's refusal restarts the clock: it is a different pool.
    control.note_dispatch_hold(task_id, binding_ref="other", verdict=verdict, now=1100.0)
    with control._lock:
        assert control._dispatch_hold_locked(task_id, now=1100.0) is None


def test_host_pool_refusal_records_a_hold_and_counts_rate_only_after_claim(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator
    store, control, goals, goal = _launched(monkeypatch)
    task_id = _link(control, goal.id, "T001")["task_id"]
    settled = []
    def refuse(task):
        raise TaskStoreError("QUOTA_WAIT:pool_concurrency_limit:kimi:1/1")
    coordinator = UnattendedCoordinator(store=store, control_store=control,
        autonomy=SimpleNamespace(authorize=lambda **kwargs: True), router=SimpleNamespace(),
        workspace_root=tmp_path, quota_preparer=refuse, quota_rerouter=lambda goal_id: None,
        dispatch_settler=lambda tid, claimed: settled.append((tid, claimed)))
    assert coordinator.tick() == 0
    assert settled == [(task_id, False)]


def test_coordinator_settles_a_committed_claim_as_claimed(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator
    store, control, goals, goal = _launched(monkeypatch)
    task_id = _link(control, goal.id, "T001")["task_id"]
    settled = []
    coordinator = UnattendedCoordinator(store=store, control_store=control,
        autonomy=SimpleNamespace(authorize=lambda **kwargs: True), router=SimpleNamespace(),
        workspace_root=tmp_path, quota_preparer=lambda task: None, quota_rerouter=lambda goal_id: None,
        dispatch_settler=lambda tid, claimed: settled.append((tid, claimed)))
    monkeypatch.setattr(coordinator, "_begin_dispatch", lambda **kwargs: False)  # stop before any executor
    coordinator.tick()
    assert settled == [(task_id, True)]


def _stalled_attempt(store, goals, monkeypatch, plan_task_id, binding):
    stalled = store.create_task(title="earlier attempt", executor_kind="opencode", binding_ref=binding)
    store._conn.execute("UPDATE tasks SET status='FAILED', failure_classification='executor_stalled' WHERE id=?", (stalled.id,))
    store._conn.commit()
    monkeypatch.setattr(goals, "_escalations", lambda goal_id: [
        {"plan_task_id": plan_task_id, "from_task_id": stalled.id, "reason": "host_retry:executor_stalled:rerouted"}])


def test_quota_reroute_never_returns_a_step_to_a_binding_it_stalled_on(monkeypatch):
    # #1597 live, 2026-11-28 07:11Z: a held Opus attempt was quota-rerouted back onto the
    # trae binding the same step had stalled on 15 min earlier, and stalled there again.
    store, control, goals, goal = _launched(monkeypatch, role="coder")
    task_id = _link(control, goal.id, "T001")["task_id"]
    _hold(store, control, task_id, tier=5)
    _stalled_attempt(store, goals, monkeypatch, "T001", "kimi-bind")
    calls = []
    goals.task_resolver = _resolver(ALTERNATIVE, calls)  # the router still offers the stalled one
    assert goals.escalate_failed_tasks(goal.id) == ()
    assert calls[0][3]["avoid_bindings"] == ("kimi-bind",) and calls[0][3]["stall_tier"] == 3
    assert store.get_task(task_id).binding_ref == "codex-bind"
    other = dict(ALTERNATIVE, binding_ref="glm-bind", model_id="glm-5.3")
    goals.task_resolver = _resolver(other, [])
    [moved] = goals.escalate_failed_tasks(goal.id)
    assert moved["to_binding"] == "glm-bind"


def test_persistent_route_faults_across_days_cool_the_path_for_up_to_a_day():
    hour = 60 * MIN
    # Six route faults since the last success, spread over three days: the last one 6 h ago.
    faults = [_stall(NOW - 6 * hour - i * 12 * hour) for i in range(6)]
    hold = quota_guard.liveness_cooldown(faults, now=NOW)
    assert hold["persistent_faults"] == 6 and hold["stalls"] == 2
    assert hold["seconds"] == 15 * MIN * 2 ** 5 and hold["until"] == NOW + 2 * hour
    # More faults grow it to the day cap, never beyond, and it still lapses.
    many = [_stall(NOW - 6 * hour - i * 3 * hour) for i in range(12)]
    assert quota_guard.liveness_cooldown(many, now=NOW)["seconds"] == quota_guard.PERSISTENT_FAULT_MAX_SECONDS
    assert quota_guard.liveness_cooldown(many, now=NOW + 19 * hour) is None


def test_a_persistent_streak_is_cleared_by_one_success_and_bounded_by_the_week():
    hour = 60 * MIN
    faults = [_stall(NOW - 6 * hour - i * 12 * hour) for i in range(6)]
    assert quota_guard.liveness_cooldown([_ok(NOW - 7 * hour), *faults[1:]], now=NOW) is None or \
        "persistent_faults" not in quota_guard.liveness_cooldown([_ok(NOW - 7 * hour), *faults[1:]], now=NOW)
    week = quota_guard.PERSISTENT_FAULT_LOOKBACK_SECONDS
    old = [_stall(NOW - week - i * hour) for i in range(1, 8)]
    # Faults older than a week are history.
    assert quota_guard.liveness_cooldown(old, now=NOW) is None


def test_a_provider_refusing_the_model_is_a_route_fault():
    refused = {"status": "FAILED", "failure_classification": "MODEL_UNAVAILABLE:model_not_supported", "at": NOW - MIN}
    assert quota_guard.liveness_cooldown([refused], now=NOW)["stalls"] == 1
    assert quota_guard.is_route_fault("MODEL_UNAVAILABLE:model_not_supported")
    assert not quota_guard.is_route_fault("deterministic_validation_failure")


def test_an_aging_burst_never_revives_an_expired_hold():
    hour = 60 * MIN
    # Eight faults within ten hours: the ordinary 2 h hold after the last one.
    burst = [_stall(NOW - i * (10 * hour / 7)) for i in range(8)]
    assert "persistent_faults" not in quota_guard.liveness_cooldown(burst, now=NOW)
    for later in (13 * hour, 23 * hour, 25 * hour, 34 * hour):
        assert quota_guard.liveness_cooldown(burst, now=NOW + later) is None


def _refusal_host(monkeypatch, tmp_path):
    from test_model_router import fixture_host
    from reverse_agent.platform_v1.model_availability import AvailabilityCache
    from reverse_agent.platform_v1.run_store import TaskStore
    monkeypatch.delenv("REVERSE_AGENT_MAGPIE_URL", raising=False)
    host = fixture_host(monkeypatch, tmp_path)
    monkeypatch.delattr(host, "_routing_availability")
    host._availability_cache = AvailabilityCache()
    host._task_store = TaskStore(":memory:")
    # One Magpie gateway route driven through two agents, as group sync builds them.
    host._store.upsert_connection({"connection_id": "magpie", "name": "Magpie",
                                   "base_url": "http://127.0.0.1:3425/v1", "auth_method": "none", "enabled": True,
                                   "executor_provider_id": "openai-compatible", "protocol_family": "openai"})
    for binding_id, executor in (("route", "opencode"), ("route-codex", "codex")):
        host._store.upsert_binding({"binding_id": binding_id, "name": binding_id, "executor_id": executor,
                                    "connection_id": "magpie", "model_id": "group/nerelan-x", "enabled": True})
    # A direct (non-gateway) connection with two bindings of one model: never shared.
    cheap = host._store.get_binding_public("cheap")
    host._store.upsert_binding({"binding_id": "cheap-again", "name": "cheap again", "executor_id": cheap["executor_id"],
                                "connection_id": cheap["connection_id"], "model_id": cheap["model_id"]})
    return host


def _attempt(host, binding_ref, *, status, classification="", detail="", updated):
    task = host._task_store.create_task(title="attempt", binding_ref=binding_ref, executor_kind="opencode")
    host._task_store._conn.execute(
        "UPDATE tasks SET status=?, failure_classification=?, failure_detail=?, updated_at=? WHERE id=?",
        (status, classification, detail, _iso(updated), task.id))
    host._task_store._conn.commit()


def _availability(host, binding_id):
    binding = host._store.get_binding_public(binding_id)
    connection = host._store.get_connection_public(binding["connection_id"])
    return host._routing_availability(binding, connection, allow_paid=False, cost_class="free", probe_allowed=False)


COPILOT_REFUSAL = ("codex_turn_failed: Terminal: stream disconnected before completion: Copilot: The requested "
                   "model is not supported. (HTTP 400, model_not_supported, request id 00000-1)")


def test_a_model_refusal_inside_another_failure_class_rests_the_binding(monkeypatch, tmp_path):
    """#1945: codex_turn_failed carrying a provider 400 'model is not supported' is a refusal."""
    import time
    host = _refusal_host(monkeypatch, tmp_path)
    _attempt(host, "cheap", status="FAILED", classification="codex_turn_failed", detail=COPILOT_REFUSAL,
             updated=time.time() - 30)
    result = _availability(host, "cheap")
    assert (result["state"], result["reason"]) == ("UNAVAILABLE", "model_not_supported")
    assert _availability(host, "cheap-again")["state"] != "UNAVAILABLE"  # not a gateway: not shared


def test_a_gateway_refusal_rests_the_routes_other_agent_bindings(monkeypatch, tmp_path):
    """#1945: through one gateway route the refusal is the upstream's, whatever agent asked."""
    import time
    host = _refusal_host(monkeypatch, tmp_path)
    _attempt(host, "route", status="FAILED", classification="MODEL_UNAVAILABLE:model_not_supported",
             detail="API Error: 400 Copilot: The requested model is not supported.", updated=time.time() - 30)
    assert _availability(host, "route-codex")["state"] == "UNAVAILABLE"
    assert _availability(host, "cheap")["state"] != "UNAVAILABLE"  # another model and connection


def test_a_siblings_own_later_success_outranks_a_shared_refusal(monkeypatch, tmp_path):
    import time
    host = _refusal_host(monkeypatch, tmp_path)
    now = time.time()
    _attempt(host, "route", status="FAILED", classification="codex_turn_failed", detail=COPILOT_REFUSAL,
             updated=now - 120)
    _attempt(host, "route-codex", status="COMPLETED", updated=now - 30)
    assert _availability(host, "route-codex")["state"] == "AVAILABLE"


@pytest.mark.parametrize("classification,detail", [
    ("api_error_429", "429 rate limit"),
    ("codex_turn_failed", "codex_turn_failed: command not allowed by the sandbox policy"),
    # Review of 65e70c9c: the markers inside text that is not a provider answer.
    ("codex_turn_failed", "Tool error: fixture model_not_found.json does not exist"),
    ("deterministic_validation_failure", "AssertionError: expected model_not_found response (HTTP 404)"),
    # Review of e0427ca6: an unrelated 4xx elsewhere in the same tool error.
    ("codex_turn_failed", "Tool error: fixture model_not_found.json missing; HTTP 404 from documentation fetch"),
    ("codex_turn_failed", "HTTP 404 from documentation fetch of model_not_found.json"),
    # Review of 9548b88a: a marker on a later line, or later in prose, after an unrelated 4xx.
    ("codex_turn_failed", "Tool error: HTTP 404 from documentation fetch\n"
     "AssertionError: expected model_not_found response"),
    ("codex_turn_failed", "Tool error: HTTP 404 from documentation fetch; expected model_not_found response"),
])
def test_text_that_is_not_a_provider_refusal_rests_nothing(monkeypatch, tmp_path, classification, detail):
    import time
    host = _refusal_host(monkeypatch, tmp_path)
    _attempt(host, "route", status="FAILED", classification=classification, detail=detail, updated=time.time() - 30)
    assert _availability(host, "route")["state"] != "UNAVAILABLE"
    assert _availability(host, "route-codex")["state"] != "UNAVAILABLE"


@pytest.mark.parametrize("classification", ["model_review_rejected", "model_review_invalid_output", "timeout"])
def test_a_model_written_detail_quoting_a_refusal_rests_nothing(monkeypatch, tmp_path, classification):
    """Review of 537d2124: a reviewer's findings quoting a refusal are not the provider's answer."""
    import time
    host = _refusal_host(monkeypatch, tmp_path)
    detail = (classification + ':[{"line": 1663, "message": "A codex row recording `' + COPILOT_REFUSAL
              + '` is not rested; also API Error: 400 The model is not supported."}]')
    _attempt(host, "route", status="FAILED", classification=classification, detail=detail, updated=time.time() - 30)
    assert _availability(host, "route")["state"] != "UNAVAILABLE"
    assert _availability(host, "route-codex")["state"] != "UNAVAILABLE"


def test_excluding_a_route_binding_excludes_its_agent_variants(tmp_path):
    """#1945: group sync's <binding>-codex / -claude_code variants are the same route."""
    from reverse_agent.platform_v1.routing_inputs import read_overrides
    (tmp_path / "model_routing_overrides.json").write_text(json.dumps({"bindings": {
        "magpie-group-x": {"exclude": True},
        "magpie-group-y": {"exclude": True}, "magpie-group-y-codex": {"exclude": False},
        "magpie-group-z": {"tiers": {"code": 2}},
    }}), encoding="utf-8")
    bindings = read_overrides(tmp_path / "model_setup_state.json")["bindings"]
    assert bindings["magpie-group-x-codex"]["exclude"] is True
    assert bindings["magpie-group-x-claude_code"]["exclude"] is True
    assert bindings["magpie-group-y-codex"]["exclude"] is False  # the Owner's own entry wins
    assert bindings["magpie-group-y-claude_code"]["exclude"] is True
    assert "magpie-group-z-codex" not in bindings
    assert "magpie-group-x-codex-codex" not in bindings


def test_a_bare_model_unavailable_row_is_shared_with_its_siblings(monkeypatch, tmp_path):
    """Review of e0427ca6: execution stores MODEL_UNAVAILABLE with the marker as its detail."""
    import time
    host = _refusal_host(monkeypatch, tmp_path)
    _attempt(host, "route", status="FAILED", classification="MODEL_UNAVAILABLE", detail="model_not_supported",
             updated=time.time() - 30)
    assert _availability(host, "route")["state"] == "UNAVAILABLE"
    assert _availability(host, "route-codex")["state"] == "UNAVAILABLE"


def test_a_gateway_with_its_own_anthropic_endpoint_does_not_share(monkeypatch, tmp_path):
    """Review of e0427ca6: Claude Code uses anthropic_base_url, which may be another upstream."""
    import time
    host = _refusal_host(monkeypatch, tmp_path)
    host._store.upsert_connection({"connection_id": "magpie", "name": "Magpie",
                                   "base_url": "http://127.0.0.1:3425/v1", "auth_method": "api_key",
                                   "api_key": "fixture-key", "enabled": True,
                                   "executor_provider_id": "openai-compatible", "protocol_family": "openai",
                                   "anthropic_base_url": "https://api.example.test/anthropic"})
    _attempt(host, "route-codex", status="FAILED", classification="codex_turn_failed", detail=COPILOT_REFUSAL,
             updated=time.time() - 30)
    assert _availability(host, "route-codex")["state"] == "UNAVAILABLE"
    assert _availability(host, "route")["state"] != "UNAVAILABLE"


@pytest.mark.parametrize("detail,marker", [
    # The provider answers as executors recorded them in the live TaskStore (2026-12-08).
    ("opencode_nonzero:exit=1:executor_nonzero name=APIError status=400 "
     "message=Copilot: The requested model is not supported.", "model_is_not_supported"),
    # Review of 351de443: the diagnostic builder may omit name=.
    ("code=model_not_supported message=The requested model is not supported. status=400", "model_not_supported"),
    # _single_error_diagnostic's own field order (review of 443abf26).
    ("name=APIError message=Copilot: The requested model is not supported. status=400", "model_is_not_supported"),
    ('API Error: 400 {"error": {"type": "invalid_request_error", "message": "The requested model is not supported."}}',
     "model_is_not_supported"),
    ("opencode_nonzero:exit=1 name=APIError status=400 message=WorkBuddy AI: model [gpt-6.1-sol] "
     "is not allowed for user type [personal_free_user]", "not_allowed_for_user_type"),
    ("MODEL_UNAVAILABLE:model_not_supported: API Error: 400 Copilot: The requested model is not supported.",
     "model_is_not_supported"),
    (COPILOT_REFUSAL, "model_not_supported"),
    ('HTTP 404 {"error": {"code": "model_not_found"}}', "model_not_found"),
    # Not a provider answer.
    ("status=404 path=/x model_not_found", None),
    ("AssertionError: expected model_not_found response (HTTP 404)", None),
    # Codex's status-less relay of a provider error body (live row, 2026-12-02).
    ('codex_turn_failed: Terminal: {"error":{"code":null,"message":"Copilot: The requested model is not '
     'supported.","param":null,"type":"invalid_request_error"}}', "model_is_not_supported"),
    ('Terminal: {"error":{"message":"model_not_found in fixture","type":"tool_error"}}', None),
    # Review of 443abf26: prose after a status, and a marker outside the JSON error object.
    ("Tool error: HTTP 404[Not Found] while checking expected model_not_found response", None),
    ('Tool error: HTTP 404 {"error":"documentation page missing","expected":"model_not_found"}', None),
    ("name=APIError message=model_not_found.json missing status=404", None),
    ("name=APIError message=Copilot: The requested model is not supported. status=500", None),
])
def test_model_refusal_error_reads_only_the_provider_answer(detail, marker):
    from reverse_agent.platform_v1.model_availability import model_refusal_error
    assert model_refusal_error(detail) == marker


def test_automatic_reassignment_cannot_return_a_quota_held_step_to_a_denied_binding(monkeypatch):
    store, control, goals, goal = _launched(monkeypatch, role="coder")
    first = _link(control, goal.id, "T001")["task_id"]
    denied = store.get_task(first).binding_ref
    _fail(store, first, classification="MODEL_UNAVAILABLE:model_not_supported")
    control.refresh_goal_status(goal.id)
    goals.task_resolver = _resolver(ALTERNATIVE, [])
    [replacement] = goals.escalate_failed_tasks(goal.id)
    second = replacement["to_task_id"]
    _hold(store, control, second, binding=ALTERNATIVE["binding_ref"])
    goals.task_resolver = _resolver(dict(ALTERNATIVE, binding_ref=denied, model_id="denied"), [])
    assert not goals.reroute_quota_held(goal.id)
    assert store.get_task(second).binding_ref == ALTERNATIVE["binding_ref"]
    assert control.quota_hold(second)
    # An automatic review substitution uses the same atomic update without requiring a hold.
    assert not control.reroute_held_task(second, expected_binding=ALTERNATIVE["binding_ref"],
        binding_ref=denied, executor_kind="opencode", branch="", selection={}, require_hold=False)
    goals.task_resolver = _resolver(dict(ALTERNATIVE, binding_ref="third", model_id="third"), [])
    [moved] = goals.reroute_quota_held(goal.id)
    assert moved["to_binding"] == "third"

    # A different plan step is independent. An explicit retry begins a new automatic chain.
    assert not control.denied_step_binding(_link(control, goal.id, "T002")["task_id"], denied)
    third = store.create_task(title="Explicit retry", repository=goal.repository, executor_kind="opencode", binding_ref=denied)
    control.escalate_goal_task(goal.id, goal_revision=goal.revision, plan_task_id="T001",
        from_task_id=second, to_task_id=third.id, from_role="coder", to_role="coder", reason="owner_retry")
    assert not control.denied_step_binding(third.id, denied)
