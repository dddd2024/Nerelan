"""Tests for native session resume usage accounting and Magpie multi-attempt correlation."""

from __future__ import annotations

from pathlib import Path

import pytest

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


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_resumed_host_does_not_rebook_the_first_attempt(tmp_path, monkeypatch, direct, reverse):
    from reverse_agent.platform_v1.real_settlement import reconcile_task_usage_from_magpie
    from test_magpie_reported_credit_receipts import _evidence, _opener, _wire

    env = {"REVERSE_AGENT_MAGPIE": "1"}
    previous = _wire("r1", 3)
    current = _wire("r2", 4, cost=0.02, **{"in": 23, "out": 7})
    store = _make_store(tmp_path)
    try:
        prior = _add_attempt(store, "original", session_id="sess-1",
                             usage={"input": 11, "output": 3, "cache_read": 0})
        if direct:
            store.add_event(prior, event_type="EXECUTOR_FINISHED", title="stopped", metadata={"rid": "r1"})
        _opener(monkeypatch, {"sess-1": [previous], "r1": [previous]})
        first = reconcile_task_usage_from_magpie(store, store.get_task(prior), env=env)
        assert first["requests"] == 1 and first["cost_micro_units"] == 10_000
        receipt = _evidence(store, store.get_task(prior))
    finally:
        store._conn.close()

    store = _make_store(tmp_path)
    try:
        second = _add_attempt(store, "resumed", session_id="sess-1", source_task_id=prior,
                              completed=True, status="READY_FOR_REVIEW",
                              usage={"input": 23, "output": 7, "cache_read": 0})
        if direct:
            store.add_event(second, event_type="EXECUTOR_COMPLETED", title="done", metadata={"request_ids": ["r2"]})
        copies = [current, previous] if reverse else [previous, current]
        _opener(monkeypatch, {"sess-1": copies, "r2": [current]})
        result = reconcile_task_usage_from_magpie(store, store.get_task(second), env=env)
        if direct:
            assert result["requests"] == 1 and result["cost_micro_units"] == 20_000
        else:
            assert result["status"] == "incomplete"
    finally:
        store._conn.close()

    store = _make_store(tmp_path)
    try:
        task = store.get_task(second)
        repeated = reconcile_task_usage_from_magpie(store, task, env=env)
        assert repeated["status"] == ("skipped" if direct else "incomplete")
        assert _evidence(store, store.get_task(prior)) == receipt
        if direct:
            doc = _evidence(store, task)
            assert [r["reported_credits"] for r in doc["receipts"]] == [4]
            assert doc["official_debit"] is None
        else:
            assert [o.source_kind for o in store.list_usage_observations(second)] == ["native_summary"]
            assert not [r for r in task.evidence_refs if r["category"] == "MagpieReportedCredits"]
        rows = task_token_records(store)
        assert [sum(r["tokens"][k] for r in rows) for k in ("input", "output")] == [34, 10]
    finally:
        store._conn.close()


@pytest.mark.parametrize("sibling", [
    {"request_id": "r2"}, {"rids": ["r2"]}, {"agent_session_id": "sess-1"},
])
def test_shared_request_or_unassigned_session_peer_never_proves_coverage(tmp_path, sibling):
    from reverse_agent.model_access.magpie_usage import parse_usage_request
    from reverse_agent.platform_v1.real_settlement import reconcile_task_usage_from_magpie
    from test_magpie_reported_credit_receipts import _wire

    store = _make_store(tmp_path)
    try:
        task = store.create_task(title="active", executor_kind="codex", binding_ref="b")
        other = store.create_task(title="previous", executor_kind="codex", binding_ref="b")
        store.add_event(other.id, event_type="EXECUTOR_RUNNING", title="prior", metadata=sibling)
        store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="done",
                        metadata={"agent_session_id": "sess-1", "request_ids": ["r2"]})
        rows = [parse_usage_request(_wire("r1", 3)), parse_usage_request(_wire("r2", 4))]
        assert reconcile_task_usage_from_magpie(store, task, usage_rows=rows)["status"] == "incomplete"
        assert not store.list_usage_observations(task.id)
    finally:
        store._conn.close()


def test_later_direct_rid_cannot_rebook_an_existing_session_receipt(tmp_path):
    from reverse_agent.model_access.magpie_usage import parse_usage_request
    from reverse_agent.platform_v1.real_settlement import reconcile_task_usage_from_magpie
    from test_magpie_reported_credit_receipts import _wire

    store = _make_store(tmp_path)
    try:
        row = parse_usage_request(_wire("r1", 3))
        prior = _add_attempt(store, "previous", session_id="sess-1")
        assert reconcile_task_usage_from_magpie(store, store.get_task(prior),
                                                usage_rows=[row])["status"] == "reconciled"
        later = store.create_task(title="new task", executor_kind="codex", binding_ref="b")
        store.add_event(later.id, event_type="EXECUTOR_FINISHED", title="duplicate", metadata={"rid": "r1"})
        # The later fetch doesn't return the old session, only the same RID.
        assert reconcile_task_usage_from_magpie(store, later, usage_rows=[dict(row, session=None)])["status"] == "incomplete"
        assert not store.list_usage_observations(later.id)
    finally:
        store._conn.close()


@pytest.mark.parametrize("change", ["identity", "observation"])
def test_identity_growth_while_reading_cannot_seal_a_partial_receipt(tmp_path, change):
    from reverse_agent.model_access.magpie_usage import parse_usage_request
    from reverse_agent.platform_v1.real_settlement import reconcile_task_usage_from_magpie
    from test_magpie_reported_credit_receipts import _wire

    store = _make_store(tmp_path)
    try:
        tid = _add_attempt(store, "alive", session_id="sess-1")
        task = store.get_task(tid)
        first = parse_usage_request(_wire("r1", 3))
        second = parse_usage_request(_wire("r2", 4, session=None if change == "identity" else "sess-1"))

        def read(*, base_url, query):
            assert query == "sess-1"
            if change == "identity":
                store.add_event(tid, event_type="EXECUTOR_FINISHED", title="new request", metadata={"rid": "r2"})
            else:
                store.append_usage_observation(
                    tid, observation_id="late", execution_id=task.execution_id, role="executor",
                    model_id="fixture", provider_id="codex", source_kind="native_summary", source_id="local",
                    status="PARTIAL", input_units=22, output_units=6)
            return {"status": "ok", "complete": True, "rows": [first]}

        result = reconcile_task_usage_from_magpie(store, task, usage_fetcher=read)
        assert result["status"] == "incomplete"
        assert [o.id for o in store.list_usage_observations(tid)] == ([] if change == "identity" else ["late"])
        retry = reconcile_task_usage_from_magpie(store, task, usage_rows=[first, second])
        assert retry["requests"] == 2 and retry["cost_micro_units"] == 20_000
    finally:
        store._conn.close()


@pytest.mark.parametrize("direct", [True, False])
def test_shared_session_is_not_counted_twice_in_an_account_interval(tmp_path, direct):
    from reverse_agent.model_access.magpie_usage import parse_usage_request
    from reverse_agent.platform_v1.autonomy import AutonomyService
    from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.real_settlement import settle_account_interval_from_store
    from test_magpie_reported_credit_receipts import _wire
    from test_unattended_coordinator import _budget_window

    store = _make_store(tmp_path)
    try:
        control = PlatformControlStore(store)
        service = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
        window = _budget_window(service, policy_id="shared", max_tokens=100_000, reservation=20_000)
        rows = []
        for rid in ("r1", "r2"):
            task = store.create_task(title=rid, executor_kind="codex", binding_ref="b")
            control.claim_task(window_id=window.id, task_id=task.id, owner="o", lease_ms=60_000)
            store.add_event(task.id, event_type="EXECUTOR_RUNNING", title="started",
                            metadata={"agent_session_id": "sess-1", "request_ids": [rid] if direct else []})
            rows.append(parse_usage_request(_wire(rid, 3)))
        store._conn.execute("UPDATE platform_budget_reservations SET account_ref='pool'")
        store._conn.commit()
        before = dict(account_ref="pool", source="magpie", observed_at="2026-11-26T10:00:00Z",
                      window="credits", credits_remaining=500, resets_at="2026-12-01T00:00:00Z")
        after = dict(before, observed_at="2026-11-26T10:10:00Z", credits_remaining=494)
        outcome = settle_account_interval_from_store(store, before=before, after=after, magpie_rows=rows,
                                                     account_ref="pool", window_id=window.id)
        if direct:
            assert [task["requests"] for task in outcome["tasks"]] == [1, 1]
            assert outcome["dimensions"]["task_token_usage"]["tokens"]["input"] == 22
        else:
            assert not outcome["tasks"]
        assert outcome["unattributed_residual_credits"] is None
    finally:
        store._conn.close()


@pytest.mark.parametrize("identity", ["session", "rid"])
def test_account_interval_uses_one_snapshot_across_two_real_connections(tmp_path, identity):
    from reverse_agent.model_access.magpie_usage import parse_usage_request
    from reverse_agent.platform_v1.autonomy import AutonomyService
    from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.real_settlement import settle_account_interval_from_store
    from test_magpie_reported_credit_receipts import _wire
    from test_unattended_coordinator import _budget_window

    reader = _make_store(tmp_path)
    writer = _make_store(tmp_path)
    try:
        control = PlatformControlStore(reader)
        service = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
        window = _budget_window(service, policy_id="concurrent", max_tokens=100_000, reservation=20_000)
        a, b = [reader.create_task(title=t, executor_kind="codex", binding_ref="b") for t in ("A", "B")]
        for task in (a, b):
            control.claim_task(window_id=window.id, task_id=task.id, owner="o", lease_ms=60_000)
        reader._conn.execute("UPDATE platform_budget_reservations SET account_ref='pool'")
        metadata = {"agent_session_id": "sess-1"} if identity == "session" else {"request_id": "r1"}
        reader.add_event(a.id, event_type="EXECUTOR_RUNNING", title="first", metadata=metadata)
        row = parse_usage_request(_wire("r1", 3, session=metadata.get("agent_session_id")))
        start = dict(account_ref="pool", source="magpie", observed_at="2026-11-26T10:00:00Z",
                     window="credits", credits_remaining=500, resets_at="2026-12-01T00:00:00Z")

        def report():
            end = dict(start, observed_at="2026-11-26T10:10:00Z", credits_remaining=497)
            return settle_account_interval_from_store(reader, before=start, after=end, magpie_rows=[row],
                                                      account_ref="pool", window_id=window.id)

        before = report()
        assert [t["requests"] for t in before["tasks"]] == [1]
        inserted = []

        def advance_writer(sql):
            if "FROM task_evidence" in sql and not inserted:
                writer.add_event(b.id, event_type="EXECUTOR_RUNNING", title="late", metadata=metadata)
                inserted.append(True)

        reader._conn.set_trace_callback(advance_writer)
        try:
            during = report()
        finally:
            reader._conn.set_trace_callback(None)
        assert inserted == [True]
        assert during == before
        assert during["dimensions"]["task_token_usage"]["tokens"]["input"] == 11
        after = report()
        assert not after["tasks"] and after["unattributed_residual_credits"] is None
    finally:
        reader._conn.close()
        writer._conn.close()
