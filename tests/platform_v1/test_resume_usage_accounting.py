"""Tests for native session resume usage accounting and Magpie multi-attempt correlation."""

from __future__ import annotations

from pathlib import Path

from reverse_agent.platform_v1.codex_executor import (
    _deduct_prior_session_usage,
    codex_resume_decision,
)
from reverse_agent.platform_v1.magpie_usage_ingest import (
    _agent_sessions,
    correlate_usage,
)
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.usage_ledger import task_token_records


def _make_store(tmp_path: Path) -> TaskStore:
    return TaskStore(str(tmp_path / "tasks.sqlite3"))


def _add_attempt(
    store: TaskStore,
    label: str,
    *,
    executor_kind: str = "codex",
    binding_ref: str = "magpie-codex-group-nerelan-glm-5-3",
    session_id: str = "",
    source_task_id: str = "",
    usage: dict[str, int | None] | None = None,
    completed: bool = False,
    status: str = "FAILED",
) -> str:
    task = store.create_task(
        title=f"attempt {label}",
        repository="dddd2024/Nerelan",
        executor_kind=executor_kind,
        binding_ref=binding_ref,
        policy_ref="policy-1",
        workspace=f"F:/ws/{label}",
        branch="b1",
    )
    task_id = task.id
    if source_task_id:
        store.add_event(
            task_id,
            event_type="VALIDATED",
            title="Retry context",
            description="retry",
            metadata={"source_task_id": source_task_id},
        )
    if session_id:
        store.add_event(
            task_id,
            event_type="EXECUTOR_RUNNING",
            title="Native session started",
            description="session",
            metadata={"executor_kind": executor_kind, "agent_session_id": session_id},
        )
    if usage is not None:
        store.append_usage_observation(
            task_id,
            observation_id=f"obs-{task_id}",
            execution_id=f"exec-{task_id}",
            role="executor",
            model_id="group/nerelan-glm-5-3",
            provider_id="codex" if executor_kind == "codex" else "claude-code",
            source_kind="native_summary",
            source_id=f"src-{task_id}",
            status="PARTIAL",
            input_units=usage["input"],
            cache_read_units=usage["cache_read"],
            cache_write_units=usage.get("cache_write"),
            output_units=usage["output"],
            reasoning_units=usage.get("reasoning"),
        )
    if completed and session_id:
        store.add_event(
            task_id,
            event_type="EXECUTOR_COMPLETED",
            title="Done",
            description="ok",
            metadata={"executor_kind": executor_kind, "agent_session_id": session_id},
        )
    with store._lock:
        store._conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))
        store._conn.commit()
    return task_id


def _create_codex_rollout(codex_home: Path, thread_id: str) -> None:
    sessions = codex_home / "sessions" / "2026" / "12" / "01"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / f"rollout-20261201-{thread_id}.jsonl").write_text("{}\n", encoding="utf-8")


def test_deduct_prior_session_usage_multi_resume_and_underflow():
    # Multi-resume: attempt 1 recorded (100, 500, 20), attempt 2 recorded delta (150, 600, 30)
    # Attempt 3 reports cumulative (350, 1500, 70) -> delta must be (100, 400, 20).
    prior = [
        {"input": 100, "cache_read": 500, "cache_write": None, "output": 20, "reasoning": 5},
        {"input": 150, "cache_read": 600, "cache_write": None, "output": 30, "reasoning": 10},
    ]
    reported = {"input": 350, "cache_read": 1500, "cache_write": None, "output": 70, "reasoning": 20}
    delta, deducted, underflow = _deduct_prior_session_usage(reported, prior)
    assert deducted is True
    assert underflow is False
    assert delta == {"input": 100, "cache_read": 400, "cache_write": None, "output": 20, "reasoning": 5}

    # Underflow (e.g. session reset/compaction anomaly) clamps at 0 and flags underflow.
    smaller = {"input": 200, "cache_read": 1200, "cache_write": None, "output": 40, "reasoning": 10}
    delta2, deducted2, underflow2 = _deduct_prior_session_usage(smaller, prior)
    assert deducted2 is True
    assert underflow2 is True
    assert delta2["input"] == 0
    assert delta2["cache_read"] == 100
    assert delta2["output"] == 0
    assert delta2["reasoning"] == 0


def test_codex_resume_chain_handles_unknown_timeout_cross_model_and_host_restart(tmp_path):
    thread_id = "01a22c94-1111-2222-3333-444455556666"
    other_thread = "01a22c94-aaaa-bbbb-cccc-ddddeeeeffff"
    codex_home = tmp_path / "codex-home"
    _create_codex_rollout(codex_home, thread_id)

    store = _make_store(tmp_path)
    # Attempt 1: Codex T1 recorded usage
    t1 = _add_attempt(store, "t1", session_id=thread_id,
                      usage={"input": 100, "cache_read": 500, "output": 20, "reasoning": None})
    # Attempt 2: Codex T1 timed out -> UNKNOWN usage (no native_summary row)
    t2 = _add_attempt(store, "t2", session_id=thread_id, source_task_id=t1, usage=None)
    # Attempt 3: Cross-model switch to Claude Code with its own session and usage
    t3 = _add_attempt(store, "t3", executor_kind="claude_code", binding_ref="claude-sonnet",
                      session_id=other_thread, source_task_id=t2,
                      usage={"input": 999, "cache_read": 9999, "output": 888, "reasoning": None})
    # Attempt 4: Back to Codex T1
    t4 = _add_attempt(store, "t4", source_task_id=t3, status="RUNNING")
    store._conn.close()

    # Simulate host restart: reopen fresh TaskStore on the same SQLite DB.
    restarted = _make_store(tmp_path)
    try:
        decision = codex_resume_decision(
            restarted, t4,
            binding_ref="magpie-codex-group-nerelan-glm-5-3",
            codex_home=str(codex_home),
            executor_kind="codex",
        )
        assert decision["thread_id"] == thread_id
        # Only t1's usage on thread_id is included (not t2 UNKNOWN, not t3 cross-model!)
        assert len(decision["prior_native_usage"]) == 1
        assert decision["prior_native_usage"][0]["input"] == 100
        assert decision["prior_native_usage"][0]["cache_read"] == 500
        assert decision["prior_native_usage"][0]["output"] == 20

        # Cumulative reported by Codex on t4 includes t1 + t2 (timed out) + t4:
        delta, deducted, underflow = _deduct_prior_session_usage(
            {"input": 420, "cache_read": 2000, "cache_write": None, "output": 90, "reasoning": None},
            decision["prior_native_usage"],
        )
        assert deducted is True and underflow is False
        assert delta == {"input": 320, "cache_read": 1500, "cache_write": None, "output": 70, "reasoning": None}
        # Persist t4's delta and confirm task_token_records sums to exact cumulative total for Codex + t3 separately.
        restarted.append_usage_observation(
            t4,
            observation_id="obs-t4",
            execution_id="exec-t4",
            role="executor",
            model_id="group/nerelan-glm-5-3",
            provider_id="codex",
            source_kind="native_summary",
            source_id="src-t4",
            status="PARTIAL",
            input_units=delta["input"],
            cache_read_units=delta["cache_read"],
            output_units=delta["output"],
        )
        with restarted._lock:
            restarted._conn.execute("UPDATE tasks SET status = 'READY_FOR_REVIEW' WHERE id = ?", (t4,))
            restarted._conn.commit()
        records = {r["task_id"]: r["tokens"] for r in task_token_records(restarted, limit=10)}
        assert records[t1]["input"] + records[t4]["input"] == 420
        assert records[t1]["cache_read"] + records[t4]["cache_read"] == 2000
        assert records[t1]["output"] + records[t4]["output"] == 90
        assert records[t3]["input"] == 999
    finally:
        restarted._conn.close()


def test_magpie_correlate_usage_disambiguates_resumed_session_by_time_window(tmp_path):
    session_id = "01a22c94-1111-2222-3333-444455556666"
    store = _make_store(tmp_path)
    try:
        # t1 timed out (only EXECUTOR_RUNNING has agent_session_id, no EXECUTOR_COMPLETED)
        t1 = _add_attempt(store, "t1", session_id=session_id, completed=False, status="FAILED")
        # t2 resumed the same session and completed
        t2 = _add_attempt(store, "t2", session_id=session_id, source_task_id=t1, completed=True, status="READY_FOR_REVIEW")
        sessions = _agent_sessions(store, [t1, t2])
        assert sessions == {t1: session_id, t2: session_id}
    finally:
        store._conn.close()

    attempts = [
        {"task_id": t1, "executor_kind": "codex", "started_at": 1796083200.0, "finished_at": 1796083800.0,
         "accepted": False, "status": "FAILED", "agent_session_id": session_id},
        {"task_id": t2, "executor_kind": "codex", "started_at": 1796084200.0, "finished_at": 1796084800.0,
         "accepted": True, "status": "READY_FOR_REVIEW", "agent_session_id": session_id},
    ]
    rows = [
        {"request_id": "r1", "session": session_id, "agent": "codex", "time": "2026-12-01T00:05:00Z",
         "input_tokens": 100, "output_tokens": 20, "cached_tokens": 50},
        {"request_id": "r2", "session": session_id, "agent": "codex", "time": "2026-12-01T00:20:00Z",
         "input_tokens": 200, "output_tokens": 40, "cached_tokens": 100},
    ]
    result = correlate_usage(rows, attempts, slack_seconds=30.0)
    assert result["ambiguous"] == []
    assert result["unattributed"] == []
    assert result["attempts"][t1]["request_ids"] == ["r1"]
    assert result["attempts"][t2]["request_ids"] == ["r2"]
