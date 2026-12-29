"""Ambiguous or partial evidence must never become a complete cost claim."""
import hashlib
import json
from itertools import permutations

import pytest

from reverse_agent.platform_v1.magpie_usage_ingest import (
    correlate_usage, cost_basis_values, cost_facts, economics_runs, merge_into_cache, parse_usage_csv,
    read_cache, reconcile_task_settlements,
)


def attempts(*sessions):
    return [dict(task_id=str(i), executor_kind="codex", mode="single",
                 started_at=1793793500, finished_at=1793793700, accepted=True,
                 agent_session_id=session) for i, session in enumerate(sessions)]


def request(identity, session):
    return dict(request_id=identity, session=session, time="2026-11-04T12:00:00Z",
                agent="codex", reported_cost_usd=3., billing_class="payg")


def test_named_api_account_is_not_assumed_to_be_a_subscription():
    row = parse_usage_csv("request_id,time,provider_account,provider_key_id,cost_usd\n"
                          "api,2026-11-04T12:00:00Z,paid-account,key,3\n")[0]
    assert row["billing_class"] == "payg"
    assert cost_basis_values(row)["cash_cost_usd"] == 3


def test_account_name_without_billing_evidence_stays_unknown():
    row = parse_usage_csv("request_id,time,provider_account,cost_usd\n"
                          "api,2026-11-04T12:00:00Z,account,3\n")[0]
    assert cost_basis_values(row) == dict(cash_cost_usd=None, quota_opportunity_units=None)


def test_duplicate_session_identity_is_ambiguous_instead_of_last_writer_wins():
    result = correlate_usage([request("r", "shared")], attempts("shared", "shared"))
    assert result["summary"]["ambiguous"] == 1
    assert result["summary"]["attributed"] == 0


def test_partial_spend_cannot_be_reported_as_complete():
    result = correlate_usage([request("a", "a"), request("b", "b"), request("c", "")],
                             attempts("a", "b"))
    assert result["summary"]["ambiguous"] == 1
    for run in economics_runs(result):
        assert not run["cost_complete"]
        assert run["cash_cost_usd"] is None


def test_one_matched_row_does_not_prove_the_whole_attempt_was_observed():
    result = correlate_usage([request("a", "a")], attempts("a"))
    assert economics_runs(result)[0]["cash_cost_usd"] is None


def test_correlating_a_generator_has_the_same_evidence_as_a_list():
    rows = [request("a", "a")]
    assert correlate_usage(iter(rows), attempts("a")) == correlate_usage(rows, attempts("a"))


def test_old_cache_classification_is_not_treated_as_verified(tmp_path):
    path = tmp_path / "old-cache.jsonl"
    raw = json.dumps({**request("old", "old"), "billing_class": "subscription"})
    path.write_text(raw + "\n", encoding="utf-8")
    assert cost_basis_values(read_cache(path)[0])["cash_cost_usd"] is None
    assert path.read_text(encoding="utf-8") == raw + "\n"


def _native(response, *, session="desktop", rid="", output=1):
    return parse_usage_csv(
        "time,agent,source,session,served_model,output_tokens,cost_usd,request_id,response_id\n"
        f"2026-11-04T12:00:00Z,codex,log,{session},gpt-5,{output},0.1,{rid},{response}\n"
    )[0]


def test_same_second_codex_responses_survive_cache_reopen_and_overlap(tmp_path):
    rows = [_native("resp_desktop"), _native("resp_other", session="direct"), _native("resp_next")]
    path = tmp_path / "usage.jsonl"
    assert merge_into_cache(rows, path=path) == 3
    assert merge_into_cache(reversed(rows), path=path) == 0
    loaded = read_cache(path)
    assert all(row["request_id"] is None for row in loaded)
    assert {row["response_ref"] for row in loaded} == {
        hashlib.sha256(response.encode()).hexdigest()
        for response in ("resp_desktop", "resp_other", "resp_next")}
    assert "resp_desktop" not in path.read_text(encoding="utf-8")
    assert merge_into_cache([_native("resp_desktop", rid="same"), _native("resp_next", rid="same")],
                            path=tmp_path / "rid.jsonl") == 1


def test_matching_old_timestamp_key_upgrades_once_without_losing_a_peer(tmp_path):
    path = tmp_path / "usage.jsonl"
    current = _native("resp_current")
    old = dict(current, normalization_version=3, request_id="2026-11-04T12:00:00Z:gpt-5")
    old.pop("response_ref", None)
    path.write_text(json.dumps(old) + "\n", encoding="utf-8")
    assert merge_into_cache([_native("resp_peer", session="peer")], path=path) == 1
    assert old in read_cache(path)
    assert merge_into_cache([current], path=path) == 0
    loaded = read_cache(path)
    assert len(loaded) == 2 and current in loaded
    assert merge_into_cache([old, current], path=path) == 0
    assert read_cache(path) == loaded


def test_codex_response_is_never_a_vendor_request_or_sufficient_to_verify_a_charge(tmp_path):
    row = _native("resp_local")
    rid = _native("", rid=row["response_ref"])
    assert merge_into_cache([row, rid], path=tmp_path / "usage.jsonl") == 2
    assert _native("resp_invalid name")["response_ref"] is None
    assert _native("resp_" + "x" * 252)["response_ref"] is None
    other = parse_usage_csv("time,agent,source,cost_usd,response_id\n"
                            "2026-11-04T12:00:00Z,codex,gateway,1,resp_local\n")[0]
    assert other["response_ref"] == row["response_ref"] and other["request_id"] is None
    assert cost_facts([row, other])["totals"]["spend_total"] is None


def test_response_deduplication_also_applies_to_task_settlement():
    from reverse_agent.platform_v1.run_store import TaskStore

    store = TaskStore(":memory:")
    try:
        task = store.create_task(title="t", executor_kind="codex", binding_ref="b", repository="o/r")
        store._conn.execute(
            "INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
            "VALUES ('e', ?, 'EXECUTOR_COMPLETED', ?, '', '', '', ?)",
            (task.id, "2026-11-04T12:00:00Z", json.dumps({"agent_session_id": "desktop"})))
        store._conn.commit()
        a, b = _native("resp_first"), _native("resp_second")

        def settled(rows):
            return reconcile_task_settlements(store, rows)["tasks"][task.id]

        assert settled([a, b, a]) == settled([b, a])
        assert settled([a, b])["requests"] == 2
        assert settled([a])["inputs_digest"] != settled([b])["inputs_digest"]
        assert settled([a, b])["credit_debit"] is None
        assert not settled([a, b])["attribution_complete"]
    finally:
        store._conn.close()


def test_missing_credit_is_distinct_from_reported_zero_partial_and_small_debits():
    missing = dict(_native("resp_x", session="a"), provider="codex", account_id="acct_a")
    explicit = dict(missing, response_ref="other", reported_credits=0.0)
    small = dict(missing, response_ref="tiny", reported_credits=1e-9)
    assert cost_facts([])["totals"]["reported_credits_total"] is None
    for rows, total, subtotal, known in [
        ([missing], None, None, 0), ([explicit], 0, 0, 1),
        ([small], 1e-9, 1e-9, 1), ([small, missing], None, 1e-9, 1),
        ([small, explicit], 1e-9, 1e-9, 2),
    ]:
        facts = cost_facts(iter(rows))
        window = correlate_usage(rows, attempts("a"))["attempts"]["0"]
        for scope in (facts["totals"], facts["accounts"]["acct_a"], window):
            assert scope["reported_credits_total"] == total
            assert scope["reported_credits_subtotal"] == subtotal
            assert scope["credit_requests"] == known


def test_credits_from_different_accounts_and_providers_do_not_add_up():
    row = dict(_native("resp_x"), reported_credits=1.25, provider="codex", account_id="acct_x")
    facts = cost_facts([row, dict(row, response_ref="other", account_id="acct_y")])
    assert facts["totals"]["reported_credits_total"] is None
    assert facts["accounts"]["acct_x"]["reported_credits_total"] == 1.25
    assert facts["accounts"]["acct_y"]["reported_credits_total"] == 1.25
    other = dict(row, response_ref="other")
    assert cost_facts([row, dict(other, provider="other")])["totals"]["reported_credits_subtotal"] is None
    assert cost_facts([row, dict(other, reported_credits=float("nan"))])["totals"]["reported_credits_total"] is None


def _store_attempt(inputs, outputs):
    from reverse_agent.platform_v1.run_store import TaskStore

    store = TaskStore(":memory:")
    try:
        task = store.create_task(title="t", executor_kind="codex", binding_ref="b", repository="o/r")
        store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
        store._conn.execute(
            "INSERT INTO task_events (id, task_id, type, timestamp, title, description, raw_log, metadata) "
            "VALUES ('e', ?, 'EXECUTOR_COMPLETED', ?, '', '', '', ?)",
            (task.id, "2026-11-04T12:00:00Z", json.dumps({"agent_session_id": "desktop"})))
        store._conn.commit()
        store.append_usage_observation(
            task.id, observation_id="obs", execution_id=task.execution_id, role="executor",
            model_id="gpt-5", provider_id="codex", source_kind="native_summary", source_id="s",
            status="OBSERVED", input_units=inputs, output_units=outputs, reasoning_units=0,
            cache_read_units=0, cache_write_units=0, cost_micro_units=None)
        row = dict(_native("", rid="r", output=0), reported_credits=0, reported_cost_usd=0,
                   provider="codex", account_id="acct_x", billing_class="subscription")
        row["tokens"]["input"] = 0  # The positive control observes both counters.

        def settled(rows, coverage=(0, 2_000_000_000)):
            return reconcile_task_settlements(store, rows, coverage_window=coverage)["tasks"][task.id]

        yield row, settled
    finally:
        store._conn.close()


@pytest.fixture
def zero_attempt():
    yield from _store_attempt(0, 0)


@pytest.fixture
def pair_attempt():
    yield from _store_attempt(10, 2)


def test_zero_tokens_cannot_confirm_zero_spend_without_complete_evidence(zero_attempt):
    row, settled = zero_attempt
    assert settled([row])["confirmed_zero"]
    for unknown in (settled([]), settled([row], None), settled([dict(row, reported_credits=None)])):
        assert not unknown["confirmed_zero"]
        assert unknown["payg_cash_usd"] is None
        assert unknown["credit_debit"] is None
    contrary = settled([dict(row, tokens={**row["tokens"], "output": 40})])
    assert not contrary["confirmed_zero"] and not contrary["attribution_complete"]
    assert contrary["credit_debit"] is None and contrary["reported_credits_subtotal"] == 0


@pytest.mark.parametrize("value", [0, 2])
@pytest.mark.parametrize("provider", ["session-unknown", " SESSION-UNKNOWN "])
def test_session_provider_placeholder_is_never_a_billable_pool(tmp_path, zero_attempt, value, provider):
    row, settled = zero_attempt
    log = dict(row, provider=provider, reported_credits=value)
    path = tmp_path / "usage.jsonl"
    assert merge_into_cache([log], path=path) == 1
    assert merge_into_cache([log], path=path) == 0
    for rows in ([log], read_cache(path)):
        result = settled(rows)
        assert result["reported_credits_subtotal"] == value
        assert result["credit_debit"] is None and not result["confirmed_zero"]
        assert not result["attribution_complete"]
        assert result["payg_cash_usd"] is None
        facts = cost_facts(rows)
        for summary in (facts["totals"], facts["accounts"]["acct_x"]):
            assert summary["reported_credits_subtotal"] == value
            assert summary["reported_credits_total"] is None
    mixed = cost_facts([log, dict(log, request_id="other")])["totals"]
    assert mixed["credit_requests"] == 2
    assert mixed["reported_credits_total"] is mixed["reported_credits_subtotal"] is None
    real = settled([dict(row, reported_credits=value)])
    assert real["credit_debit"] == value and real["confirmed_zero"] is (value == 0)


@pytest.mark.parametrize("reverse", [False, True])
def test_first_legacy_refresh_retains_same_second_peer_without_a_response(tmp_path, reverse):
    desktop = _native("resp_desktop")
    peer = _native("", session="peer")
    old = dict(desktop, normalization_version=3, request_id="2026-11-04T12:00:00Z:gpt-5")
    old.pop("response_ref", None)
    path, clean = tmp_path / "old.jsonl", tmp_path / "clean.jsonl"
    path.write_text(json.dumps(old) + "\n", encoding="utf-8")
    rows = [peer, desktop] if reverse else [desktop, peer]
    assert merge_into_cache(rows, path=clean) == 2
    assert merge_into_cache(rows, path=path) == 1
    assert read_cache(path) == read_cache(clean)
    assert merge_into_cache(reversed(rows), path=path) == 0
    assert {row["session"] for row in read_cache(path)} == {"peer", "desktop"}


@pytest.mark.parametrize("credits", [0, 1])
def test_synthetic_timestamp_key_never_certifies_a_debit_or_free_work(zero_attempt, credits):
    _, settled = zero_attempt
    row, = parse_usage_csv(
        "time,agent,session,served_model,provider,session_account,cost_usd,credits,request_id\n"
        f"2026-11-04T12:00:00Z,codex,desktop, gpt-5,openai,acct,0,{credits},\n")
    for candidate in (row, dict(row, normalization_version=3, request_id=row["time"] + ": gpt-5")):
        result = settled([candidate])
        assert result["credit_debit"] is None
        assert not result["confirmed_zero"]
        assert result["reported_credits_subtotal"] == credits


def test_unversioned_timestamp_row_survives_refresh_but_does_not_certify_cost(tmp_path):
    path = tmp_path / "cache.jsonl"
    row = dict(_native(""), request_id="2026-11-04T12:00:00Z:gpt-5", billing_class="subscription")
    row.pop("normalization_version")
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    merge_into_cache([_native("resp_peer", session="peer")], path=path)
    old, = [r for r in read_cache(path) if r["session"] == "desktop"]
    assert old["billing_class"] == "unknown"
    assert cost_basis_values(old)["quota_opportunity_units"] is None


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("split", [False, True])
def test_modern_same_session_evidence_is_not_a_legacy_alias(tmp_path, zero_attempt, reverse, split):
    _, settled = zero_attempt
    rows = [dict(_native(response, output=0), provider="openai", account_id="acct_x",
                 billing_class="subscription", reported_cost_usd=value, reported_credits=value)
            for response, value in [("resp_A", 0), ("", 2)]]
    if reverse:
        rows.reverse()
    path = tmp_path / "usage.jsonl"
    if split:
        assert merge_into_cache(rows[:1], path=path) == 1
        assert merge_into_cache(rows[1:], path=path) == 1
    else:
        assert merge_into_cache(rows, path=path) == 2
    assert merge_into_cache(reversed(rows), path=path) == 0
    stored = read_cache(path)
    assert len(stored) == 2
    for data in (rows, stored):
        facts = cost_facts(data)["totals"]
        assert facts["requests"] == 2 and facts["unknown_cost"] == 1
        assert facts["reported_credits_total"] is None
        result = settled(data)
        assert not result["confirmed_zero"] and not result["attribution_complete"]
        assert result["credit_debit"] is None


def test_later_matching_response_resolves_an_uncertain_legacy_row(tmp_path):
    path = tmp_path / "usage.jsonl"
    a = dict(_native("resp_a"), provider="openai", account_id="acct_x",
             billing_class="subscription", reported_cost_usd=0, reported_credits=0)
    b = dict(_native("resp_b"), provider="openai", account_id="acct_x",
             billing_class="subscription", reported_cost_usd=2, reported_credits=2)
    old = dict(b, normalization_version=3, request_id=b["time"] + ":gpt-5", response_ref=None)
    assert merge_into_cache([old, a], path=path) == 2
    partial = cost_facts(read_cache(path))["totals"]
    assert partial["unknown_cost"] == 1 and partial["reported_credits_total"] is None
    assert merge_into_cache([b], path=path) == 0
    assert read_cache(path) == [a, b]
    assert cost_facts(read_cache(path)) == cost_facts([old, a, b])


@pytest.mark.parametrize("older,newer", [(None, None), ("desktop", None), (None, "desktop")])
@pytest.mark.parametrize("legacy", [True, False])
def test_missing_session_overlap_stays_unknown_across_refresh(tmp_path, older, newer, legacy):
    response = dict(_native("resp_latest"), session=newer, provider="openai", account_id="acct_x",
                    billing_class="subscription", reported_cost_usd=0.1)
    weak = dict(response, session=older, response_ref=None)
    if legacy:
        weak.update(normalization_version=3, request_id=weak["time"] + ":gpt-5")
    for index, rows in enumerate(([weak, response], [response, weak])):
        path = tmp_path / f"cache-{index}.jsonl"
        merge_into_cache(rows[:1], path=path)
        merge_into_cache(rows[1:], path=path)
        assert merge_into_cache(rows, path=path) == 0
        for data in (rows, read_cache(path)):
            totals = cost_facts(data)["totals"]
            assert totals["quota_value_usd"] == 0.1
            assert totals["unknown_cost"] == 1
            assert totals["requests"] == 2
            result = correlate_usage(data, attempts("desktop"), coverage_window=(0, 2_000_000_000))
            assert result["summary"]["attributed"] == 1
            assert result["unattributed"][0]["reason"] == "conflicting_usage"
            assert economics_runs(result)[0]["quota_opportunity_units"] is None


def test_previously_zero_filled_sparse_cache_cannot_double_cost(tmp_path):
    current = dict(_native("resp_s", session=""), billing_class="subscription", provider="openai")
    old = dict(current, tokens={key: value or 0 for key, value in current["tokens"].items()},
               normalization_version=3, request_id=current["time"] + ":gpt-5", response_ref=None)
    path = tmp_path / "usage.jsonl"
    merge_into_cache([old], path=path)
    merge_into_cache([current], path=path)
    summary = cost_facts(read_cache(path))["totals"]
    assert summary["quota_value_usd"] == 0.1
    assert summary["unknown_cost"] == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_credits_remain_unknown_in_both_orders(zero_attempt, tmp_path, reverse):
    row, settled = zero_attempt
    reports = [row, dict(row, reported_credits=2)]
    if reverse:
        reports.reverse()
    path = tmp_path / "usage.jsonl"
    assert merge_into_cache(reports[:1], path=path) == 1
    assert merge_into_cache(reports[1:], path=path) == 0
    assert merge_into_cache(reports, path=path) == 0
    for source in (reports, read_cache(path)):
        result = settled(source)
        assert not result["confirmed_zero"]
        assert result["credit_debit"] is None
        assert not result["attribution_complete"]
        assert cost_facts(source)["totals"]["reported_credits_total"] is None


@pytest.mark.parametrize("billing", ["payg", "subscription"])
def test_tiny_positive_cost_does_not_round_into_a_free_call(zero_attempt, billing):
    row, settled = zero_attempt
    tiny = dict(row, reported_cost_usd=1e-7, billing_class=billing)
    result = settled([tiny])
    assert not result["confirmed_zero"]
    name = "payg_cash_usd" if billing == "payg" else "subscription_quota_usd"
    assert result[name] == 1e-7
    key = "cash_usd" if billing == "payg" else "quota_value_usd"
    assert cost_facts([tiny])["totals"][key] == 1e-7


def test_console_cannot_present_unknown_cost_subtotals_as_free(monkeypatch, capsys):
    from reverse_agent.platform_v1 import magpie_usage_ingest as usage

    row = _native("resp_x")
    result = {"available": True, "reason": None, "rows": 1, "added": 1, "facts": cost_facts([row])}
    monkeypatch.setattr(usage, "ingest", lambda **kwargs: result)
    assert usage.main([]) == 0
    missing = capsys.readouterr().out
    assert "cash=UNKNOWN" in missing and "quota_value=UNKNOWN" in missing
    assert "reported_credits=UNKNOWN" in missing
    result["facts"] = cost_facts([dict(row, billing_class="subscription", reported_credits=0,
                                      provider="openai", account_id="acct_x")])
    assert usage.main([]) == 0
    present = capsys.readouterr().out
    assert "quota_value=$0.1" in present and "reported_credits=0.0" in present


@pytest.mark.parametrize("first,second", [(2, 0), (0, 2)])
def test_ingest_reports_current_identities_after_cache_reconciliation(tmp_path, monkeypatch, capsys, first, second):
    from reverse_agent.platform_v1 import cost_report, magpie_usage_ingest as usage

    monkeypatch.setenv("REVERSE_AGENT_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("REVERSE_AGENT_TASK_DB_PATH", str(tmp_path / "tasks.sqlite3"))
    monkeypatch.setattr(usage, "magpie_executable", lambda *_: tmp_path / "unused")
    rows = []
    monkeypatch.setattr(usage, "read_usage", lambda *args, **kwargs: list(rows))

    def charge(rid, amount):
        return dict(_native("", rid=rid, output=0), provider="openai", account_id="acct_x",
                    billing_class="subscription", reported_cost_usd=amount, reported_credits=amount)

    rows[:] = [charge("old", 9), charge("r", first)]
    assert usage.ingest()["facts"]["totals"]["spend_total"] == 9 + first
    rows[:] = [charge("r", second)]
    for _ in range(2):
        assert usage.main(["--json"]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["added"] == 0 and result["cache_rows"] == 2
        totals = result["facts"]["totals"]
        assert totals["requests"] == totals["unknown_cost"] == 1
        assert totals["reported_credits_total"] is None
        assert totals["spend_total"] is None
        assert usage.main([]) == 0
        output = capsys.readouterr().out
        assert "quota_value=UNKNOWN" in output and "reported_credits=UNKNOWN" in output
    assert cost_report.run_report()["window"]["requests"] == 1
    assert cost_report.run_report(from_cache=True)["window"]["requests"] == 2
    rows.append(charge("new", 3))
    current = usage.ingest()["facts"]["totals"]
    assert (current["requests"], current["spend_total"], current["unknown_cost"]) == (2, 3, 1)
    assert current["reported_credits_subtotal"] == 3 and current["reported_credits_total"] is None
    all_rows = cost_facts(read_cache())["totals"]
    assert (all_rows["requests"], all_rows["spend_total"], all_rows["unknown_cost"]) == (3, 12, 1)
    rows.clear()
    assert cost_report.run_report()["window"]["requests"] == 0


def test_window_conflict_is_checked_before_cache_eviction_and_doctor_never_writes(tmp_path, monkeypatch):
    from reverse_agent.platform_v1 import magpie_usage_ingest as usage

    path = tmp_path / "usage.jsonl"
    original = dict(_native("", rid="r"), reported_credits=2)
    older = dict(original, reported_credits=0, reported_cost_usd=0)
    newer = dict(original, request_id="other", time="2026-11-04T14:00:00Z")
    merge_into_cache([original, newer], path=path)
    before = path.read_bytes()
    snapshot = usage.read_usage_window(iter([older]), cache_path=path)
    assert len(snapshot) == 1 and snapshot[0]["usage_conflict"]
    assert before == path.read_bytes()
    monkeypatch.setattr(usage, "CACHE_LIMIT", 1)
    monkeypatch.setattr(usage, "magpie_executable", lambda *_: tmp_path / "unused")
    monkeypatch.setattr(usage, "read_usage", lambda *args, **kwargs: [older])
    report, observed = usage.ingest_window(cache_path=path)
    assert observed == snapshot
    assert report["facts"]["totals"]["unknown_cost"] == 1
    assert read_cache(path) == [newer]


@pytest.mark.parametrize("rid", ["", "request-1"])
@pytest.mark.parametrize("split", [False, True])
def test_inconsistent_tokens_are_not_first_writer_wins(tmp_path, zero_attempt, rid, split):
    _, settle = zero_attempt
    rows = [dict(_native("resp_token", rid=rid, output=n), provider="openai", account_id="acct_x",
                 billing_class="subscription", reported_credits=2) for n in (2, 800)]
    expected = None
    for i, order in enumerate((rows, rows[::-1])):
        path = tmp_path / f"{i}.jsonl"
        if split:
            assert merge_into_cache(order[:1], path=path) == 1
            assert merge_into_cache(order[1:], path=path) == 0
        else:
            assert merge_into_cache(order, path=path) == 1
        before = path.read_bytes()
        assert merge_into_cache(reversed(order), path=path) == 0
        assert path.read_bytes() == before
        stored, = read_cache(path)
        assert stored["tokens"]["output"] is None
        assert stored["usage_conflict"] and stored["token_conflict"]
        assert stored["rate_pressure_tokens"] == 800
        if expected is not None:
            assert stored == expected
        expected = stored
        for data in (order, read_cache(path)):
            summary = cost_facts(data)["totals"]
            assert summary["requests"] == summary["unknown_cost"] == 1
            assert summary["reported_credits_total"] is None
            result = settle(data)
            assert not result["attribution_complete"] and not result["confirmed_zero"]
            assert result["credit_debit"] is None


def test_token_splits_do_not_manufacture_a_total_or_reduce_rate_pressure(tmp_path):
    row = _native("resp_pressure")
    path = tmp_path / "rates.jsonl"
    rows = [dict(row, tokens=dict(row["tokens"], input=x, output=y))
            for x, y in [(100, 2), (1, 90), (10, 110)]]
    for r in rows:
        merge_into_cache([r], path=path)
    conflict, = read_cache(path)
    assert conflict["tokens"]["input"] is conflict["tokens"]["output"] is None
    assert conflict["rate_pressure_tokens"] == 120


def _codex_pair(source="gateway"):
    return parse_usage_csv(
        "time,agent,source,session,provider,session_account,provider_account,served_model,input_tokens,output_tokens,"
        "cost_usd,credits,request_id,response_id,status,rejected,handed_on\n"
        "2026-11-04T12:00:00Z,codex,log,desktop,session-unknown,acct,acct,gpt-5,10,2,0.1,,,resp_link,0,false,false\n"
        f"2026-11-04T12:00:00Z,codex,{source},desktop,openai,acct,acct,gpt-5,10,2,0.1,3,r1,resp_link,200,false,false\n")


def _export(*, rid="r1", source="gateway", response="resp_link", creator="creator",
            answered="answerer", key="", counts="10,2", amount="0.1,3", provider="openai"):
    return parse_usage_csv(
        "time,agent,source,session,provider,session_account,provider_account,provider_key_id,served_model,"
        "input_tokens,output_tokens,cost_usd,credits,request_id,response_id,status\n"
        f"2026-11-04T12:00:00Z,codex,{source},desktop,{provider},{creator},{answered},{key},"
        f"gpt-5,{counts},{amount},{rid},{response},200\n")[0]


@pytest.mark.parametrize("counts", ["0,", ",0", "0,0"])
def test_only_two_explicit_core_counters_can_prove_zero(tmp_path, zero_attempt, counts):
    _, settle = zero_attempt
    gateway = _export(counts=counts, amount="0,0")
    log = _export(counts=counts, amount="0,0", source="log", rid="")
    for i, rows in enumerate(([gateway], [log, gateway], [gateway, log])):
        path = tmp_path / f"cache-{i}.jsonl"
        for row in rows:
            merge_into_cache([row], path=path)
        for items in (rows, read_cache(path)):
            result = settle(items)
            assert result["confirmed_zero"] is (counts == "0,0")
            assert result["credit_debit"] == (0 if counts == "0,0" else None)


@pytest.mark.parametrize("key", ["", "paid-key"])
def test_creator_only_never_proves_the_billed_account(tmp_path, zero_attempt, key):
    _, settle = zero_attempt
    row = _export(answered="", key=key, counts="0,0", amount="0,0")
    assert row["billing_class"] == ("payg" if key else "unknown")
    path = tmp_path / "cache.jsonl"
    merge_into_cache([row], path=path)
    for copy in (row, *read_cache(path)):
        assert copy["account_id"] is None
        data = settle([copy])
        assert data["credit_debit"] is None and not data["confirmed_zero"]
        assert data["reported_credits_subtotal"] == 0
    assert "paid-key" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("version", [2, 3, 4, 5])
@pytest.mark.parametrize("answered", ["", "answerer"])
def test_old_creator_never_grants_payer_identity_without_a_fresh_answer(tmp_path, pair_attempt, version, answered):
    _, settle = pair_attempt
    current = _export(answered=answered)
    old = dict(current, normalization_version=version, account_id=current["creator_id"], billing_class="subscription")
    old.pop("creator_id")
    if version < 5:
        old.update(response_ref=None, tokens={k: n or 0 for k, n in current["tokens"].items()})
        old.pop("source")
        old.pop("handed_on")
    path = tmp_path / "old.jsonl"
    path.write_text(json.dumps(old) + "\n", encoding="utf-8")
    assert cost_basis_values(old)["quota_opportunity_units"] is None
    for source in ([old], read_cache(path)):
        assert settle(source)["credit_debit"] is None
        assert cost_facts(source)["totals"]["reported_credits_subtotal"] == 3
    assert merge_into_cache([current], path=path) == 0
    assert merge_into_cache([old], path=path) == 0
    assert read_cache(path) == [current]
    for source in ([old, current], [current, old], read_cache(path)):
        assert settle(source)["credit_debit"] == (3 if answered else None)


def test_failover_account_is_distinct_from_the_session_creator(tmp_path, pair_attempt):
    from reverse_agent.platform_v1.magpie_usage_ingest import _account_id
    _, settle = pair_attempt
    log = _export(rid="", source="log", answered="", provider="session-unknown")
    gateway = _export()
    for i, pair in enumerate(([log, gateway], [gateway, log])):
        path = tmp_path / f"cache-{i}.jsonl"
        for row in pair:
            merge_into_cache([row], path=path)
        actual, = read_cache(path)
        assert actual["account_id"] == _account_id("answerer")
        assert actual["billing_class"] == "subscription"
        assert settle(pair)["credit_debit"] == 3
        assert _account_id("creator") not in cost_facts(pair)["accounts"]
        assert all(x not in path.read_text(encoding="utf8") for x in ('"creator"', '"answerer"'))
    assert cost_facts([gateway, _export(rid="r2", response="resp_B", answered="elsewhere")])[
        "totals"]["reported_credits_total"] is None


@pytest.mark.parametrize("reverse", [False, True])
def test_without_request_id_a_gateway_response_still_has_its_own_identity(tmp_path, pair_attempt, reverse):
    _, settle = pair_attempt
    one, two = _export(rid=""), _export(rid="", response="resp_other")
    gateway = _export()
    assert one.get("response_ref") and one["response_ref"] != two["response_ref"]
    assert settle([one, two])["requests"] == 2 and settle([one, two])["credit_debit"] is None
    rows = [one, gateway] if not reverse else [gateway, one]
    for limit in (1, 5):
        path = tmp_path / f"cache-{limit}.jsonl"
        for row in rows:
            merge_into_cache([row], path=path, limit=limit)
        for items in (rows, read_cache(path)):
            total = cost_facts(items)["totals"]
            assert total["reported_credits_total"] in (None, 3)
            assert total["spend_total"] in (None, 0.1)
            assert settle(items)["credit_debit"] in (None, 3)
        assert "resp_link" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("version", [2, 3])
def test_legacy_timestamp_suppressed_for_same_zero_filled_sparse_export(tmp_path, version):
    row = _export(rid="", source="log", creator="answerer")
    old = dict(_v4_row(row), normalization_version=version, request_id=row["time"] + ":gpt-5", response_ref=None)
    path = tmp_path / "cache.jsonl"
    path.write_text(json.dumps(old) + "\n", encoding="utf8")
    assert merge_into_cache([row], path=path) == 0
    assert read_cache(path) == [row]
    assert cost_facts([old, row])["totals"]["reported_credits_total"] == 3


@pytest.mark.parametrize("source", ["", "gateway"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("split", [False, True])
def test_unique_log_gateway_pair_is_one_call_across_refresh_and_restart(
        tmp_path, monkeypatch, pair_attempt, source, reverse, split):
    from reverse_agent.platform_v1 import magpie_usage_ingest as usage

    log, gateway = _codex_pair(source)
    rows = [gateway, log] if reverse else [log, gateway]
    _, settle = pair_attempt
    path = tmp_path / "cache.jsonl"
    monkeypatch.setattr(usage, "magpie_executable", lambda *_: tmp_path / "unused")
    batches = iter(([rows[0]], [rows[1]], rows[::-1]) if split else (rows, rows[::-1]))
    monkeypatch.setattr(usage, "read_usage", lambda *args, **kwargs: next(batches))
    if split:
        assert usage.ingest(cache_path=path)["added"] == 1
    current, projected = usage.ingest_window(cache_path=path)
    assert current["added"] == (0 if split else 1)
    assert current["cache_rows"] == current["facts"]["totals"]["requests"] == 1
    assert projected == [gateway]
    assert usage.ingest(cache_path=path)["added"] == 0
    assert read_cache(path) == [gateway]
    assert "resp_link" not in path.read_text(encoding="utf-8")
    assert gateway["response_ref"] == log["response_ref"] and not log["request_id"]
    for data in (rows, rows + rows[::-1], read_cache(path)):
        totals = cost_facts(data)["totals"]
        assert totals["requests"] == 1 and totals["quota_value_usd"] == 0.1
        assert totals["reported_credits_total"] == 3
        result = settle(data)
        assert result["requests"] == 1 and result["credit_debit"] == 3
        assert not result["confirmed_zero"]


@pytest.mark.parametrize("change", [
    {"account_id": "other"}, {"session": "other"}, {"session": None}, {"served_model": "other"},
    {"rejected": True}, {"handed_on": True}, {"reported_cost_usd": 5}, {"source": "reported"},
    {"tokens": {"input": 10, "output": 999}},
    {"billing_class": "payg"},
])
def test_unconfirmed_response_alias_never_certifies_a_second_charge(tmp_path, zero_attempt, change):
    log, gateway = _codex_pair()
    _, settle = zero_attempt
    for index, rows in enumerate(([log, dict(gateway, **change)], [dict(gateway, **change), log])):
        path = tmp_path / f"uncertain-{index}.jsonl"
        for r in rows:
            merge_into_cache([r], path=path)
        assert merge_into_cache(reversed(rows), path=path) == 0
        for data in (rows, read_cache(path)):
            totals = cost_facts(data)["totals"]
            assert totals["requests"] == totals["unknown_cost"] == 2
            assert totals["reported_credits_total"] is totals["spend_total"] is None
            result = settle(data)
            assert result["credit_debit"] is None and not result["attribution_complete"]


def test_late_second_gateway_invalidates_a_previously_unique_pair(tmp_path):
    log, gateway = _codex_pair()
    other = dict(gateway, request_id="r2")
    path = tmp_path / "usage.jsonl"
    merge_into_cache([gateway, log], path=path)
    assert read_cache(path) == [gateway]
    merge_into_cache([other], path=path)
    assert merge_into_cache([log, other, gateway], path=path) == 0
    for rows in (read_cache(path), [other, log, gateway]):
        totals = cost_facts(rows)["totals"]
        assert totals["requests"] == totals["unknown_cost"] == 3
        assert totals["reported_credits_total"] is None
    unrelated = dict(gateway, response_ref="b" * 64)
    assert cost_facts([log, unrelated])["totals"]["requests"] == 2


@pytest.mark.parametrize("reverse", [False, True])
def test_alias_eviction_keeps_the_request_and_does_not_clear_conflict(tmp_path, reverse):
    log, gateway = _codex_pair()
    for i, copies in enumerate(([gateway, log], [gateway, log, dict(gateway, request_id="r2")])):
        path = tmp_path / f"bounded-{i}.jsonl"
        rows = copies[::-1] if reverse else copies
        merge_into_cache(rows, path=path, limit=1)
        row, = read_cache(path)
        if i == 0:
            assert row == gateway
            assert merge_into_cache([log], path=path, limit=1) == 0
            assert read_cache(path) == [gateway]
        else:
            assert row["usage_conflict"]
            assert cost_facts([row])["totals"]["reported_credits_total"] is None


def test_request_enrichment_upgrades_only_an_unambiguous_gateway(tmp_path):
    log, gateway = _codex_pair()
    old = {**gateway, "normalization_version": 4, "response_ref": None}
    old.pop("source")
    path = tmp_path / "old.jsonl"
    merge_into_cache([old, log], path=path)
    merge_into_cache([gateway], path=path)
    assert read_cache(path) == [gateway]
    for changed in ({"source": "reported"}, {"handed_on": True}, {"rejected": True}):
        for rows in ([log, gateway, dict(gateway, **changed)], [dict(gateway, **changed), gateway, log]):
            totals = cost_facts(rows)["totals"]
            assert totals["requests"] == totals["unknown_cost"] == 2


def _v4_row(row):
    # v4 kept a digest only for log records, filled blank counters with zero
    # and did not record source or hand-off state.
    old = dict(row, normalization_version=4, tokens={k: n or 0 for k, n in row["tokens"].items()})
    old.pop("source")
    old.pop("handed_on")
    creator = old.pop("creator_id", None)
    if creator:
        old.update(account_id=creator, billing_class="subscription")
    elif old.get("billing_class") == "subscription":
        old["billing_class"] = "unknown"
    if old.get("request_id"):
        old["response_ref"] = None
    return old


def test_v4_zero_filled_counts_cannot_prove_free_work_on_reopen(tmp_path, zero_attempt):
    current, settle = zero_attempt
    old = _v4_row(current)
    path = tmp_path / "cache.jsonl"
    merge_into_cache([old], path=path)
    uncertain = settle(read_cache(path))
    assert not uncertain["confirmed_zero"] and uncertain["credit_debit"] is None
    assert uncertain["reported_credits_subtotal"] == 0
    merge_into_cache([current], path=path)
    assert settle(read_cache(path))["confirmed_zero"]


@pytest.mark.parametrize("kind,change", [
    ("gateway", {"handed_on": True}), ("gateway", {"source": "reported"}), ("log", {"handed_on": True}),
])
def test_v4_refresh_preserves_disqualifying_evidence(tmp_path, pair_attempt, kind, change):
    from reverse_agent.platform_v1.magpie_usage_ingest import read_usage_window
    log, gateway = (dict(r, provider="openai", reported_credits=3,
                         tokens={k: n or 0 for k, n in r["tokens"].items()}) for r in _codex_pair())
    candidate = log if kind == "log" else gateway
    contrary = dict(candidate, response_ref=None if kind == "gateway" else log["response_ref"], **change)
    _, settle = pair_attempt
    for i, rows in enumerate(permutations([_v4_row(candidate), contrary, gateway, log])):
        path = tmp_path / f"cache-{i}.jsonl"
        for row in rows:
            merge_into_cache([row], path=path)
        for data in (rows, read_cache(path), read_usage_window([gateway], cache_path=path)):
            totals = cost_facts(data)["totals"]
            assert totals["unknown_cost"] == totals["requests"]
            assert totals["reported_credits_total"] is None and settle(data)["credit_debit"] is None
        assert merge_into_cache(reversed(rows), path=path) == 0
        assert cost_facts(read_cache(path))["totals"]["reported_credits_total"] is None


@pytest.mark.parametrize("session", ["desktop", None])
@pytest.mark.parametrize("identity", ["local", "log", "request"])
def test_v4_sparse_export_refreshes_once_without_inventing_counter_evidence(tmp_path, session, identity):
    from reverse_agent.platform_v1.magpie_usage_ingest import read_usage_window
    _, gateway = _codex_pair()
    row = dict(gateway, session=session)
    if identity != "request":
        row.update(request_id=None, source="log")
    if identity == "local":
        row.update(response_ref=None)
    old = _v4_row(row)
    for i, rows in enumerate(([old, row], [row, old])):
        path = tmp_path / f"cache-{i}.jsonl"
        assert merge_into_cache(rows[:1], path=path) == 1
        assert merge_into_cache(rows[1:], path=path) == 0
        assert merge_into_cache(rows, path=path) == 0
        assert read_cache(path) == [row]
        for data in (rows, read_cache(path), read_usage_window([old], cache_path=path)):
            totals = cost_facts(data)["totals"]
            assert totals["requests"] == 1 and totals["quota_value_usd"] == 0.1
            assert totals["reported_credits_total"] == 3
    if identity == "local":
        peer = dict(row, session="peer")
        assert cost_facts([old, row, peer])["totals"]["requests"] == 2
    # A real disagreement between current observations cannot be explained
    # away by subsequently encountering a zero-filled v4 cache entry.
    explicit = dict(row, tokens=dict(row["tokens"], cache_read=0))
    for copies in permutations([old, row, explicit]):
        assert cost_facts(copies)["totals"]["reported_credits_total"] is None


def test_collapsing_a_gateway_pair_does_not_unmask_a_third_local_row(tmp_path):
    log, gateway = _codex_pair()
    weak = dict(log, response_ref=None, provider="openai", reported_credits=3)
    log = dict(log, provider="openai", reported_credits=3)
    path = tmp_path / "mixed.jsonl"
    merge_into_cache([log, weak, gateway], path=path)
    for rows in ([log, weak, gateway], read_cache(path)):
        totals = cost_facts(rows)["totals"]
        assert totals["requests"] == 2 and totals["unknown_cost"] == 1
        assert totals["quota_value_usd"] == 0.1 and totals["reported_credits_total"] is None


@pytest.mark.parametrize("reverse", [False, True])
def test_disputed_rid_preserves_all_response_claims_in_later_windows(tmp_path, pair_attempt, reverse):
    from reverse_agent.platform_v1.magpie_usage_ingest import read_usage_window
    log, first = _codex_pair()
    second = dict(first, request_id="r2")
    prior = dict(first, response_ref=hashlib.sha256(b"resp_other").hexdigest())
    rows = ([first, prior] if reverse else [prior, first]) + [log, second]
    _, settle = pair_attempt
    for split in range(len(rows) + 1):
        path = tmp_path / f"cache-{split}.jsonl"
        merge_into_cache(rows[:split], path=path)
        merge_into_cache(rows[split:], path=path)
        assert merge_into_cache(reversed(rows), path=path) == 0
        for data in (rows, read_cache(path), read_usage_window([second], cache_path=path)):
            assert cost_facts(data)["totals"]["reported_credits_total"] is None
            result = settle(data)
            assert result["credit_debit"] is None and not result["attribution_complete"]
        assert "resp_other" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("change", [
    {"status": 400}, {"rejected": True}, {"handed_on": True}, {"source": "reported"},
])
def test_absent_response_digest_does_not_erase_rejection_or_source_disagreement(tmp_path, change):
    log, gateway = _codex_pair()
    contrary = dict(gateway, response_ref=None, **change)
    for i, rows in enumerate(([log, gateway, contrary], [log, contrary, gateway])):
        path = tmp_path / f"cache-{i}.jsonl"
        for row in rows:
            merge_into_cache([row], path=path)
        for data in (rows, read_cache(path)):
            totals = cost_facts(data)["totals"]
            assert totals["requests"] == totals["unknown_cost"] == 2
            assert totals["reported_credits_total"] is None


@pytest.mark.parametrize("billing_mismatch", [False, True])
def test_same_response_does_not_prove_missing_counters_or_a_different_billing_class(
        tmp_path, zero_attempt, billing_mismatch):
    counts, price, credits = ("10,2", "0.1", "3") if billing_mismatch else (",", "0", "0")
    account = ",acct,key" if billing_mismatch else "acct,,"
    data = parse_usage_csv(
        "time,agent,source,session,provider,session_account,provider_account,provider_key_id,served_model,"
        "input_tokens,output_tokens,cost_usd,credits,request_id,response_id\n"
        f"2026-11-04T12:00:00Z,codex,log,desktop,openai,acct,acct,,gpt-5,{counts},{price},{credits},,resp_B\n"
        f"2026-11-04T12:00:00Z,codex,gateway,desktop,openai,{account},gpt-5,{counts},{price},{credits},r1,resp_B\n")
    _, settle = zero_attempt
    for i, rows in enumerate((data, data[::-1])):
        path = tmp_path / f"cache-{i}.jsonl"
        for row in rows:
            merge_into_cache([row], path=path)
        for items in (rows, read_cache(path)):
            assert cost_facts(items)["totals"]["unknown_cost"] == 2
            result = settle(items)
            assert not result["confirmed_zero"] and result["credit_debit"] is None
            assert not result["attribution_complete"]
