"""Synthetic wire-shape checks for retained Magpie credits; no gateway is contacted."""
from __future__ import annotations

import hashlib
import json
from io import BytesIO
from urllib.response import addinfourl

import pytest

from reverse_agent.model_access.magpie_usage import parse_usage_request
from reverse_agent.platform_v1.real_settlement import reconcile_task_usage_from_magpie
from reverse_agent.platform_v1.run_store import TaskStore


_MISSING = object()
_TIME = "2026-11-26T10:01:00Z"


def _wire(rid="r1", credits=_MISSING, **fields):
    # Magpie 0.1.7612 (3ec4f80a), usage.Record / usage.Row:
    # credits is a *float64, omitted when the vendor did not report a value.
    row = {
        "rid": rid, "session": "sess-1", "t": _TIME, "provider": "workbuddy",
        "providerAccount": "fixture-account@example.test", "model": "fixture/model",
        "in": 11, "out": 3, "cache_read": 0, "cache_write": 0,
        "reasoning": 0, "cost": 0.01, "priced": True,
    }
    if credits is not _MISSING:
        row["credits"] = credits
    return {**row, **fields}


@pytest.mark.parametrize(("credits", "expected"), [
    (_MISSING, None), (None, None), (0, 0.0), (1.25, 1.25),
    (0.0000004, 0.0000004), (True, None), (-1, None), ("2", None),
    (float("nan"), None), (float("inf"), None), (10**400, None),
])
def test_reported_credit_wire_preserves_explicit_values_only(credits, expected):
    assert parse_usage_request(_wire(credits=credits))["reported_credits"] == expected


def _opener(monkeypatch, pages):
    def open_request(request, timeout):
        if request.selector == "/api/hello":
            payload = {"name": "magpie", "version": "0.1.7612"}
        else:
            query = request.selector.rsplit("&q=", 1)[1]
            rows = pages[query]
            payload = {"offset": 0, "total": len(rows), "rows": rows}
        return addinfourl(BytesIO(json.dumps(payload).encode()), {}, request.full_url, 200)
    monkeypatch.setattr("reverse_agent.model_access.http_safe.urlopen", open_request)


def _account_ref(provider, account):
    return hashlib.sha256(json.dumps([provider, account], ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def _evidence(store, task):
    rows = [r for r in store.get_task(task.id).evidence_refs if r["category"] == "MagpieReportedCredits"]
    assert len(rows) == 1
    assert rows[0]["label"] == task.execution_id
    assert hashlib.sha256(rows[0]["detail"].encode()).hexdigest() == rows[0]["raw_json_digest"]
    return json.loads(rows[0]["detail"])


def test_host_preserves_reported_plan_units_with_request_and_account_across_reopen(tmp_path, monkeypatch):
    db = tmp_path / "receipts.sqlite"
    store = TaskStore(db)
    task = store.create_task(title="reported-credit fixture", executor_kind="opencode")
    store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="fixture",
                    metadata={"agent_session_id": "sess-1", "request_ids": ["r1", "r2", "r3"]})
    rows = [_wire("r1", 0), _wire("r2", 2.125, session_account="different-creator@example.test"), _wire("r3")]
    _opener(monkeypatch, {"sess-1": rows, **{r["rid"]: [r] for r in rows}})
    result = reconcile_task_usage_from_magpie(store, task, env={"REVERSE_AGENT_MAGPIE": "1"})
    assert result["status"] == "reconciled" and result["cost_micro_units"] == 30_000
    assert result["reported_credit_receipt_status"] == "retained"
    doc = _evidence(store, task)
    assert doc["execution_id"] == task.execution_id
    assert doc["source"] == "magpie_gateway"
    assert doc["unit"] == "provider_plan_credits"
    assert doc["official_debit"] is None and not doc["requests_truncated"]
    by_request = {r["request_ref"]: r for r in doc["receipts"]}
    expected_refs = [
        hashlib.sha256(json.dumps([rid], separators=(",", ":")).encode()).hexdigest()
        for rid in ("r1", "r2", "r3")
    ]
    assert set(by_request) == set(expected_refs)
    ordered = [by_request[ref] for ref in expected_refs]
    assert [r["reported_credits"] for r in ordered] == [0.0, 2.125, None]
    assert all(r["account_ref"] == _account_ref("workbuddy", "fixture-account@example.test") for r in ordered)
    assert [r["credit_status"] for r in ordered] == ["REPORTED", "REPORTED", "UNKNOWN"]
    assert all(r["match"] == "request_id" and r["observed_at_epoch"] is not None for r in ordered)
    assert doc["usage_observation_id"] == store.list_usage_observations(task.id)[0].id
    assert doc["retained_receipts_directly_matched"] is True and doc["task_call_coverage"] == "UNKNOWN"
    assert "fixture-account@example.test" not in json.dumps(doc)
    store._conn.close()
    reopened = TaskStore(db)
    try:
        assert _evidence(reopened, task) == doc
        assert reconcile_task_usage_from_magpie(reopened, reopened.get_task(task.id),
            env={"REVERSE_AGENT_MAGPIE": "1"}) == {"status": "skipped", "reason": "already_reconciled"}
        assert _evidence(reopened, task) == doc
        assert len(reopened.list_usage_observations(task.id)) == 1
    finally:
        reopened._conn.close()


@pytest.mark.parametrize("order", [False, True])
def test_disagreeing_scoped_copies_are_unknown_without_changing_legacy_token_or_usd_settlement(tmp_path, monkeypatch, order):
    store = TaskStore(tmp_path / "conflict.sqlite")
    task = store.create_task(title="credit conflict", executor_kind="opencode")
    store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="fixture",
                    metadata={"agent_session_id": "sess-1", "request_ids": ["r1"]})
    copies = [_wire("r1", 0), _wire("r1", 5)]
    if order:
        copies.reverse()
    _opener(monkeypatch, {"sess-1": [copies[0]], "r1": [copies[1]]})
    res = reconcile_task_usage_from_magpie(store, task, env={"REVERSE_AGENT_MAGPIE": "1"})
    assert res["status"] == "reconciled" and res["cost_micro_units"] == 10_000
    receipt, = _evidence(store, task)["receipts"]
    assert receipt["reported_credits"] is None
    assert receipt["credit_status"] == "UNKNOWN" and receipt["reason"] == "conflicting_request_evidence"
    assert len(store.list_usage_observations(task.id)) == 1
    store._conn.close()


def test_session_only_evidence_is_labelled_not_exact_attempt_and_handed_on_never_certifies_coverage(tmp_path, monkeypatch):
    store = TaskStore(tmp_path / "session.sqlite")
    task = store.create_task(title="session-only", executor_kind="opencode")
    store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="fixture",
                    metadata={"agent_session_id": "sess-1"})
    _opener(monkeypatch, {"sess-1": [
        _wire("seen", 4, providerAccount="fixture-account@example.test"),
        _wire("attempt", 0.5, handed_on=True)]})
    res = reconcile_task_usage_from_magpie(store, task, env={"REVERSE_AGENT_MAGPIE": "1"})
    assert res["status"] == "reconciled"
    doc = _evidence(store, task)
    receipt, = doc["receipts"]
    assert receipt["reported_credits"] == 4
    assert receipt["match"] == "session_only"
    assert doc["excluded_handed_on"] == 1
    assert doc["retained_receipts_directly_matched"] is False
    assert doc["official_debit"] is None
    store._conn.close()


@pytest.mark.parametrize("account", [None, "x" * 257])
def test_explicit_zero_without_exact_account_is_a_source_value_not_attributed_credit(tmp_path, monkeypatch, account):
    store = TaskStore(tmp_path / "missing-account.sqlite")
    task = store.create_task(title="account absent", executor_kind="opencode")
    store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="fixture",
                    metadata={"request_ids": ["r1"]})
    _opener(monkeypatch, {"r1": [_wire("r1", 0, providerAccount=account)]})
    assert reconcile_task_usage_from_magpie(store, task, env={"REVERSE_AGENT_MAGPIE": "1"})["status"] == "reconciled"
    doc = _evidence(store, task)
    receipt, = doc["receipts"]
    assert receipt["reported_credits"] == 0.0 and receipt["credit_status"] == "REPORTED"
    assert receipt["account_ref"] is None and receipt["identity_status"] == "UNKNOWN"
    assert receipt["reason"] == "missing_account_identity"
    assert doc["retained_receipts_directly_matched"] is False and doc["official_debit"] is None
    store._conn.close()


@pytest.mark.parametrize("cost,calls,micro", [
    (0.0, 1, 0), (0.045, 1, 45_000), (4e-7, 1, None), (4e-7, 3, 1), (1e-7, 10, 1),
    (6e-7, 10, 6), (1.5e-6, 2, 3), (1e-6, 1, 1), (5e-7, 1, None), (1e20, 1, None),
])
def test_gateway_rounds_only_the_execution_total_to_stored_micro_units(tmp_path, monkeypatch, cost, calls, micro):
    database = tmp_path / "precision.sqlite"
    store = TaskStore(database)
    try:
        task = store.create_task(title="small effective price", executor_kind="opencode")
        rows = [_wire(f"r{i}", 0.125, cost=cost) for i in range(calls)]
        store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="recorded",
                        metadata={"agent_session_id": "sess-1", "request_ids": [r["rid"] for r in rows]})
        _opener(monkeypatch, {"sess-1": rows[::-1], **{r["rid"]: [r] for r in rows}})
        result = reconcile_task_usage_from_magpie(store, task, env={"REVERSE_AGENT_MAGPIE": "1"})
        assert result["status"] == "reconciled" and result["requests"] == calls
        assert result["cost_micro_units"] == micro
    finally:
        store._conn.close()
    store = TaskStore(database)
    try:
        saved, = store.list_usage_observations(task.id)
        assert saved.cost_micro_units == micro and saved.input_units == calls * 11
        assert saved.status == "OBSERVED"
        receipt = _evidence(store, task)
        assert len(receipt["receipts"]) == calls and receipt["official_debit"] is None
        assert all(r["reported_credits"] == 0.125 for r in receipt["receipts"])
    finally:
        store._conn.close()


@pytest.mark.parametrize("amount,confirmed,sibling", [
    (0.0, True, None), (4e-7, False, None), (1e-6, False, None),
    (4e-7, False, "later_zero"), (4e-7, False, "missing_row"), (4e-7, False, "still_unpriced"),
])
@pytest.mark.parametrize("reverse", [False, True])
def test_zero_csv_cannot_erase_a_small_gateway_charge(tmp_path, monkeypatch, amount, confirmed, sibling, reverse):
    from reverse_agent.platform_v1.magpie_usage_ingest import parse_usage_csv, reconcile_task_settlements

    database = tmp_path / "zero-csv.sqlite"
    store = TaskStore(database)
    try:
        task = store.create_task(title="two representations", executor_kind="opencode", binding_ref="gpt-5")
        store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
        rows = [_wire("r1", 0.0, model="gpt-5", cost=amount, **{"in": 0, "out": 0})]
        if sibling:
            rows.append(_wire("r2", 0.0, priced=False, cost=0, model="gpt-5", **{"in": 0, "out": 0}))
        if reverse:
            rows.reverse()
        store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="done",
                        metadata={"agent_session_id": "sess-1", "request_ids": [r["rid"] for r in rows]})
        _opener(monkeypatch, {"sess-1": rows, **{r["rid"]: [r] for r in rows}})
        result = reconcile_task_usage_from_magpie(store, task, env={"REVERSE_AGENT_MAGPIE": "1"})
        assert result["status"] == "reconciled"
    finally:
        store._conn.close()
    store = TaskStore(database)
    try:
        text = ("time,request_id,provider,provider_account,session,agent,served_model,input_tokens,output_tokens,cost_usd,credits\n"
                f"{_TIME},r1,workbuddy,fixture-account@example.test,sess-1,opencode,gpt-5,0,0,0.000000,0\n")
        if sibling in {"later_zero", "still_unpriced"}:
            price = "0.000000" if sibling == "later_zero" else ""
            text += f"{_TIME},r2,workbuddy,fixture-account@example.test,sess-1,opencode,gpt-5,0,0,{price},0\n"
        csv = parse_usage_csv(text)
        settled = reconcile_task_settlements(store, csv, coverage_window=(0, 2e9))["tasks"][task.id]
        assert settled["confirmed_zero"] is confirmed
        assert settled["credit_debit"] == (0 if confirmed else None)
        assert settled["payg_cash_usd"] == (0 if confirmed else None)
    finally:
        store._conn.close()


@pytest.mark.parametrize("source,expected", [("matched", "PARTIAL"), ("unrelated", "OBSERVED"),
                                             ("handed_on", "OBSERVED"), ("positive_tokens", "OBSERVED")])
def test_positive_price_is_checked_after_attribution_but_before_receipt_cap(tmp_path, source, expected):
    store = TaskStore(tmp_path / "beyond-display.sqlite")
    try:
        task = store.create_task(title="bounded receipt", executor_kind="opencode", binding_ref="gpt-5")
        store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="done", metadata={"agent_session_id": "sess-1"})
        rows = [parse_usage_request(_wire(f"r{i}", 0, cost=0, priced=i != 0, **{"in": 0, "out": 0}))
                for i in range(200)]
        rows.append(parse_usage_request(_wire("last", 0, session="other" if source == "unrelated" else "sess-1",
                                              handed_on=source == "handed_on", cost=4e-7,
                                              **{"in": int(source == "positive_tokens"), "out": 0})))
        result = reconcile_task_usage_from_magpie(store, task, usage_rows=rows)
        assert result["observation_status"] == expected and result["cost_micro_units"] is None
        assert len(_evidence(store, task)["receipts"]) == 200
        assert store.list_usage_observations(task.id)[0].input_units == int(source == "positive_tokens")
    finally:
        store._conn.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_small_positive_and_zero_from_two_scans_are_disputed(tmp_path, monkeypatch, reverse):
    store = TaskStore(tmp_path / "precision-dispute.sqlite")
    try:
        task = store.create_task(title="price conflict", executor_kind="opencode")
        store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="recorded",
                        metadata={"agent_session_id": "sess-1", "request_ids": ["r1"]})
        a, b = [_wire("r1", 2, cost=c) for c in ((0, 4e-7) if reverse else (4e-7, 0))]
        _opener(monkeypatch, {"sess-1": [a], "r1": [b]})
        result = reconcile_task_usage_from_magpie(store, task, env={"REVERSE_AGENT_MAGPIE": "1"})
        assert result["status"] == "incomplete" and store.list_usage_observations(task.id) == ()
    finally:
        store._conn.close()


@pytest.mark.parametrize("amount", [0, 2])
def test_unknown_supplier_preserves_source_credit_only(tmp_path, monkeypatch, amount):
    store = TaskStore(tmp_path / "unknown-provider.sqlite")
    try:
        task = store.create_task(title="local session", executor_kind="codex", binding_ref="fixture")
        store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="fixture",
                        metadata={"request_ids": ["r1"]})
        wire = _wire("r1", amount, provider="session-unknown", cost=0)
        row = parse_usage_request(wire)
        assert row["provider"] == "session-unknown" and row["reported_credit_identity"]["provider"] is None
        _opener(monkeypatch, {"r1": [wire]})
        result = reconcile_task_usage_from_magpie(store, task, env={"REVERSE_AGENT_MAGPIE": "1"})
        assert result["status"] == "reconciled"
        doc = _evidence(store, task)
        receipt, = doc["receipts"]
        assert receipt["reported_credits"] == amount
        assert receipt["provider_ref"] is receipt["account_ref"] is None
        assert receipt["identity_status"] == "UNKNOWN"
        assert not doc["retained_receipts_directly_matched"] and doc["official_debit"] is None
        assert result["cost_micro_units"] is None
    finally:
        store._conn.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_supplier_scans_do_not_depend_on_the_last_query(tmp_path, monkeypatch, reverse):
    store = TaskStore(tmp_path / "disputed-provider.sqlite")
    try:
        task = store.create_task(title="two reads", executor_kind="opencode")
        store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="fixture",
                        metadata={"agent_session_id": "sess-1", "request_ids": ["r1"]})
        copies = [_wire("r1", 0, provider="session-unknown", cost=0), _wire("r1", 0, cost=0)]
        if reverse:
            copies.reverse()
        _opener(monkeypatch, {"sess-1": [copies[0]], "r1": [copies[1]]})
        result = reconcile_task_usage_from_magpie(store, task, env={"REVERSE_AGENT_MAGPIE": "1"})
        assert result["status"] == "incomplete"
        assert not store.list_usage_observations(task.id)
    finally:
        store._conn.close()


def test_duplicate_request_identity_in_one_wire_page_refuses_new_settlement(tmp_path, monkeypatch):
    store = TaskStore(tmp_path / "duplicate-id.sqlite")
    task = store.create_task(title="duplicate id", executor_kind="opencode")
    store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="fixture",
                    metadata={"request_ids": ["r1"]})
    _opener(monkeypatch, {"r1": [_wire("r1", 4), _wire("r1", 4)]})
    result = reconcile_task_usage_from_magpie(store, task, env={"REVERSE_AGENT_MAGPIE": "1"})
    assert result == {"status": "incomplete", "reason": "incomplete_gateway_coverage"}
    assert store.list_usage_observations(task.id) == ()
    assert not [r for r in store.get_task(task.id).evidence_refs if r["category"] == "MagpieReportedCredits"]
    store._conn.close()


def test_credit_and_usage_evidence_are_atomic(tmp_path, monkeypatch):
    store = TaskStore(tmp_path / "atomic.sqlite")
    task = store.create_task(title="atomic evidence", executor_kind="opencode")
    store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="fixture",
                    metadata={"request_ids": ["r1"]})
    _opener(monkeypatch, {"r1": [_wire("r1", 5)]})

    original = store._bind_artifact_evidence
    def fail_after_receipt(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("synthetic failure after evidence insert")
    monkeypatch.setattr(store, "_bind_artifact_evidence", fail_after_receipt)
    result = reconcile_task_usage_from_magpie(store, task, env={"REVERSE_AGENT_MAGPIE": "1"})
    assert result == {"status": "skipped", "reason": "record_rejected"}
    assert store.list_usage_observations(task.id) == ()
    assert not [r for r in store.get_task(task.id).evidence_refs if r["category"] == "MagpieReportedCredits"]
    monkeypatch.setattr(store, "_bind_artifact_evidence", original)
    assert reconcile_task_usage_from_magpie(store, task, env={"REVERSE_AGENT_MAGPIE": "1"})["status"] == "reconciled"
    assert len(_evidence(store, task)["receipts"]) == 1
    store._conn.close()


@pytest.mark.parametrize("rids", [
    ("r" * 256 + "1", "r" * 256 + "2"),
    ("r" * 256 + "1", "r" * 256),
    ("r" * 256, "r" * 256 + "1"),
], ids=["two-overlong", "overlong-before-bounded", "bounded-before-overlong"])
def test_overlong_rid_collision_does_not_change_legacy_token_or_usd_projection(tmp_path, monkeypatch, rids):
    store = TaskStore(tmp_path / "rid-overflow.sqlite")
    task = store.create_task(title="legacy RID projection", executor_kind="opencode")
    store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="fixture",
                    metadata={"agent_session_id": "sess-1"})
    rows = [_wire(rid, 3, **{"in": 17, "out": 9}) for rid in rids]
    _opener(monkeypatch, {"sess-1": rows})
    res = reconcile_task_usage_from_magpie(store, task, env={"REVERSE_AGENT_MAGPIE": "1"})
    # Differential compatibility: main truncates both RIDs to the same 256
    # characters and correlates one existing observation. This is NOT a claim
    # that main's projection is correct; repairing it is a separate change.
    assert (res["status"], res["requests"], res["cost_micro_units"]) == ("reconciled", 1, 10_000)
    (obs,) = store.list_usage_observations(task.id)
    assert (obs.input_units, obs.output_units) == (17, 9)
    doc = _evidence(store, task)
    receipt, = doc["receipts"]
    assert receipt["reported_credits"] is None and receipt["credit_status"] == "UNKNOWN"
    assert receipt["identity_status"] == "UNKNOWN"
    assert receipt["request_ref"] is None
    assert doc["retained_receipts_directly_matched"] is False
    store._conn.close()


@pytest.mark.parametrize("field", ["rid", "provider", "providerAccount"])
def test_legacy_text_fields_keep_their_existing_bounded_projection(field):
    raw = _wire(credits=1.25, **{field: "x" * 257})
    record = parse_usage_request(raw)
    normalized_field = {"rid": "rid", "provider": "provider", "providerAccount": "provider_account"}[field]
    assert record[normalized_field] == "x" * 256
    assert record["reported_credits"] == 1.25


def test_overlong_account_keeps_legacy_provider_projection_without_assigning_credit(tmp_path, monkeypatch):
    store = TaskStore(tmp_path / "account-overflow.sqlite")
    task = store.create_task(title="legacy account projection", executor_kind="opencode")
    store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="fixture",
                    metadata={"request_ids": ["r1", "r2"]})
    rows = [_wire(rid, 2, providerAccount="a" * 256 + suffix)
            for rid, suffix in (("r1", "1"), ("r2", "2"))]
    _opener(monkeypatch, {r["rid"]: [r] for r in rows})
    res = reconcile_task_usage_from_magpie(store, task, env={"REVERSE_AGENT_MAGPIE": "1"})
    assert (res["status"], res["requests"], res["cost_micro_units"]) == ("reconciled", 2, 20_000)
    (obs,) = store.list_usage_observations(task.id)
    assert obs.provider_id == ("magpie:" + "a" * 256)[:120]
    doc = _evidence(store, task)
    assert doc["retained_receipts_directly_matched"] is False
    assert len(doc["receipts"]) == 2
    assert all(r["account_ref"] is None and r["identity_status"] == "UNKNOWN" for r in doc["receipts"])
    store._conn.close()
