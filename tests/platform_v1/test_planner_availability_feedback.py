"""Planner attempts feed model availability (#1300).

2026-12-10 production: the research campaign's planner picked
``magpie-group-nerelan-deepseek-v4-flash`` for 15 rounds in a row; every run
failed in ~10 s (the group member answered ResourcePoolNoMatchingBinding), and
nothing told routing, because availability was replayed from task rows only.
"""
from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timezone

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
        "error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)")


def _attempt(conn, status: str, error: str, at: float, binding: str = BINDING) -> None:
    conn.execute(
        "INSERT INTO platform_goal_planning_usage (goal_id, binding_ref, status, error, created_at) "
        "VALUES (?, ?, ?, ?, ?)", (f"goal-{at}", binding, status, error, _iso(at)))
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
    assert rows[0]["updated_at"] == _iso(now - 100)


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
    _attempt(conn, "FAILED", "goal_changed_during_planning", now - 300)
    _attempt(conn, "FAILED", "agent_plan_json_invalid", now - 200)
    _attempt(conn, "FAILED", "agent_planner_error:executor_timeout", now - 100)
    assert _planner_history_rows(conn) == {}
    # A transient error inside the run breaks it: the streak must be the latest attempts.
    _attempt(conn, "FAILED", "executor_nonzero", now - 50)
    assert _planner_history_rows(conn) == {}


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
