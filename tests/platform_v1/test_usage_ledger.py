"""One token ledger across executors, Claude quota capture and subscription windows (provider-free)."""
from __future__ import annotations

import json
import os
import time

import pytest

from reverse_agent.model_access.subscription_quota import claude_rate_limits, codex_rate_limits, read_codex_quota
from reverse_agent.platform_v1 import quota_guard, quota_reservation, usage_ledger
from reverse_agent.platform_v1.claude_protocol import ClaudeStreamJson
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.usage_ledger import (
    binding_token_totals,
    cache_hit_rate,
    latest_rate_limits,
    task_token_records,
)


def _task(store, binding, kind, status="READY_FOR_REVIEW", *, completed=None, observation=None):
    task = store.create_task(title="t", executor_kind=kind, binding_ref=binding, repository="o/r")
    store._conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task.id))
    if completed is not None:
        store._conn.execute("INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
                            "VALUES (?, ?, 'EXECUTOR_COMPLETED', ?, '', '', '', ?)",
                            (f"ev-{task.id}", task.id, completed.pop("_at", "2026-10-14T05:00:00Z"), json.dumps(completed)))
    if observation is not None:
        store._conn.execute(
            "INSERT INTO task_usage_observations (id, task_id, window_id, claim_epoch, execution_id, role, model_id, "
            "provider_id, source_kind, source_id, status, input_units, output_units, reasoning_units, cache_read_units, "
            "cache_write_units, payload_digest, created_at) VALUES (?, ?, '', 0, 'e', 'executor', 'm', 'p', 's', ?, "
            "'OBSERVED', ?, ?, ?, ?, ?, '', '')", (f"u-{task.id}", task.id, f"src-{task.id}", *observation))
    store._conn.commit()
    return task


def _observe(store, task, obs_id, kind, *, source_id=None, status="PARTIAL", execution_id=None, **metrics):
    return store.append_usage_observation(
        task.id, observation_id=obs_id, execution_id=execution_id or task.execution_id,
        role="executor", model_id="fixture-model", provider_id="fixture",
        source_kind=kind, source_id=source_id or obs_id, status=status, **metrics,
    )


def test_each_executor_lands_in_the_same_counters():
    store = TaskStore(":memory:")
    # OpenCode: input, output, reasoning, cache read, cache write from its observation row.
    _task(store, "glm@opencode", "opencode", observation=(1000, 300, 50, 4000, 200))
    # Codex: input_tokens includes the cached part.
    _task(store, "gpt@codex", "codex", completed={"token_usage": {
        "input_tokens": 10_000, "cached_input_tokens": 8_000, "output_tokens": 500}})
    # Claude Code: cache reads and writes are separate from input; it names the model behind "sonnet".
    _task(store, "sonnet@claude", "claude_code", completed={
        "token_usage": {"input_tokens": 40, "cached_input_tokens": 7000, "cache_write_input_tokens": 900,
                        "output_tokens": 200},
        "models": ["claude-sonnet-5-5"], "cli_reported_cost_usd": 0.0123})
    # An older Claude record without cache writes, and a failed task that still spent tokens.
    _task(store, "sonnet@claude", "claude_code", "FAILED", completed={
        "token_usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5}})
    _task(store, "glm@opencode", "opencode", "QUEUED", observation=(9, 9, 0, 0, 0))  # unfinished: ignored
    records = {r["binding_ref"] + ("" if r["ok"] else "!"): r for r in task_token_records(store)}
    # OpenCode's reasoning is reported beside output and billed as output.
    assert records["glm@opencode"]["tokens"] == {"input": 1000, "cache_read": 4000, "cache_write": 200,
                                                 "output": 350, "reasoning": 50}
    assert records["gpt@codex"]["tokens"] == {"input": 2000, "cache_read": 8000, "cache_write": None,
                                              "output": 500, "reasoning": None}
    assert records["sonnet@claude"]["tokens"]["cache_write"] == 900
    assert records["sonnet@claude!"]["tokens"]["cache_write"] is None
    totals = binding_token_totals(task_token_records(store))
    claude = totals["sonnet@claude"]
    assert (claude["input"], claude["output"], claude["tasks"], claude["tasks_with_tokens"]) == (50, 205, 2, 2)
    assert claude["cache_write_unknown_tasks"] == 1
    assert claude["cache_read_unknown_tasks"] == 0
    assert claude["cache_read_unknown_input"] == 0
    assert claude["cache_hit"] == {"tasks": 2, "input": 50, "cache_read": 7000, "cache_write": 900}
    assert cache_hit_rate(claude) == round(7000 / 7950, 6)
    assert claude["models"] == {
        "claude-sonnet-5-5": {"input": 40, "cache_read": 7000, "cache_write": 900,
                              "output": 200, "reasoning": 0,
                              "cache_read_unknown_tasks": 0, "cache_write_unknown_tasks": 0,
                              "cache_read_unknown_input": 0,
                              "cache_hit": {"tasks": 1, "input": 40, "cache_read": 7000, "cache_write": 900}},
        "": {"input": 10, "cache_read": 0, "cache_write": 0, "output": 5, "reasoning": 0,
             "cache_read_unknown_tasks": 0, "cache_write_unknown_tasks": 1,
             "cache_read_unknown_input": 0,
             "cache_hit": {"tasks": 1, "input": 10, "cache_read": 0, "cache_write": 0}},
    }
    assert claude["cli_reported_cost_usd"] == 0.0123
    assert totals["glm@opencode"]["tasks"] == 1


def test_a_task_without_token_figures_counts_but_adds_nothing():
    store = TaskStore(":memory:")
    _task(store, "x", "codex", completed={"usage_status": "unknown", "token_usage": None})
    entry = binding_token_totals(task_token_records(store))["x"]
    assert (entry["tasks"], entry["tasks_with_tokens"], entry["input"]) == (1, 0, 0)
    assert cache_hit_rate(entry) is None


def test_unreported_cache_reads_stay_unknown_beside_real_zero_and_the_hit_rate_uses_known_tasks():
    """#1873: cache_read None (UNKNOWN) must not read as a zero-cache task."""
    store = TaskStore(":memory:")
    _task(store, "b-zero", "codex", observation=(500, 100, 0, 0, 0))  # CLI said: no cached tokens.
    unknown_task = _task(store, "b-unknown", "codex")
    store.append_usage_observation(
        unknown_task.id, observation_id="o-unk", execution_id=unknown_task.execution_id, role="executor",
        model_id="m", provider_id="p", source_kind="native_summary", source_id="s-unk",
        status="PARTIAL", input_units=1000, output_units=50, reasoning_units=None,
        cache_read_units=None, cache_write_units=None, cost_micro_units=None,
    )
    store._conn.commit()
    _task(store, "b-cached", "codex", observation=(200, 30, 0, 4000, 100))
    records = {r["binding_ref"]: r for r in task_token_records(store)}
    assert records["b-zero"]["tokens"]["cache_read"] == 0
    assert records["b-unknown"]["tokens"]["cache_read"] is None
    assert records["b-cached"]["tokens"]["cache_read"] == 4000
    totals = binding_token_totals(task_token_records(store))
    zero, unknown, cached = totals["b-zero"], totals["b-unknown"], totals["b-cached"]
    assert zero["cache_read_unknown_tasks"] == 0 and cache_hit_rate(zero) == 0.0
    assert zero["cache_hit"] == {"tasks": 1, "input": 500, "cache_read": 0, "cache_write": 0}
    assert unknown["cache_read_unknown_tasks"] == 1
    assert unknown["cache_read_unknown_input"] == 1000
    assert (unknown["input"], unknown["cache_read"]) == (1000, 0)
    assert unknown["cache_write_unknown_tasks"] == 1
    assert cache_hit_rate(unknown) is None
    assert unknown["models"][""]["cache_read_unknown_tasks"] == 1
    assert unknown["models"][""]["cache_read_unknown_input"] == 1000
    assert unknown["models"][""]["cache_write_unknown_tasks"] == 1
    assert cached["cache_read_unknown_tasks"] == 0
    assert cached["cache_hit"] == {"tasks": 1, "input": 200, "cache_read": 4000, "cache_write": 100}
    assert cache_hit_rate(cached) == round(4000 / 4300, 6)


@pytest.mark.parametrize("known_first", [True, False])
@pytest.mark.parametrize("reported_reads", [0, 80])
def test_partially_reported_cache_reads_keep_the_subtotal_but_exclude_the_task(known_first, reported_reads):
    store = TaskStore(":memory:")
    task = _task(store, "binding", "codex", completed={"models": ["fixture-model"]})
    observations = [(20, reported_reads), (130, None)]
    if not known_first:
        observations.reverse()
    for index, (input_units, cache_read_units) in enumerate(observations):
        store.append_usage_observation(
            task.id, observation_id=f"obs-{index}", execution_id=task.execution_id, role="executor",
            model_id="fixture-model", provider_id="fixture", source_kind="native_summary",
            source_id=f"summary-{index}", status="PARTIAL", input_units=input_units,
            cache_read_units=cache_read_units, output_units=5,
        )
    _task(store, "binding", "codex", completed={
        "models": ["fixture-model"],
        "token_usage": {"input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 5},
    })

    records = task_token_records(store)
    partial = next(record for record in records if record["task_id"] == task.id)
    assert partial["tokens"]["cache_read"] == reported_reads
    totals = binding_token_totals(records)["binding"]
    for entry in (totals, totals["models"]["fixture-model"]):
        assert (entry["input"], entry["cache_read"]) == (190, 60 + reported_reads)
        assert entry["cache_read_unknown_tasks"] == 1
        assert entry["cache_read_unknown_input"] == 150
        assert entry["cache_hit"] == {"tasks": 1, "input": 40, "cache_read": 60, "cache_write": 0}
        assert cache_hit_rate(entry) == 0.6


@pytest.mark.parametrize("executor,omission", [
    ("codex", {"kind": "timeout", "status": "UNKNOWN"}),
    ("codex", {"kind": "native_summary", "input_units": 130}),
    ("opencode", {"kind": "step_finish", "input_units": 130, "output_units": 5}),
])
def test_rows_excluded_from_subtotals_still_make_cache_reporting_incomplete(executor, omission, monkeypatch):
    store = TaskStore(":memory:")
    task = _task(store, "binding", executor, completed={"models": ["fixture-model"], "turn_count": 2})
    kind = "native_summary" if executor == "codex" else "step_finish"
    _observe(store, task, "known", kind, status="PARTIAL" if executor == "codex" else "OBSERVED",
             input_units=20, output_units=5, reasoning_units=0, cache_read_units=80, cache_write_units=0)
    _observe(store, task, "omission", **omission)

    records = task_token_records(store)
    totals = binding_token_totals(records)["binding"]
    for entry in (totals, totals["models"]["fixture-model"]):
        assert (entry["input"], entry["cache_read"], entry["output"]) == (20, 80, 5)
        assert entry["cache_read_unknown_tasks"] == 1
        assert entry["cache_read_unknown_input"] == 20
        assert cache_hit_rate(entry) is None

    monkeypatch.setattr(usage_ledger, "task_token_records", lambda _store, **kwargs: records)
    estimated = usage_ledger.estimation_records(store)
    need = quota_reservation.task_need(estimated, binding="binding", kind="code", difficulty="unknown",
                                       model="gpt-6.1-sol", min_samples=1)
    assert need["uncertain"] is True
    assert need["tokens"]["cache_read"]["samples"] == 0
    assert estimated[0]["tokens"]["cache_read"] is None
    assert records[0]["tokens"]["cache_read"] == 80


def test_reconciled_totals_supersede_local_evidence_only_for_the_same_execution():
    store = TaskStore(":memory:")
    task = _task(store, "binding", "codex")
    _observe(store, task, "local", "native_summary",
             input_units=20, output_units=5, cache_read_units=80)
    _observe(store, task, "local-unknown", "timeout", status="UNKNOWN")
    _observe(store, task, "reconciled", "magpie_measured", status="OBSERVED",
             input_units=30, output_units=5, reasoning_units=0, cache_read_units=70, cache_write_units=0)

    measured = binding_token_totals(task_token_records(store))["binding"]
    assert (measured["input"], measured["cache_read"]) == (30, 70)
    assert cache_hit_rate(measured) == 0.7

    _observe(store, task, "other-missing", "timeout", execution_id="other-execution", status="UNKNOWN")
    mixed = binding_token_totals(task_token_records(store))["binding"]
    assert (mixed["input"], mixed["cache_read"]) == (30, 70)
    assert mixed["cache_read_unknown_tasks"] == 1
    assert cache_hit_rate(mixed) is None


def test_partial_reconciliation_does_not_remove_known_local_subtotals():
    store = TaskStore(":memory:")
    task = _task(store, "binding", "codex")
    _observe(store, task, "local", "native_summary", input_units=20, output_units=5, cache_read_units=80)
    _observe(store, task, "incomplete", "magpie_measured", input_units=130, output_units=20)

    record, = task_token_records(store)
    assert record["cache_read_partial"] is True
    assert (record["tokens"]["input"], record["tokens"]["cache_read"], record["tokens"]["output"]) == (20, 80, 5)
    assert cache_hit_rate(binding_token_totals([record])["binding"]) is None


def _bind_executor_gateway(store, task, inputs, *, legacy=False):
    from reverse_agent.model_access.magpie_usage import parse_usage_request
    from reverse_agent.platform_v1.real_settlement import reconcile_task_usage_from_magpie
    from test_magpie_reported_credit_receipts import _wire

    store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="executor request",
                    metadata={"agent_session_id": "s", "request_ids": ["r1"],
                              "role": "executor", "execution_id": task.execution_id})
    row = parse_usage_request(_wire("r1", 3 if inputs else 0, session="s", model="gpt-5",
                                   cost=0.125 if inputs else 0, **{"in": inputs, "out": 0}))
    if legacy:
        row.pop("reported_credits")
    result = reconcile_task_usage_from_magpie(store, task, usage_rows=[row])
    assert result.get("reported_credit_receipt_status") == (None if legacy else "retained")
    assert result["status"] == "reconciled"


@pytest.mark.parametrize("kind", ["gateway", "unbound", "message"])
@pytest.mark.parametrize("review", [True, False])
def test_task_tokens_feedback_and_settlement_price_the_same_observations(kind, review):
    from reverse_agent.model_access.pricing import equivalent_cost
    from reverse_agent.platform_v1.magpie_usage_ingest import reconcile_task_settlements

    store = TaskStore(":memory:")
    task = _task(store, "gpt-5", "codex")
    rows = [("native_summary", "local"), ("magpie_measured", "gateway")] if kind != "message" else [
        ("step_finish", "msg:part"), ("assistant_message", "msg")]
    if review:
        rows.append(("assistant_message", "review"))
    try:
        expected = 0
        for source, identity in rows:
            other = identity == "review"
            model = "gpt-6.1-sol" if other else "gpt-5"
            amount = 20_000 if other else 100_000
            if source in {"magpie_measured", "assistant_message"}:
                expected += equivalent_cost(model, {"input": amount})["usd"]
            if kind == "gateway" and source == "magpie_measured":
                _bind_executor_gateway(store, task, amount)
                continue
            store.append_usage_observation(
                task.id, observation_id=identity, execution_id=task.execution_id,
                role="reviewer" if other else "executor", source_kind=source, source_id=identity,
                model_id=model, provider_id="openai", status="OBSERVED", input_units=amount,
                output_units=0, cache_read_units=0, cache_write_units=0, reasoning_units=0,
            )
        original = store.list_usage_observations(task.id)
        record, = task_token_records(store)
        assert record["tokens"]["input"] == (120_000 if review else 100_000)
        settled = reconcile_task_settlements(store, [])["tasks"][task.id]
        estimate = None if kind == "unbound" and review else round(expected, 6)
        assert settled["list_price_estimate_usd"] == estimate
        assert usage_ledger.task_feedback_metrics(store, task.id)["cost_units"] == estimate
        assert not settled["confirmed_zero"] and settled["credit_debit"] is None
        assert store.list_usage_observations(task.id) == original
    finally:
        store._conn.close()


@pytest.mark.parametrize("status", ["OBSERVED", "UNKNOWN"])
def test_zero_gateway_run_does_not_settle_an_independent_review_as_free(status):
    from reverse_agent.platform_v1.magpie_usage_ingest import parse_usage_csv, reconcile_task_settlements

    store = TaskStore(":memory:")
    task = _task(store, "gpt-5", "codex", completed={"agent_session_id": "s"})
    row, = parse_usage_csv(
        "time,request_id,provider,provider_account,session,agent,served_model,input_tokens,output_tokens,cost_usd,credits\n"
        "2026-12-01T13:00:00Z,r1,codex,fixture,s,codex,gpt-5,0,0,0,0\n")
    try:
        _bind_executor_gateway(store, task, 0)
        observed = status == "OBSERVED"
        store.append_usage_observation(
            task.id, observation_id="reviewer", execution_id=task.execution_id, role="reviewer",
            source_kind="assistant_message", source_id="reviewer", model_id="gpt-5", provider_id="codex", status=status,
            input_units=20_000 if observed else None, output_units=0 if observed else None,
            cache_read_units=0 if observed else None, cache_write_units=0 if observed else None,
            reasoning_units=0 if observed else None, cost_micro_units=20_000 if observed else None,
        )
        settled = reconcile_task_settlements(store, [row], coverage_window=(0, 2e9))["tasks"][task.id]
        assert not settled["confirmed_zero"] and not settled["attribution_complete"]
        assert settled["credit_debit"] is None and settled["reported_credits_subtotal"] == 0
        assert settled["list_price_estimate_usd"] == (0.025 if status == "OBSERVED" else None)
    finally:
        store._conn.close()


@pytest.fixture
def cold_quota_history():
    store = TaskStore(":memory:")
    model = "gpt-5.4"
    completed = {"models": [model], "turn_count": 4}
    complete = _task(store, "binding", "codex", completed=completed)
    _observe(store, complete, "complete", "native_summary", input_units=20_000,
             output_units=5_000, cache_read_units=40_000)
    mixed = _task(store, "binding", "codex", completed=completed)
    _observe(store, mixed, "mixed-known", "native_summary", input_units=20_000,
             output_units=5_000, cache_read_units=0)
    _observe(store, mixed, "mixed-unknown", "native_summary", input_units=20_000, output_units=5_000)
    return store, complete.id, mixed.id, model


def test_native_cold_quota_excludes_incomplete_cache_samples(cold_quota_history):
    store, complete_id, mixed_id, model = cold_quota_history

    def cold_need(records, *, min_samples=1):
        return quota_reservation.task_need(
            records, binding="binding", kind="code", difficulty="unknown", model=model,
            min_samples=min_samples, cold_turn_split=True, clock=lambda: 2_000_000_000.0,
        )

    estimates = usage_ledger.estimation_records(store)
    complete_need = cold_need([record for record in estimates if record["task_id"] == complete_id])
    assert complete_need["cold_start"]
    assert complete_need["tokens"]["cache_read"] == {"median": 30_000, "p80": 30_000, "samples": 1}
    combined = cold_need(estimates)
    assert combined["tokens"]["cache_read"] == complete_need["tokens"]["cache_read"]
    assert combined["tokens"]["input"] == complete_need["tokens"]["input"]
    assert combined["units"] == complete_need["units"]
    assert cold_need(estimates, min_samples=2)["uncertain"] is True

    partial_only = cold_need([record for record in estimates if record["task_id"] == mixed_id])
    assert partial_only["tokens"]["cache_read"]["samples"] == 0
    assert partial_only["tokens"]["input"]["median"] == 64_000
    assert partial_only["uncertain"] is True


def test_legacy_quota_uses_only_complete_cache_samples_from_the_ledger(cold_quota_history):
    store, complete_id, mixed_id, model = cold_quota_history
    reported = task_token_records(store)
    complete = next(record for record in reported if record["task_id"] == complete_id)
    partial = next(record for record in reported if record["task_id"] == mixed_id)
    assert partial["cache_read_partial"] is True and partial["tokens"]["cache_read"] == 0
    complete_typical = quota_guard.typical_task_units([complete], "binding", model)
    assert complete_typical is not None
    assert quota_guard.typical_task_units(reported, "binding", model) == complete_typical
    assert quota_guard.typical_task_units([partial], "binding", model) is None

    zero = _task(store, "zero", "codex", completed={"models": [model], "turn_count": 4})
    _observe(store, zero, "zero", "native_summary",
             input_units=20_000, output_units=5_000, cache_read_units=0)
    assert quota_guard.typical_task_units(task_token_records(store), "zero", model) is not None


def test_assistant_total_replaces_persisted_parts_for_its_message():
    store = TaskStore(":memory:")
    task = _task(store, "binding", "opencode")
    counters = {"input_units": 20, "output_units": 5, "reasoning_units": 0,
                "cache_read_units": 80, "cache_write_units": 0}
    _observe(store, task, "part", "step_finish", source_id="message-a:part-1", status="OBSERVED", **counters)
    _observe(store, task, "part-missing", "step_finish", source_id="message-a:part-2", status="UNKNOWN")
    _observe(store, task, "message", "assistant_message", source_id="message-a", status="OBSERVED", **counters)

    complete = binding_token_totals(task_token_records(store))["binding"]
    assert (complete["input"], complete["cache_read"]) == (20, 80)
    assert cache_hit_rate(complete) == 0.8

    _observe(store, task, "other-missing", "step_finish", source_id="message-b:part-1", status="UNKNOWN")
    mixed = binding_token_totals(task_token_records(store))["binding"]
    assert (mixed["input"], mixed["cache_read"]) == (20, 80)
    assert cache_hit_rate(mixed) is None


@pytest.mark.parametrize("kind", ["codex", "claude_code"])
@pytest.mark.parametrize("reported_reads", [None, 0])
def test_native_completion_fallback_distinguishes_missing_cache_reads_from_zero(kind, reported_reads):
    store = TaskStore(":memory:")
    usage = {"input_tokens": 25, "output_tokens": 5}
    if reported_reads is not None:
        usage["cached_input_tokens"] = reported_reads
    _task(store, "binding", kind, completed={"token_usage": usage})

    records = task_token_records(store)
    assert records[0]["tokens"] == {
        "input": 25, "cache_read": reported_reads, "cache_write": None, "output": 5, "reasoning": None,
    }
    totals = binding_token_totals(records)["binding"]
    assert totals["cache_read_unknown_tasks"] == int(reported_reads is None)
    assert cache_hit_rate(totals) == (None if reported_reads is None else 0.0)


def test_claude_stream_keeps_rate_limits_cache_writes_models_and_cli_cost():
    parser = ClaudeStreamJson()
    parser.feed(b'{"type":"rate_limit_event","rate_limit_info":{"status":"allowed","resetsAt":1792000000,'
                b'"rateLimitType":"five_hour","utilization":0.4,"surpriseField":"dropped"},"session_id":"s"}\n'
                b'{"type":"system","subtype":"init","session_id":"s"}\n'
                b'{"type":"rate_limit_event","rate_limit_info":{"status":"allowed_warning","resetsAt":1792100000,'
                b'"rateLimitType":"five_hour","utilization":0.9}}\n'
                b'{"type":"rate_limit_event","rate_limit_info":{"status":"allowed","rateLimitType":"seven_day"}}\n'
                b'{"type":"rate_limit_event","rate_limit_info":"not an object"}\n'
                b'{"type":"result","subtype":"success","is_error":false,"result":"done","total_cost_usd":0.05,'
                b'"modelUsage":{"claude-sonnet-5-5":{"inputTokens":3}},"usage":{"input_tokens":3,'
                b'"cache_read_input_tokens":100,"cache_creation_input_tokens":20,"output_tokens":7}}\n')
    turn = parser.finish()
    assert turn.rate_limits == [
        {"status": "allowed_warning", "window": "five_hour", "resets_at": 1792100000, "utilization": 0.9},
        {"status": "allowed", "window": "seven_day"}]
    assert turn.usage == {"input_tokens": 3, "cached_input_tokens": 100, "output_tokens": 7,
                          "cache_write_input_tokens": 20}
    assert turn.models == ["claude-sonnet-5-5"] and turn.reported_cost_usd == 0.05


def test_latest_claude_notices_come_from_the_given_bindings_only():
    store = TaskStore(":memory:")
    _task(store, "claude-sonnet", "claude_code", completed={
        "_at": "2026-10-14T04:00:00Z", "rate_limits": [{"status": "allowed", "window": "five_hour"}]})
    _task(store, "relay-glm", "claude_code", completed={
        "_at": "2026-10-14T06:00:00Z", "rate_limits": [{"status": "rejected", "window": "five_hour"}]})
    assert latest_rate_limits(store, ["claude-sonnet"]) == (
        [{"status": "allowed", "window": "five_hour"}], "2026-10-14T04:00:00Z")
    assert latest_rate_limits(store, []) is None


def test_quota_windows_are_normalized_and_a_passed_reset_is_not_zero_use():
    now = 1_792_000_000
    codex = codex_rate_limits({"rate_limits": {
        "primary": {"used_percent": 49.0, "window_minutes": 300, "resets_at": now + 3600},
        "secondary": {"used_percent": 40.0, "window_minutes": 10080, "resets_at": now - 1},
        "plan_type": "plus", "credits": {"has_credits": False, "unlimited": False, "balance": "0"}}},
        "2026-10-14T04:44:18Z", now=now)
    assert [(w["window"], w["used_percent"], w["reset_passed"]) for w in codex["windows"]] == [
        ("five_hour", 49.0, False), ("weekly", 40.0, True)]
    assert codex["plan"] == "plus" and codex["provenance"] == "OFFICIAL_VIA_CLI"
    claude = claude_rate_limits([{"status": "allowed", "window": "seven_day", "utilization": 0.25,
                                  "resets_at": now + 10}], "t", now=now)
    assert claude["windows"][0] | {} == {"window": "weekly", "used_percent": 25.0, "status": "allowed",
                                         "resets_at": claude["windows"][0]["resets_at"], "window_minutes": None,
                                         "reset_passed": False}
    assert claude_rate_limits([], None)["state"] == "UNKNOWN"


def test_codex_session_logs_are_read_for_rate_limits_only(tmp_path):
    day = tmp_path / "sessions" / "2026" / "10" / "14"
    day.mkdir(parents=True)
    log = day / "rollout-1.jsonl"
    lines = [
        {"timestamp": "2026-10-14T04:00:00Z", "type": "event_msg",
         "payload": {"type": "token_count", "rate_limits": {"primary": {"used_percent": 10.0, "window_minutes": 300,
                                                                        "resets_at": 1792000000}}}},
        {"timestamp": "2026-10-14T04:10:00Z", "type": "response_item",
         "payload": {"type": "message", "content": "secret conversation text"}},
        {"timestamp": "2026-10-14T04:20:00Z", "type": "event_msg",
         "payload": {"type": "token_count", "rate_limits": {"primary": {"used_percent": 30.0, "window_minutes": 300,
                                                                        "resets_at": 1792000000}}}},
    ]
    log.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    now = time.time()
    os.utime(log, (now, now))
    quota = read_codex_quota(tmp_path, now=now)
    assert quota["observed_at"] == "2026-10-14T04:20:00Z" and quota["windows"][0]["used_percent"] == 30.0
    assert "secret" not in json.dumps(quota)
    assert read_codex_quota(tmp_path / "missing")["state"] == "UNKNOWN"


def _reservations(store, *rows):
    store._conn.execute(
        "CREATE TABLE IF NOT EXISTS platform_budget_reservations (task_id TEXT, claim_epoch INTEGER, binding_ref TEXT, "
        "state TEXT, settlement_json TEXT, reconciled_at TEXT)")
    for row in rows:
        store._conn.execute("INSERT INTO platform_budget_reservations (task_id, claim_epoch, binding_ref, state, "
                            "settlement_json, reconciled_at) VALUES (?, 1, 'b', ?, ?, '2026-11-14T05:00:00Z')", row)
    store._conn.commit()


def test_a_reservation_without_a_readable_settlement_is_skipped():
    from reverse_agent.platform_v1.usage_ledger import estimation_records
    store = TaskStore(":memory:")
    settled = {"estimate": {"estimate": {"kind": "code", "difficulty": 3}},
               "tokens": {"input": 10, "cache_read": 0, "output": 5}, "turn_count": 2}
    _reservations(store, ("t-null", "RECONCILED", None), ("t-bad", "RECONCILED", "{not json"),
                  ("t-list", "RECONCILED", "[]"), ("t-ok", "RECONCILED", json.dumps(settled)))
    learned = [r for r in estimation_records(store) if r.get("source") == "claim_settlement"]
    assert [r["task_id"] for r in learned] == ["t-ok"]


def test_ledger_reads_wait_for_the_store_lock():
    """2026-11-14: unlocked reads raced the coordinator on the shared connection."""
    import threading
    from reverse_agent.platform_v1.usage_ledger import (
        estimation_records, latest_rate_limits, task_feedback_metrics)
    store = TaskStore(":memory:")
    calls = (lambda: task_token_records(store), lambda: estimation_records(store),
             lambda: latest_rate_limits(store, ["b"]), lambda: task_feedback_metrics(store, "t"))
    for call in calls:
        finished = threading.Event()
        with store._lock:
            worker = threading.Thread(target=lambda: (call(), finished.set()), daemon=True)
            worker.start()
            assert not finished.wait(0.2)  # blocked while another thread holds the store
        assert finished.wait(5)
        worker.join(5)


def test_partial_native_summary_rows_feed_token_records_and_feedback_without_double_reasoning():
    from reverse_agent.model_access.pricing import equivalent_cost
    from reverse_agent.platform_v1.usage_ledger import task_feedback_metrics
    store = TaskStore(":memory:")
    t_codex = store.create_task(title="codex", executor_kind="codex", binding_ref="b-codex")
    t_claude = store.create_task(title="claude", executor_kind="claude_code", binding_ref="b-claude")
    t_claude_missing_cw = store.create_task(title="claude-nocw", executor_kind="claude_code", binding_ref="b-claude-nocw")
    t_opencode_partial = store.create_task(title="opencode-timeout", executor_kind="opencode", binding_ref="b-opencode-timeout")
    for tid in (t_codex.id, t_claude.id, t_claude_missing_cw.id, t_opencode_partial.id):
        store._conn.execute("UPDATE tasks SET status = 'READY_FOR_REVIEW' WHERE id = ?", (tid,))
    store._conn.commit()
    # Codex native_summary: reasoning already folded into output_units, cache_write_units is None.
    store.append_usage_observation(
        t_codex.id, observation_id="o-codex", execution_id=t_codex.execution_id, role="executor",
        model_id="gpt-5", provider_id="openai", source_kind="native_summary", source_id="s-codex",
        status="PARTIAL", input_units=1000, output_units=250, reasoning_units=100,
        cache_read_units=400, cache_write_units=None, cost_micro_units=None,
    )
    # Claude native_summary: reasoning_units is None while input/output/cache read/write are observed.
    store.append_usage_observation(
        t_claude.id, observation_id="o-claude", execution_id=t_claude.execution_id, role="executor",
        model_id="claude-sonnet-5-5", provider_id="claude-code", source_kind="native_summary", source_id="s-claude",
        status="PARTIAL", input_units=200, output_units=100, reasoning_units=None,
        cache_read_units=5000, cache_write_units=300, cost_micro_units=None,
    )
    # Anthropic native_summary missing cache_write_units must stay UNKNOWN in feedback pricing.
    store.append_usage_observation(
        t_claude_missing_cw.id, observation_id="o-claude-nocw", execution_id=t_claude_missing_cw.execution_id,
        role="executor", model_id="claude-sonnet-5-5", provider_id="claude-code",
        source_kind="native_summary", source_id="s-claude-nocw", status="PARTIAL",
        input_units=200, output_units=100, reasoning_units=None, cache_read_units=5000,
        cache_write_units=None, cost_micro_units=None,
    )
    # OpenCode timeout-downgraded PARTIAL step_finish row stays excluded from task_token_records.
    store.append_usage_observation(
        t_opencode_partial.id, observation_id="o-oc-part", execution_id=t_opencode_partial.execution_id,
        role="executor", model_id="gpt-5", provider_id="openai",
        source_kind="step_finish", source_id="s-oc-part", status="PARTIAL",
        input_units=999, output_units=111, reasoning_units=0, cache_read_units=0,
        cache_write_units=0, cost_micro_units=0,
    )
    by_binding = {r["binding_ref"]: r for r in task_token_records(store)}
    assert by_binding["b-codex"]["source"] == "usage_observation"
    assert by_binding["b-codex"]["tokens"] == {
        "input": 1000, "cache_read": 400, "cache_write": None, "output": 250, "reasoning": 100,
    }
    assert by_binding["b-claude"]["source"] == "usage_observation"
    assert by_binding["b-claude"]["tokens"] == {
        "input": 200, "cache_read": 5000, "cache_write": 300, "output": 100, "reasoning": None,
    }
    assert by_binding["b-opencode-timeout"]["tokens"] is None
    codex_metrics = task_feedback_metrics(store, t_codex.id)
    claude_metrics = task_feedback_metrics(store, t_claude.id)
    nocw_metrics = task_feedback_metrics(store, t_claude_missing_cw.id)
    expected_codex_usd = equivalent_cost("gpt-5", {"input": 1000, "cache_read": 400, "cache_write": 0, "output": 250})["usd"]
    assert codex_metrics["cost_state"] == "ESTIMATED_LIST_PRICE" and codex_metrics["cost_units"] == round(expected_codex_usd, 6)
    assert claude_metrics["cost_state"] == "ESTIMATED_LIST_PRICE" and claude_metrics["cost_units"] > 0
    assert nocw_metrics["cost_state"] == "UNKNOWN" and nocw_metrics["cost_units"] is None
    store._conn.close()


@pytest.mark.parametrize("total_kind,part_kind", [
    ("magpie_measured", "native_summary"), ("assistant_message", "step_finish"),
])
@pytest.mark.parametrize("backwards", [False, True])
def test_contradictory_zero_cannot_erase_positive_work(total_kind, part_kind, backwards):
    from reverse_agent.platform_v1.magpie_usage_ingest import parse_usage_csv, reconcile_task_settlements

    store = TaskStore(":memory:")
    task = _task(store, "binding", "codex", completed={"agent_session_id": "s"})
    original = [(total_kind, "msg", 0), (part_kind, "msg:part", 100_000)]
    try:
        for kind, identity, amount in original[::-1] if backwards else original:
            store.append_usage_observation(
                task.id, observation_id=identity, execution_id=task.execution_id, role="executor",
                source_kind=kind, source_id=identity, model_id="gpt-5", provider_id="codex", status="OBSERVED",
                input_units=amount, output_units=0, cache_read_units=0, cache_write_units=0, reasoning_units=0)
        receipt, = parse_usage_csv(
            "time,request_id,provider,provider_account,session,agent,served_model,input_tokens,output_tokens,cost_usd,credits\n"
            "2026-12-01T13:00:00Z,r1,codex,fixture,s,codex,gpt-5,0,0,0,0\n")
        settled = reconcile_task_settlements(store, [receipt], coverage_window=(0, 2e9))["tasks"][task.id]
        assert not settled["confirmed_zero"] and settled["credit_debit"] is None
        assert settled["list_price_estimate_usd"] is None
        assert usage_ledger.task_feedback_metrics(store, task.id)["cost_units"] is None
        assert settled["tokens"]["input"] == 100_000
    finally:
        store._conn.close()


@pytest.mark.parametrize("unresolved", ["paid", "cleanup"])
def test_zero_gateway_does_not_overwrite_a_local_charge_or_unconfirmed_cleanup(unresolved):
    from reverse_agent.platform_v1.magpie_usage_ingest import parse_usage_csv, reconcile_task_settlements

    store = TaskStore(":memory:")
    task = _task(store, "binding", "codex", completed={"agent_session_id": "s"})
    try:
        for kind, source, state, cash in [
            ("magpie_measured", "gateway", "OBSERVED", 0),
            (("native_summary", "local", "OBSERVED", 5) if unresolved == "paid"
             else ("cleanup_unconfirmed", "owned-tree", "UNKNOWN", None)),
        ]:
            n = 0 if state == "OBSERVED" else None
            store.append_usage_observation(
                task.id, observation_id=source, execution_id=task.execution_id, role="executor",
                model_id="gpt-5", provider_id="codex", source_kind=kind, source_id=source, status=state,
                input_units=n, output_units=n, cache_read_units=n, cache_write_units=n, reasoning_units=n,
                cost_micro_units=cash)
        receipt, = parse_usage_csv(
            "time,request_id,provider,provider_account,session,agent,served_model,input_tokens,output_tokens,cost_usd,credits\n"
            "2026-12-01T13:00:00Z,r1,codex,fixture,s,codex,gpt-5,0,0,0,0\n")
        result = reconcile_task_settlements(store, [receipt], coverage_window=(0, 2e9))["tasks"][task.id]
        assert not result["confirmed_zero"] and result["credit_debit"] is None
        assert usage_ledger.task_feedback_metrics(store, task.id)["cost_units"] is None
    finally:
        store._conn.close()


@pytest.mark.parametrize("kind,detail,state,expected", [
    ("assistant_message", "step_finish", "OBSERVED", 100_000),
    ("assistant_message", "step_finish", "PARTIAL", None),
    ("magpie_measured", "native_summary", "PARTIAL", 100_000),
])
@pytest.mark.parametrize("reverse", [False, True])
def test_partial_overlaps_cannot_inflate_list_prices(kind, detail, state, expected, reverse):
    from reverse_agent.platform_v1.magpie_usage_ingest import reconcile_task_settlements

    store = TaskStore(":memory:")
    try:
        task = _task(store, "binding", "opencode")
        data = [(kind, "m", "PARTIAL"), (detail, "m:1", state)]
        for source, key, status in data[::-1] if reverse else data:
            store.append_usage_observation(
                task.id, observation_id=key, execution_id=task.execution_id, role="executor",
                model_id="gpt-5", provider_id="openai", source_kind=source, source_id=key, status=status,
                input_units=100_000, output_units=0, cache_read_units=0, cache_write_units=0, reasoning_units=0)
        record, = task_token_records(store)
        assert (record["tokens"] or {}).get("input") == expected
        settlement = reconcile_task_settlements(store, [])["tasks"][task.id]
        assert settlement["list_price_estimate_usd"] is None
        assert usage_ledger.task_feedback_metrics(store, task.id)["cost_units"] is None
    finally:
        store._conn.close()


@pytest.mark.parametrize("tokens,fee", [(100_000, None), (100_000, 0.125), (0, 0.125)])
@pytest.mark.parametrize("multi", [True, False])
def test_positive_completion_survives_an_all_zero_gateway(tmp_path, tokens, fee, multi):
    from reverse_agent.platform_v1.magpie_usage_ingest import parse_usage_csv, reconcile_task_settlements

    models = ["claude-sonnet-5-5", "claude-opus-4-6"] if multi else ["claude-sonnet-5-5"]
    db = tmp_path / "completed.db"
    store = TaskStore(db)
    task = _task(store, "binding", "claude_code", completed={
        "agent_session_id": "s", "models": models, "cli_reported_cost_usd": fee,
        "token_usage": {"input_tokens": tokens, "output_tokens": 0, "cached_input_tokens": 0,
                        "cache_write_input_tokens": 0},
    })
    if multi:
        for model in models:
            store.append_usage_observation(
                task.id, observation_id=model, execution_id=task.execution_id, role="executor",
                model_id=model, provider_id="anthropic", source_kind="assistant_message",
                source_id="claude-turn-multi", status="UNKNOWN")
    store.append_usage_observation(
        task.id, observation_id="zero", execution_id=task.execution_id, role="executor",
        model_id=models[0], provider_id="anthropic", source_kind="magpie_measured", source_id="gateway",
        status="OBSERVED", input_units=0, output_units=0, cache_read_units=0, cache_write_units=0, reasoning_units=0)
    store._conn.close()

    store = TaskStore(db)
    try:
        receipt, = parse_usage_csv(
            "time,request_id,provider,provider_account,session,agent,served_model,input_tokens,output_tokens,cost_usd,credits\n"
            f"2026-12-01T13:00:00Z,r1,anthropic,fixture,s,claude,{models[0]},0,0,0,0\n")
        result = reconcile_task_settlements(store, [receipt], coverage_window=(0, 2e9))["tasks"][task.id]
        assert not result["confirmed_zero"] and not result["attribution_complete"]
        assert result["credit_debit"] is None and result["reported_credits_subtotal"] == 0
        assert result["tokens"]["input"] == tokens
        assert result["list_price_estimate_usd"] is None
        assert usage_ledger.task_feedback_metrics(store, task.id)["cost_units"] is None
    finally:
        store._conn.close()


@pytest.mark.parametrize("extra", ["identity", "reviewer", "zero_native", "review_after_event"])
def test_completion_usage_survives_other_evidence_on_the_same_task(extra):
    store = TaskStore(":memory:")
    try:
        task = _task(store, "binding", "claude_code", completed={
            "agent_session_id": "s", "models": ["a", "b"],
            "token_usage": {"input_tokens": 100, "cached_input_tokens": 5, "output_tokens": 10,
                            "cache_write_input_tokens": 0},
        })
        zeros = dict(input_units=0, output_units=0, cache_read_units=0, cache_write_units=0, reasoning_units=0)
        if extra != "review_after_event":
            _observe(store, task, "gw", "magpie_measured", status="OBSERVED", **zeros)
        if extra == "identity":
            store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="identity only",
                            metadata={"agent_session_id": "s"})
        elif extra in ("reviewer", "review_after_event"):
            store.append_usage_observation(
                task.id, observation_id="review", execution_id=task.execution_id, role="reviewer",
                model_id="gpt-5", provider_id="openai", source_kind="assistant_message", source_id="review",
                status="OBSERVED", **dict(zeros, input_units=20))
        else:
            _observe(store, task, "n", "native_summary", status="OBSERVED", **zeros)
        record, = task_token_records(store)
        assert record["tokens"]["input"] == (120 if extra.startswith("review") else 100)
        assert record["tokens"]["cache_read"] == 5 and record["tokens"]["output"] == 10
        assert usage_ledger.task_feedback_metrics(store, task.id)["cost_units"] is None
        from reverse_agent.platform_v1.magpie_usage_ingest import reconcile_task_settlements
        assert reconcile_task_settlements(store, [])["tasks"][task.id]["list_price_estimate_usd"] is None
    finally:
        store._conn.close()


@pytest.mark.parametrize("executor", ["codex", "claude_code"])
@pytest.mark.parametrize("status,kind,output,accepted", [
    ("OBSERVED", "native_summary", 2, True),
    ("PARTIAL", "native_summary", 2, True),
    ("PARTIAL", "native_summary", None, False),
    ("PARTIAL", "step_finish", 2, False),
])
def test_bound_credits_survive_a_native_summary_missing_optional_counters(executor, status, kind, output, accepted):
    from reverse_agent.platform_v1.magpie_usage_ingest import parse_usage_csv, reconcile_task_settlements

    store = TaskStore(":memory:")
    try:
        task = _task(store, "binding", executor, completed={"agent_session_id": "s"})
        optional = 0 if status == "OBSERVED" else None
        _observe(store, task, "local", kind, status=status, input_units=10, output_units=output,
                 cache_read_units=0, cache_write_units=optional, reasoning_units=optional)
        agent = "codex" if executor == "codex" else "claude"
        receipt, = parse_usage_csv(
            "time,request_id,provider,provider_account,session,agent,served_model,input_tokens,output_tokens,cost_usd,credits\n"
            f"2026-12-01T13:00:00Z,r1,gateway,fixture,s,{agent},fixture-model,10,2,0.1,1.25\n")

        def settle(row, coverage=(0, 2e9)):
            return reconcile_task_settlements(store, [row], coverage_window=coverage)["tasks"][task.id]

        result = settle(receipt)
        assert result["reported_credits_subtotal"] == 1.25 and not result["confirmed_zero"]
        assert result["credit_debit"] == (1.25 if accepted else None)
        assert result["attribution_complete"] is accepted
        for uncertain in (settle(receipt, None), settle(dict(receipt, provider="session-unknown")),
                          settle(dict(receipt, account_id=None))):
            assert uncertain["credit_debit"] is None and not uncertain["confirmed_zero"]
    finally:
        store._conn.close()


@pytest.mark.parametrize("stored", ["event", "native", "gateway", "both"])
def test_positive_claude_fee_without_usage_is_never_confirmed_free(tmp_path, stored):
    from reverse_agent.platform_v1.magpie_usage_ingest import parse_usage_csv, reconcile_task_settlements

    parser = ClaudeStreamJson()
    parser.feed(b'{"type":"system","subtype":"init","session_id":"s"}\n'
                b'{"type":"result","subtype":"success","is_error":false,"result":"ok","total_cost_usd":0.125,'
                b'"modelUsage":{"claude-sonnet-5-5":{"inputTokens":0}},"usage":{"input_tokens":0,'
                b'"cache_read_input_tokens":0,"cache_creation_input_tokens":0,"output_tokens":0}}\n')
    turn = parser.finish()
    assert turn.reported_cost_usd == 0.125 and turn.models == ["claude-sonnet-5-5"]
    db = tmp_path / "cli.sqlite"
    store = TaskStore(db)
    task = _task(store, "binding", "claude_code", completed={
        "agent_session_id": "s", "models": turn.models, "token_usage": turn.usage,
        "cli_reported_cost_usd": turn.reported_cost_usd})
    try:
        for kind in {"event": (), "native": ("native_summary",), "gateway": ("magpie_measured",),
                     "both": ("native_summary", "magpie_measured")}[stored]:
            native = kind == "native_summary"
            store.append_usage_observation(
                task.id, observation_id=kind, execution_id=task.execution_id, role="executor",
                model_id=turn.models[0], provider_id="anthropic", source_kind=kind, source_id=kind,
                status="PARTIAL" if native else "OBSERVED", input_units=0, output_units=0,
                cache_read_units=0, cache_write_units=0, reasoning_units=None if native else 0)
    finally:
        store._conn.close()
    store = TaskStore(db)
    try:
        receipt, = parse_usage_csv(
            "time,request_id,provider,provider_account,session,agent,served_model,input_tokens,output_tokens,cost_usd,credits\n"
            "2026-12-01T13:00:00Z,r1,anthropic,fixture,s,claude,claude-sonnet-5-5,0,0,0,0\n")
        outcome = reconcile_task_settlements(store, [receipt], coverage_window=(0, 2e9))["tasks"][task.id]
        assert outcome["reported_credits_subtotal"] == 0
        assert not outcome["confirmed_zero"] and outcome["credit_debit"] is None
        assert not outcome["attribution_complete"] and outcome["list_price_estimate_usd"] is None
        assert usage_ledger.task_feedback_metrics(store, task.id)["cost_units"] is None
    finally:
        store._conn.close()


@pytest.mark.parametrize("state", ["missing_role", "partial_role", "session_collision", "request_collision"])
def test_unproven_overlap_preserves_the_gateway_subtotal_without_pricing(state):
    from reverse_agent.platform_v1.magpie_usage_ingest import reconcile_task_settlements

    store = TaskStore(":memory:")
    task = _task(store, "gpt-5", "codex")
    try:
        _bind_executor_gateway(store, task, 100_000, legacy=state in {"missing_role", "partial_role"})
        if state == "session_collision":
            store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="competing role",
                            metadata={"agent_session_id": "s", "role": "reviewer", "execution_id": task.execution_id})
        metrics = {"input_units": 20_000, "output_units": 0, "cache_read_units": 0, "cache_write_units": 0,
                   "reasoning_units": 0}
        status = {"missing_role": "UNKNOWN", "partial_role": "PARTIAL"}.get(state, "OBSERVED")
        store.append_usage_observation(
            task.id, observation_id="review", execution_id=task.execution_id, role="reviewer", model_id="gpt-5",
            provider_id="openai", source_kind="assistant_message", status=status,
            source_id="r1" if state == "request_collision" else "review", **(metrics if status != "UNKNOWN" else {}))
        record, = task_token_records(store)
        assert record["tokens"]["input"] == 100_000
        assert usage_ledger.task_feedback_metrics(store, task.id)["cost_units"] is None
        settled = reconcile_task_settlements(store, [])["tasks"][task.id]
        assert settled["list_price_estimate_usd"] is None and not settled["confirmed_zero"]
        assert not settled["attribution_complete"] and settled["credit_debit"] is None
    finally:
        store._conn.close()


@pytest.mark.parametrize("binding", ["roles", "unlabelled", "legacy", "partial", "collision",
                                     "session_collision", "request_reused", "local_partial", "local_missing",
                                     "local_unbound", "local_over", "local_cleanup", "local_uncovered_session",
                                     "local_unlabelled_session", "local_multi_session", "local_nonzero",
                                     "local_counter_conflict", "complete_multi_session"])
@pytest.mark.parametrize("reverse", [False, True])
def test_one_task_gateway_aggregate_cannot_double_sequential_roles(tmp_path, binding, reverse):
    from reverse_agent.model_access.magpie_usage import parse_usage_request
    from reverse_agent.platform_v1.magpie_usage_ingest import reconcile_task_settlements
    from reverse_agent.platform_v1.real_settlement import reconcile_task_usage_from_magpie
    from test_magpie_reported_credit_receipts import _wire

    db = tmp_path / "roles.sqlite"
    store = TaskStore(db)
    task = store.create_task(title="team", executor_kind="opencode", binding_ref="gpt-5",
                             orchestration_mode="sequential_team")
    try:
        store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
        gateway = []
        for role, quantity in [("planner", 10_000), ("coder", 30_000), ("reviewer", 20_000)]:
            session, rid = f"session-{role}", f"rid-{role}"
            meta = {"agent_session_id": session, "request_ids": [rid]}
            store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="response", metadata=meta)
            if binding not in {"unlabelled", "local_unbound"}:
                store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="done", metadata=dict(
                    meta, role=role, execution_id=task.execution_id))
            local_status = (
                {"planner": "OBSERVED", "coder": "PARTIAL", "reviewer": "UNKNOWN"}[role]
                if binding in {"local_partial", "local_unbound", "local_over", "local_cleanup",
                               "local_uncovered_session", "local_unlabelled_session", "local_multi_session",
                               "local_nonzero", "local_counter_conflict"} else "OBSERVED"
            )
            local_quantity = 70_000 if binding == "local_over" and role == "planner" else quantity
            scale = quantity // 10_000 if binding in {"local_nonzero", "local_counter_conflict"} else 0
            wire_counters = {"out": 7 * scale, "cache_read": 11 * scale,
                             "cache_write": 13 * scale, "reasoning": 3 * scale}
            local_cache_read = 67 if binding == "local_counter_conflict" and role == "planner" else wire_counters["cache_read"]
            if binding != "local_missing" or role != "reviewer":
                store.append_usage_observation(
                    task.id, observation_id=role, execution_id=task.execution_id, role=role,
                    model_id="gpt-5", provider_id="openai", source_kind="assistant_message", source_id=f"msg-{role}",
                    status=local_status, **({} if local_status == "UNKNOWN" else dict(
                        input_units=local_quantity, output_units=wire_counters["out"],
                        cache_read_units=local_cache_read, cache_write_units=wire_counters["cache_write"],
                        reasoning_units=wire_counters["reasoning"])))
            wire = parse_usage_request(_wire(rid, 3, session=session, model="gpt-5", **{"in": quantity, **wire_counters}))
            if binding == "legacy":
                wire.pop("reported_credits")
            if binding != "partial" or role != "reviewer":
                gateway.append(wire)
        if binding == "collision":
            store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="other",
                            metadata={"request_id": "rid-coder", "role": "planner"})
        if binding == "session_collision":
            store.add_event(task.id, event_type="EXECUTOR_RUNNING", title="other",
                            metadata={"agent_session_id": "session-coder", "role": "planner"})
        if binding == "request_reused":
            store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="other",
                            metadata={"agent_session_id": "session-planner", "request_ids": ["rid-coder"]})
        if binding in {"local_uncovered_session", "local_unlabelled_session", "local_multi_session",
                       "complete_multi_session"}:
            extra_meta = {"agent_session_id": "extra-coder-session", "execution_id": task.execution_id}
            if binding != "local_unlabelled_session":
                extra_meta["role"] = "coder"
            if binding in {"local_multi_session", "complete_multi_session"}:
                extra_meta["request_ids"] = ["rid-extra-coder"]
                gateway.append(parse_usage_request(_wire(
                    "rid-extra-coder", 3, session="extra-coder-session", model="gpt-5", **{"in": 5_000, "out": 0})))
            store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="extra session", metadata=extra_meta)
            store.append_usage_observation(
                task.id, observation_id="extra-coder", execution_id=task.execution_id, role="coder",
                model_id="gpt-5", provider_id="openai", source_kind="assistant_message", source_id="msg-extra-coder",
                status="OBSERVED", input_units=5_000 if binding in {"local_multi_session", "complete_multi_session"} else 20_000,
                output_units=0, cache_read_units=0, cache_write_units=0, reasoning_units=0)
        if binding == "local_cleanup":
            store.append_usage_observation(
                task.id, observation_id="cleanup", execution_id=task.execution_id, role="coder",
                model_id="gpt-5", provider_id="openai", source_kind="cleanup_unconfirmed",
                source_id="owned-tree", status="UNKNOWN")
        result = reconcile_task_usage_from_magpie(store, task, usage_rows=gateway[::-1] if reverse else gateway)
        assert result["requests"] == len(gateway)
        assert result["observation_status"] == "OBSERVED"
    finally:
        store._conn.close()
    store = TaskStore(db)
    try:
        original = store.list_usage_observations(task.id)
        assert len(original) == {"local_missing": 3, "local_cleanup": 5, "local_uncovered_session": 5,
                                 "local_unlabelled_session": 5, "local_multi_session": 5,
                                 "complete_multi_session": 5}.get(binding, 4)
        aggregate, = [r for r in original if r.source_kind == "magpie_measured"]
        assert aggregate.status == "OBSERVED"
        assert aggregate.input_units == {"partial": 40_000, "local_multi_session": 65_000,
                                         "complete_multi_session": 65_000}.get(binding, 60_000)
        if binding in {"local_partial", "local_missing", "local_unbound", "local_over", "local_cleanup",
                       "local_uncovered_session", "local_unlabelled_session", "local_multi_session", "local_nonzero",
                       "local_counter_conflict", "complete_multi_session"}:
            from reverse_agent.platform_v1.real_settlement import gateway_receipt_roles
            rows = store._conn.execute("SELECT * FROM task_usage_observations WHERE task_id=?", (task.id,)).fetchall()
            gateway_row, = [r for r in rows if r["source_kind"] == "magpie_measured"]
            locals_ = [r for r in rows if r["source_kind"] != "magpie_measured"]
            expected_roles = set() if binding == "local_unbound" else {"planner", "coder", "reviewer"}
            assert gateway_receipt_roles(store, gateway_row, locals_) == expected_roles
            strict_roles = set() if binding in {"local_uncovered_session", "local_unlabelled_session",
                                                "local_multi_session", "complete_multi_session"} else expected_roles
            assert gateway_receipt_roles(
                store, gateway_row, locals_, require_unique_role_sessions=True) == strict_roles
        record, = task_token_records(store)
        expected_tokens = {"local_unbound": 10_000, "local_over": 70_000, "local_uncovered_session": 30_000,
                           "local_unlabelled_session": 30_000, "local_multi_session": 15_000,
                           "local_counter_conflict": 10_000, "complete_multi_session": 65_000}.get(binding, 60_000)
        assert record["tokens"]["input"] == expected_tokens
        assert binding_token_totals([record])["gpt-5"]["input"] == expected_tokens
        if binding in {"local_partial", "local_missing", "local_cleanup", "local_nonzero"}:
            assert record["cache_read_partial"] is True
        if binding in {"local_nonzero", "local_counter_conflict"}:
            assert (aggregate.output_units, aggregate.cache_read_units, aggregate.cache_write_units,
                    aggregate.reasoning_units) == (42, 66, 78, 18)
            expected_other = (60, 66, 78, 18) if binding == "local_nonzero" else (10, 67, 13, 3)
            assert tuple(record["tokens"][k] for k in ("output", "cache_read", "cache_write", "reasoning")) == expected_other
            binding_totals = binding_token_totals([record])["gpt-5"]
            assert tuple(binding_totals[k] for k in ("output", "cache_read", "cache_write", "reasoning")) == expected_other
        expected = {"roles": 0.075, "complete_multi_session": 0.08125}.get(binding)
        assert usage_ledger.task_feedback_metrics(store, task.id)["cost_units"] == expected
        price = reconcile_task_settlements(store, [])["tasks"][task.id]
        assert price["list_price_estimate_usd"] == expected
        assert not price["confirmed_zero"]
        assert not price["attribution_complete"] and price["credit_debit"] is None
        assert store.list_usage_observations(task.id) == original
    finally:
        store._conn.close()
