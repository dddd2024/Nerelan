"""Planner attempts feed model availability (#1300).

2026-12-10 production: the research campaign's planner picked
``magpie-group-nerelan-deepseek-v4-flash`` for 15 rounds in a row; every run
failed in ~10 s (the group member answered ResourcePoolNoMatchingBinding), and
nothing told routing, because availability was replayed from task rows only.
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1.trusted_host import (
    PLANNER_REPEAT_REASON, PLANNER_REPEAT_TTL_SECONDS, _planner_history_rows)
from tests.platform_v1.test_provider_error_classification import _no_credits_host

BINDING = "openrouter-paid"


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _planning_table(conn) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS platform_goal_planning_usage (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "goal_id TEXT NOT NULL, goal_revision INTEGER NOT NULL DEFAULT 1, executor_kind TEXT NOT NULL DEFAULT '', "
        "binding_ref TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, usage_status TEXT NOT NULL DEFAULT 'unknown', "
        "error TEXT NOT NULL DEFAULT '', wall_seconds REAL, created_at TEXT NOT NULL, "
        "settled_at TEXT NOT NULL DEFAULT '')")


def _attempt(conn, status: str, error: str, at: float, binding: str = BINDING, wall: float = 0.0,
             settled: float | None = None) -> None:
    """One attempt that started at ``at`` and ended at ``settled`` (default: at + wall)."""
    end = at + wall if settled is None else settled
    conn.execute(
        "INSERT INTO platform_goal_planning_usage (goal_id, binding_ref, status, error, wall_seconds, created_at, "
        "settled_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (f"goal-{at}", binding, status, error, wall, _iso(at), _iso(end) if end else ""))
    conn.commit()


def _conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _planning_table(conn)
    return conn


def test_two_binding_failures_in_a_row_hold_the_planner_binding():
    conn = _conn()
    now = time.time()
    _attempt(conn, "FAILED", "executor_nonzero", now - 2000)
    _attempt(conn, "FAILED", "agent_planner_error:codex_model_id_invalid", now - 100)
    rows = _planner_history_rows(conn)[BINDING]
    assert [(r["status"], r["failure_classification"]) for r in rows] == [("FAILED", PLANNER_REPEAT_REASON)]
    assert abs(datetime.fromisoformat(rows[0]["updated_at"].replace("Z", "+00:00")).timestamp() - (now - 100)) < 1


def test_one_failure_is_not_enough_and_a_plan_resets_the_run():
    conn = _conn()
    now = time.time()
    _attempt(conn, "FAILED", "executor_nonzero", now - 3000)
    _attempt(conn, "PLANNED", "", now - 2000)
    _attempt(conn, "FAILED", "executor_nonzero", now - 100)
    rows = _planner_history_rows(conn)[BINDING]
    assert [r["status"] for r in rows] == ["COMPLETED"]


def test_goal_and_plan_text_errors_and_transient_errors_never_count():
    conn = _conn()
    now = time.time()
    for i, error in enumerate(("goal_changed_during_planning", "agent_plan_json_invalid", "invalid_plan_task",
                               "invalid_task_difficulty", "model_review_artifact_input_required",
                               "agent_planner_error:planner_git_failed", "agent_planner_error:ExecutorRuntimeError",
                               "agent_planner_error:executor_timeout")):
        _attempt(conn, "FAILED", error, now - 900 + i)
    assert _planner_history_rows(conn) == {}


def test_excluded_errors_neither_count_nor_break_the_run():
    """Review of 271d1014: timeout, nonzero, nonzero must still hold the binding."""
    conn = _conn()
    now = time.time()
    _attempt(conn, "FAILED", "agent_planner_error:executor_timeout", now - 300)
    _attempt(conn, "FAILED", "executor_nonzero", now - 200)
    _attempt(conn, "FAILED", "invalid_plan_task", now - 150)
    _attempt(conn, "FAILED", "executor_nonzero", now - 100)
    rows = _planner_history_rows(conn)[BINDING]
    assert [r["failure_classification"] for r in rows] == [PLANNER_REPEAT_REASON]


def test_each_attempt_is_stamped_when_it_ended_and_legacy_rows_at_their_start():
    conn = _conn()
    now = time.time()
    _attempt(conn, "FAILED", "executor_nonzero", now - 2000, wall=10)
    _attempt(conn, "FAILED", "executor_nonzero", now - 1000, wall=600)
    row, = _planner_history_rows(conn)[BINDING]
    assert abs(_stamp(row) - (now - 400)) < 1
    _attempt(conn, "PLANNED", "", now - 300, binding="legacy", settled=0)
    legacy, = _planner_history_rows(conn)["legacy"]
    assert abs(_stamp(legacy) - (now - 300)) < 1


def test_only_the_newest_planning_rows_are_read(monkeypatch):
    import reverse_agent.platform_v1.trusted_host as th
    monkeypatch.setattr(th, "PLANNER_HISTORY_ROWS", 2)
    conn = _conn()
    now = time.time()
    _attempt(conn, "FAILED", "executor_nonzero", now - 300)
    _attempt(conn, "FAILED", "executor_nonzero", now - 200)
    _attempt(conn, "PLANNED", "", now - 100, binding="other")
    _attempt(conn, "PLANNED", "", now - 50, binding="other")
    assert set(th._planner_history_rows(conn)) == {"other"}


def test_missing_planning_table_yields_no_evidence():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    assert _planner_history_rows(conn) == {}


def test_routing_reads_the_planner_hold_as_bounded_unavailability(monkeypatch, tmp_path):
    host = _no_credits_host(monkeypatch, tmp_path)
    conn = host._task_store._conn
    _planning_table(conn)
    now = time.time()
    _attempt(conn, "FAILED", "executor_nonzero", now - 1900)
    _attempt(conn, "FAILED", "executor_nonzero", now - 10)
    binding = host._store.get_binding_public(BINDING)
    connection = host._store.get_connection_public("openrouter")
    result = host._routing_availability(binding, connection, allow_paid=True, cost_class="paid_api")
    assert result["state"] == "UNAVAILABLE"
    assert result["reason"] == PLANNER_REPEAT_REASON
    # Held, not excluded for good: the hold expires and the binding is offered again.
    assert abs(result["expires_at"] - (now - 10 + PLANNER_REPEAT_TTL_SECONDS)) < 5


def test_a_later_successful_task_on_the_binding_supersedes_the_planner_hold(monkeypatch, tmp_path):
    host = _no_credits_host(monkeypatch, tmp_path)
    conn = host._task_store._conn
    _planning_table(conn)
    now = time.time()
    _attempt(conn, "FAILED", "executor_nonzero", now - 1900)
    _attempt(conn, "FAILED", "executor_nonzero", now - 1000)
    task = host._task_store.create_task(title="ok", executor_kind="opencode", binding_ref=BINDING)
    conn.execute("UPDATE tasks SET status='COMPLETED', updated_at=? WHERE id=?",
                 (datetime.fromtimestamp(now - 10, timezone.utc).isoformat(), task.id))
    conn.commit()
    binding = host._store.get_binding_public(BINDING)
    connection = host._store.get_connection_public("openrouter")
    result = host._routing_availability(binding, connection, allow_paid=True, cost_class="paid_api")
    assert result["state"] == "AVAILABLE"


def test_mixed_timestamp_formats_replay_in_time_order(monkeypatch, tmp_path):
    """Review of 271d1014: a '+00:00' task row and a 'Z' planner row sort by time, not text."""
    host = _no_credits_host(monkeypatch, tmp_path)
    conn = host._task_store._conn
    _planning_table(conn)
    now = int(time.time()) - 60
    _attempt(conn, "PLANNED", "", now)
    task = host._task_store.create_task(title="t", executor_kind="opencode", binding_ref=BINDING)
    conn.execute("UPDATE tasks SET status='FAILED', failure_classification='api_error_429', updated_at=? WHERE id=?",
                 (datetime.fromtimestamp(now - 0.5, timezone.utc).isoformat(), task.id))
    conn.commit()
    rows = host._routing_availability_history()[BINDING]
    assert [r["status"] for r in rows] == ["FAILED", "COMPLETED"]


def _stamp(row) -> float:
    return datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00")).timestamp()


def test_a_plan_that_ends_after_a_cached_hold_releases_it(monkeypatch, tmp_path):
    """Review of f6c246f7: a later plan must not be skipped as older than the cached hold."""
    host = _no_credits_host(monkeypatch, tmp_path)
    conn = host._task_store._conn
    _planning_table(conn)
    now = time.time()
    _attempt(conn, "FAILED", "executor_nonzero", now - 200, wall=20)
    _attempt(conn, "FAILED", "executor_nonzero", now - 150, wall=30)
    binding = host._store.get_binding_public(BINDING)
    connection = host._store.get_connection_public("openrouter")
    assert host._routing_availability(binding, connection, allow_paid=True,
                                      cost_class="paid_api")["state"] == "UNAVAILABLE"
    _attempt(conn, "PLANNED", "", now - 125, wall=30)  # started before the hold was cached, ended after
    assert host._routing_availability(binding, connection, allow_paid=True,
                                      cost_class="paid_api")["state"] == "AVAILABLE"


def test_the_control_store_records_when_each_attempt_ended():
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.run_store import TaskStore
    control = PlatformControlStore(TaskStore(":memory:"))
    running = control.record_planning_usage("goal-x", goal_revision=1, executor_kind="opencode",
                                            binding_ref=BINDING, status="RUNNING", usage_status="unknown")
    done = control.record_planning_usage("goal-y", goal_revision=1, executor_kind="opencode",
                                         binding_ref=BINDING, status="PLANNED", usage_status="unknown")
    conn = control._conn if hasattr(control, "_conn") else control.store._conn
    settled = dict(conn.execute("SELECT id, settled_at FROM platform_goal_planning_usage").fetchall())
    assert settled[running] == "" and settled[done]
    control.settle_planning_usage(running, executor_kind="opencode", status="FAILED", usage_status="unknown",
                                  error="executor_nonzero", wall_seconds=10.0)
    assert conn.execute("SELECT settled_at FROM platform_goal_planning_usage WHERE id=?", (running,)).fetchone()[0]


def test_a_later_plan_resets_the_run_in_insertion_order():
    conn = _conn()
    now = time.time()
    _attempt(conn, "FAILED", "executor_nonzero", now - 300, wall=250)
    _attempt(conn, "FAILED", "executor_nonzero", now - 280, wall=250)
    _attempt(conn, "PLANNED", "", now - 270)
    assert [r["status"] for r in _planner_history_rows(conn)[BINDING]] == ["COMPLETED"]


def test_a_completed_task_after_the_failures_is_not_overridden(monkeypatch, tmp_path):
    host = _no_credits_host(monkeypatch, tmp_path)
    conn = host._task_store._conn
    _planning_table(conn)
    now = time.time()
    _attempt(conn, "FAILED", "executor_nonzero", now - 400, wall=10)
    _attempt(conn, "FAILED", "executor_nonzero", now - 300, wall=10)
    task = host._task_store.create_task(title="ok", executor_kind="opencode", binding_ref=BINDING)
    conn.execute("UPDATE tasks SET status='COMPLETED', updated_at=? WHERE id=?",
                 (datetime.fromtimestamp(now - 60, timezone.utc).isoformat(), task.id))
    conn.commit()
    binding = host._store.get_binding_public(BINDING)
    connection = host._store.get_connection_public("openrouter")
    for _ in range(3):
        assert host._routing_availability(binding, connection, allow_paid=True,
                                          cost_class="paid_api")["state"] == "AVAILABLE"


def test_opencode_unprefixed_model_failures_count():
    for code in ("MODEL_UNAVAILABLE", "auth_provider_route_failure", "model_provider_unavailable"):
        conn = _conn()
        now = time.time()
        _attempt(conn, "FAILED", code, now - 200)
        _attempt(conn, "FAILED", code, now - 100)
        assert [r["failure_classification"] for r in _planner_history_rows(conn)[BINDING]] == [PLANNER_REPEAT_REASON]


def _quota_retry_host(monkeypatch, tmp_path):
    from test_model_router import fixture_host
    from reverse_agent.platform_v1.run_store import TaskStore
    from reverse_agent.platform_v1.model_availability import AvailabilityCache

    host = fixture_host(monkeypatch, tmp_path)
    host._task_store = TaskStore(db_path=str(tmp_path / "tasks.sqlite3"))
    _planning_table(host._task_store._conn)
    host._store.upsert_connection({"connection_id": "gateway", "name": "Gateway", "provider": "openai-compatible",
                                   "base_url": "http://127.0.0.1:3425/v1", "auth_method": "none"})
    routes = {"m3": "minimax-code/MiniMax-M3", "sibling": "group/m3-flash",
              "glm": "group/glm", "other": "second/MiniMax-M3", "weak": "other/small",
              "paid": "other/paid"}
    for ref, model in routes.items():
        host._store.upsert_binding({"binding_id": ref, "name": ref, "executor_id": "opencode",
                                    "connection_id": "gateway", "model_id": model})
    overrides = {ref: {"cost_class": cost, "tiers": {"research_design": 4}}
                 for ref, cost in (("m3", "free"), ("sibling", "free"), ("glm", "subscription"),
                                   ("other", "subscription"), ("paid", "paid_api"))}
    overrides["weak"] = {"cost_class": "free"}
    policy = {"bindings": overrides, "groups": {
        "group/m3-flash": {"identity": "m3-flash", "members": ["minimax-code/MiniMax-M3.1-Flash"]},
        "group/glm": {"identity": "glm-5.3", "members": ["trae-cn/glm-5.3"]}}}
    (tmp_path / "model_routing_overrides.json").write_text(json.dumps(policy))
    host._store.refresh_executor_availability(lambda: {"opencode": "fixture/opencode"})
    now = time.time()
    host._magpie_provider_accounts = {"minimax-code": ["fixture"]}
    host._magpie_account_readings = {"fixture": {
        "provider": "minimax-code", "account_ref": "fixture", "state": "FRESH", "observed_at": _iso(now - 60),
        "windows": [{"name": "Credits", "used_percent": 100}]}}
    host._availability_cache = AvailabilityCache()
    binding = host._store.get_binding_public("m3")
    connection = host._store.get_connection_public("gateway")
    host._availability_cache.remember(binding, connection, {
        "state": "AVAILABLE", "reason": "verified_request", "observed_at": now - 1800, "expires_at": now + 3600})
    runnable = {"m3", "sibling", "glm", "weak", "paid"}
    monkeypatch.setattr(host, "_runnable_bindings", lambda: runnable)
    goal = SimpleNamespace(id="goal-retry", revision=1)
    conn = host._task_store._conn
    conn.execute("INSERT INTO platform_goal_planning_usage "
                 "(goal_id, goal_revision, executor_kind, binding_ref, status, error, created_at, settled_at) "
                 "VALUES (?, 1, 'opencode', 'm3', 'FAILED', 'quota_exhausted', ?, ?)",
                 (goal.id, _iso(now - 400), _iso(now - 90)))
    conn.commit()
    return host, goal, runnable


def test_planner_quota_retry_reroutes_at_required_tier_or_waits(monkeypatch, tmp_path):
    from reverse_agent.platform_v1.run_store import TaskStoreError
    import random

    host, goal, runnable = _quota_retry_host(monkeypatch, tmp_path)
    try:
        assert host._resolve_agent_role("planner") == ("opencode", "m3")
        monkeypatch.setattr(random, "random", lambda: 0.)
        assert host._resolve_planner_for_goal(goal) == ("opencode", "glm")
        runnable.remove("glm")
        with pytest.raises(TaskStoreError, match="no_runnable_model"):
            host._resolve_planner_for_goal(goal)
        runnable.add("other")  # Same model name on a different upstream can still serve.
        assert host._resolve_planner_for_goal(goal) == ("opencode", "other")
        host._store.put_agent_roster({"roles": {"planner": {"binding_id": "m3", "pin": True}}})
        with pytest.raises(TaskStoreError, match="pinned_model_unavailable"):
            host._resolve_planner_for_goal(goal)
    finally:
        host._task_store._conn.close()


def test_planner_quota_retry_uses_only_the_same_revision_and_a_live_settlement(monkeypatch, tmp_path):
    host, goal, _ = _quota_retry_host(monkeypatch, tmp_path)
    db = host._task_store._conn
    try:
        assert host._resolve_planner_for_goal(SimpleNamespace(id="other", revision=1))[1] == "m3"
        assert host._resolve_planner_for_goal(SimpleNamespace(id=goal.id, revision=2))[1] == "m3"
        now = time.time()
        for status, error, stamp in [
            ("FAILED", "quota_exhausted", ""), ("FAILED", "quota_exhausted", _iso(now - 3601)),
            ("FAILED", "quota_exhausted", _iso(now + 60)), ("RUNNING", "quota_exhausted", _iso(now)),
            ("PLANNED", "", _iso(now)), ("FAILED", "timeout", _iso(now)),
            ("FAILED", "quota_exhausted:host_refusal", _iso(now)),
        ]:
            db.execute("UPDATE platform_goal_planning_usage SET status=?, error=?, settled_at=?",
                       (status, error, stamp))
            assert host._resolve_planner_for_goal(goal)[1] == "m3"
        db.execute("UPDATE platform_goal_planning_usage SET error='quota_exhausted', settled_at=?", (_iso(now - 90),))
        monkeypatch.setattr(host, "_quota_reset_released", lambda ref, when: ref == "m3")
        assert host._resolve_planner_for_goal(goal)[1] == "m3"
    finally:
        db.close()


def test_successive_quota_refusals_do_not_ping_pong_or_survive_a_successful_plan(monkeypatch, tmp_path):
    from reverse_agent.platform_v1.run_store import TaskStoreError
    host, goal, _ = _quota_retry_host(monkeypatch, tmp_path)
    db = host._task_store._conn
    try:
        stamp = _iso(time.time() - 30)
        db.execute("INSERT INTO platform_goal_planning_usage "
                   "(goal_id, binding_ref, status, error, created_at, settled_at) "
                   "VALUES (?, 'glm', 'FAILED', 'quota_exhausted', ?, ?)", (goal.id, stamp, stamp))
        with pytest.raises(TaskStoreError, match="no_runnable_model"):
            host._resolve_planner_for_goal(goal)
        db.execute("UPDATE platform_goal_planning_usage SET status='PLANNED',error='' WHERE binding_ref='glm'")
        assert host._resolve_planner_for_goal(goal)[1] == "m3"
    finally:
        db.close()


def test_planner_refusal_scopes_only_to_a_confirmed_exhausted_account(monkeypatch, tmp_path):
    host, _, _ = _quota_retry_host(monkeypatch, tmp_path)
    try:
        reading = host._magpie_account_readings["fixture"]
        window = reading["windows"][0]
        groups = host._routing_groups()
        held = host._store.get_binding_public("m3")
        sibling = host._store.get_binding_public("sibling")
        connection = host._store.get_connection_public("gateway")

        def shares():
            return host._shares_spent_planner_account(held, connection, sibling, connection, groups, time.time() - 90)

        assert shares()

        def alias_shares(**changes):
            alias = dict(connection, connection_id="alias")
            alias.update(changes)
            return host._shares_spent_planner_account(
                held, connection, dict(sibling, connection_id="alias"), alias, groups, time.time() - 90)

        assert alias_shares(base_url="http://localhost:3425/v1/")
        assert not alias_shares(base_url="http://localhost:3425/other")
        assert not alias_shares(auth_method="api_key")
        assert not alias_shares(account_ref="different")
        window["used_percent"] = 92
        assert not shares()
        window["used_percent"] = 100
        reading["state"] = "STALE"
        assert not shares()
        reading["state"] = "FRESH"
        host._magpie_provider_accounts["minimax-code"].append("another")
        assert not alias_shares()
        assert not shares()
        host._magpie_provider_accounts["minimax-code"].pop()
        groups["group/m3-flash"]["members"].append("second/MiniMax-M3.1-Flash")
        assert not alias_shares()
        assert not shares()
        groups["group/m3-flash"]["members"].pop()
        host._availability_cache.remember(held, connection, {
            "state": "AVAILABLE", "reason": "verified_request", "observed_at": time.time() - 30,
            "expires_at": time.time() + 300})
        assert not shares()
        assert not alias_shares()
    finally:
        host._task_store._conn.close()


@pytest.mark.parametrize("block", ["cooling", "unknown", "unavailable", "owner_excluded"])
def test_exhausted_planner_waits_without_a_ready_allowed_alternative(monkeypatch, tmp_path, block):
    from reverse_agent.platform_v1.run_store import TaskStoreError
    host, goal, _ = _quota_retry_host(monkeypatch, tmp_path)
    try:
        if block == "cooling":
            monkeypatch.setattr(host, "_quota_check", lambda *a, **k: {"reason": "liveness_cooldown"})
        elif block == "owner_excluded":
            path = tmp_path / "model_routing_overrides.json"
            policy = json.loads(path.read_text())
            policy["bindings"]["glm"]["exclude"] = True
            path.write_text(json.dumps(policy))
        else:
            monkeypatch.setattr(host, "_routing_availability", lambda *a, **k: {"state": block.upper()})
        with pytest.raises(TaskStoreError, match="no_runnable_model"):
            host._resolve_planner_for_goal(goal)
    finally:
        host._task_store._conn.close()


def test_host_planner_retries_same_draft_from_persisted_quota_evidence(monkeypatch, tmp_path):
    from test_agent_planner import _goals, _planner, PLAN
    from reverse_agent.platform_v1.run_store import TaskStoreError

    host, _, runnable = _quota_retry_host(monkeypatch, tmp_path)
    host._task_store._conn.close()
    goals, goal = _goals(str(tmp_path / "real.sqlite3"))
    host._goal_service, host._control_store, host._task_store = goals, goals.control_store, goals.store
    host.model_control_url = ""
    monkeypatch.setenv("REVERSE_AGENT_TASK_WORKSPACE_ROOT", str(tmp_path / "workspaces"))

    def run(model_id, **kwargs):
        if model_id == "minimax-code/MiniMax-M3":
            raise TaskStoreError("quota_exhausted")
        return json.dumps(PLAN)

    fixture, calls = _planner(tmp_path, goals, run)

    def start():
        planner = host._agent_planner()  # No in-memory failure state crosses this boundary.
        planner._repo_dir_for, planner._runner = fixture._repo_dir_for, fixture._runner
        return planner.start(goal.id, expected_revision=1, background=False, can_dispatch=lambda: True)

    try:
        assert start()["error"] == "quota_exhausted"
        assert goals.control_store.get_goal(goal.id).status == "DRAFT"
        runnable.remove("glm")
        with pytest.raises(TaskStoreError, match="no_runnable_model"):
            start()
        assert len(calls) == 1
        runnable.add("glm")
        assert start()["status"] == "PLANNED"
        assert [call["model_id"] for call in calls] == ["minimax-code/MiniMax-M3", "group/glm"]
        usage = goals.control_store.list_goal_planning_usage(goal.id)
        assert [(r["goal_revision"], r["binding_ref"], r["status"]) for r in usage] == [
            (1, "m3", "FAILED"), (1, "glm", "PLANNED")]
        assert not goals.control_store.list_goal_tasks(goal.id)
    finally:
        goals.store._conn.close()


@pytest.mark.parametrize("case", ["alias", "unsettled"])
def test_real_planner_waits_across_keyless_alias_or_unsettled_attempt(monkeypatch, tmp_path, case):
    from test_agent_planner import _goals, _planner
    from reverse_agent.platform_v1.run_store import TaskStoreError

    host, _, _ = _quota_retry_host(monkeypatch, tmp_path)
    host._task_store._conn.close()
    goals, goal = _goals(str(tmp_path / "retry.sqlite3"))
    host._goal_service, host._control_store, host._task_store = goals, goals.control_store, goals.store
    host.model_control_url = ""
    monkeypatch.setenv("REVERSE_AGENT_TASK_WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    for name in ("_runnable_bindings", "_quota_check", "_routing_availability"):
        monkeypatch.delattr(host, name)
    for row in host._store.list_bindings_public():
        if row["binding_id"] not in {"m3", "sibling"}:
            host._store.upsert_binding({**row, "enabled": False})
    if case == "alias":
        host._store.upsert_connection({"connection_id": "alias", "name": "Alias", "provider": "openai-compatible",
                                       "base_url": "http://127.0.0.1:3425/v1", "auth_method": "none"})
        host._store.upsert_binding({"binding_id": "zz-alias-m3", "name": "Alias", "executor_id": "opencode",
                                    "connection_id": "alias", "model_id": "minimax-code/MiniMax-M3"})
        path = tmp_path / "model_routing_overrides.json"
        policy = json.loads(path.read_text())
        policy["bindings"]["zz-alias-m3"] = policy["bindings"]["m3"]
        path.write_text(json.dumps(policy))
    now = time.time()
    for binding in host._store.list_bindings_public():
        if binding["enabled"]:
            host._availability_cache.remember(binding, host._store.get_connection_public(binding["connection_id"]),
                {"state": "AVAILABLE", "reason": "verified_request", "observed_at": now - 1800,
                 "expires_at": now + 3600})

    def refuse(**kwargs):
        raise TaskStoreError("quota_exhausted")

    fixture, calls = _planner(tmp_path, goals, refuse)

    def start():
        planner = host._agent_planner()
        planner._repo_dir_for, planner._runner = fixture._repo_dir_for, fixture._runner
        return planner.start(goal.id, expected_revision=1, background=False)

    try:
        assert start()["planner"]["binding_ref"] == "m3"
        host._magpie_account_readings["fixture"]["observed_at"] = datetime.now(timezone.utc).isoformat()
        if case == "unsettled":
            goals.control_store.record_planning_usage(goal.id, goal_revision=1, executor_kind="opencode",
                                                     binding_ref="other", status="RUNNING", usage_status="unknown")
        before = goals.control_store.list_goal_planning_usage(goal.id)
        with pytest.raises(TaskStoreError, match="no_runnable_model"):
            start()
        assert len(calls) == 1
        assert goals.control_store.list_goal_planning_usage(goal.id) == before
        assert goals.control_store.get_goal(goal.id).status == "DRAFT"
    finally:
        goals.store._conn.close()
