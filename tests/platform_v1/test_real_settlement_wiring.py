"""Provider-free tests for #1531 real resource settlement host wiring."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
from urllib.response import addinfourl

import pytest

from reverse_agent.platform_v1.autonomy import AutonomyService
from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
from reverse_agent.platform_v1.control_store import OWNER_WINDOW_MODE, PlatformControlStore
from reverse_agent.platform_v1.multi_account.alerts import evaluate_alerts
from reverse_agent.platform_v1.multi_account.config import MultiAccountConfig
from reverse_agent.platform_v1.real_settlement import (
    reconcile_task_usage_from_magpie,
    settle_account_interval_from_store,
)
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError
from test_unattended_coordinator import _budget_window


def _magpie_row(
    *,
    rid: str = "rid-1",
    session: str = "sess-1",
    cost: float | None = 0.045,
    priced: bool = True,
    inp: int = 1000,
    out: int = 250,
    cache_read: int = 4000,
    cache_write: int = 100,
    reasoning: int = 50,
    t: str = "2026-11-26T10:01:00Z",
) -> dict:
    return {
        "rid": rid,
        "session": session,
        "t": t,
        "t_epoch": datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp(),
        "provider_account": "acct-wb",
        "served": "workbuddy/kimi-k3.1-pro",
        "model": "workbuddy/kimi-k3.1-pro",
        "input": inp,
        "output": out,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "cache_write_1h": 0,
        "reasoning": reasoning,
        "cost_usd": cost,
        "priced": priced,
        "handed_on": False,
    }


def test_positive_identity_magpie_reconciliation_upgrades_unknown_and_avoids_double_count(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "settle.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    win = _budget_window(autonomy, policy_id="magpie-reconcile", max_tokens=100_000, reservation=50_000)

    task = store.create_task(title="reconcile-me", executor_kind="opencode", binding_ref="magpie-wb")
    epoch, _ = control.claim_task(window_id=win.id, task_id=task.id, owner="o", lease_ms=60_000)
    store.add_event(
        task.id,
        event_type="EXECUTOR_COMPLETED",
        title="done",
        description="completed",
        metadata={"agent_session_id": "sess-1"},
    )
    # Local executor recorded a PARTIAL/UNKNOWN placeholder before Magpie usage reconciliation ran.
    store.append_usage_observation(
        task.id,
        observation_id="local-partial",
        execution_id=task.execution_id,
        role="executor",
        model_id="workbuddy/kimi-k3.1-pro",
        provider_id="magpie",
        source_kind="step_finish",
        source_id="local-1",
        status="PARTIAL",
        input_units=999999,
        output_units=1,
        reasoning_units=None,
        cache_read_units=None,
        cache_write_units=None,
        cost_micro_units=None,
    )

    rows = [_magpie_row(rid="rid-a", session="sess-1", cost=0.045, priced=True)]
    res = reconcile_task_usage_from_magpie(store, store.get_task(task.id), usage_rows=rows)
    assert res["status"] == "reconciled"
    assert res["observation_status"] == "OBSERVED"
    assert res["cost_micro_units"] == 45_000

    # Also test superseding a local unpriced OBSERVED row of the SAME execution_id without double-counting:
    store.append_usage_observation(
        task.id,
        observation_id="local-unpriced-observed",
        execution_id=task.execution_id,
        role="executor",
        model_id="workbuddy/kimi-k3.1-pro",
        provider_id="magpie",
        source_kind="step_finish",
        source_id="local-2",
        status="OBSERVED",
        input_units=50000,
        output_units=5000,
        reasoning_units=0,
        cache_read_units=0,
        cache_write_units=0,
        cost_micro_units=None,
    )

    # Idempotent second call skips without duplicating observations.
    res2 = reconcile_task_usage_from_magpie(store, store.get_task(task.id), usage_rows=rows)
    assert res2 == {"status": "skipped", "reason": "already_reconciled"}

    control.complete_task_claim(window_id=win.id, task_id=task.id, owner="o", epoch=epoch, result="success")
    # Weighted cost-equivalent units come ONLY from magpie_measured:
    # input(1000) + output(250) + reasoning(50) + 0.1*cache_read(400) + 1.25*cache_write(125) = 1825
    # Local 999999 PARTIAL row is NOT summed with Magpie.
    w = control.get_window(win.id)
    assert w.observed_token_units == 1825
    assert w.observed_cost_micro_units == 45_000
    assert w.unknown_observation_count == 0
    store._conn.close()


@pytest.mark.parametrize("gateway_partial", [False, True], ids=["observed", "partial"])
@pytest.mark.parametrize("marker_kind,owner_window", [
    ("canonical", True),
    ("canonical", False),
    ("managed_canonical", True),
    ("managed_canonical", False),
    ("managed_wrong_kind", True),
    ("managed_numeric_partial", True),
    ("managed_numeric_unknown", True),
    ("ordinary_unknown", True),
    ("wrong_source_id", True),
    ("numeric_partial", True),
    ("absent", True),
])
def test_magpie_settlement_preserves_only_canonical_cleanup_marker(tmp_path, gateway_partial, marker_kind, owner_window):
    store = TaskStore(tmp_path / "cleanup-settlement.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    win = _budget_window(autonomy, policy_id="cleanup-coverage", max_tokens=100_000, reservation=50_000)
    store._conn.execute("UPDATE platform_autonomous_windows SET max_cost_micro_units=500000, "
                        "per_task_cost_reservation=100000 WHERE id=?", (win.id,))
    task = store.create_task(title="cleanup-coverage", executor_kind="opencode", binding_ref="magpie-wb")
    now = datetime.now(timezone.utc)
    estimate = {"windows": {"five_hour": {"p80": 10}, "weekly": {"p80": 5}},
                "calibration": {"five_hour": 0.01, "weekly": 0.02}}
    control.prepare_quota_admission(
        task_id=task.id, binding_ref=task.binding_ref, account_ref="acct-wb",
        evidence={"account_ref": "acct-wb", "source": "magpie", "state": "OBSERVED",
                  "observed_at": now.isoformat(), "windows": [
                      {"window": "five_hour", "used_percent": 10, "resets_at": (now + timedelta(hours=1)).isoformat()},
                      {"window": "weekly", "used_percent": 5, "resets_at": (now + timedelta(days=1)).isoformat()},
                  ]},
        need=estimate,
    )
    epoch, _ = control.claim_task(window_id=win.id, task_id=task.id, owner="o", lease_ms=60_000)
    if owner_window:
        # Match the existing Owner settlement fixtures: claim admission is separate.
        store._conn.execute("UPDATE platform_autonomous_windows SET confirmation_mode=? WHERE id=?",
                            (OWNER_WINDOW_MODE, win.id))
    store.add_event(task.id, event_type="EXECUTOR_RUNNING", title="started",
                    metadata={"agent_session_id": "sess-cleanup"})
    local = dict(execution_id=task.execution_id, role="executor", model_id="workbuddy/kimi-k3.1-pro",
                 provider_id="workbuddy")
    store.append_usage_observation(task.id, **local, observation_id="local-partial",
                                   source_kind="step_finish", source_id="local-1", status="PARTIAL",
                                   input_units=999_999)
    if marker_kind != "absent":
        numeric_partial = marker_kind in {"numeric_partial", "managed_numeric_partial"}
        store.append_usage_observation(
            task.id, **local, observation_id="cleanup-marker",
            source_kind=("step_finish" if marker_kind in {"ordinary_unknown", "managed_wrong_kind"}
                         else "cleanup_unconfirmed"),
            source_id=("other-tree" if marker_kind == "wrong_source_id" else
                       "managed-server" if marker_kind.startswith("managed_") else "owned-tree"),
            status="PARTIAL" if numeric_partial else "UNKNOWN",
            **({"input_units": 999_999} if numeric_partial else {}),
        )
    # The classification alone must not substitute for a real marker.
    store.classify_failure(task.id, classification="cleanup_unconfirmed", detail="opencode_cleanup_unconfirmed")

    gateway = _magpie_row(session="sess-cleanup")
    if gateway_partial:
        gateway["cache_write"] = None
    result = reconcile_task_usage_from_magpie(store, store.get_task(task.id), usage_rows=[gateway])
    assert result["status"] == "reconciled"
    assert result["observation_status"] == ("PARTIAL" if gateway_partial else "OBSERVED")
    magpie_id = result["observation_id"]
    assert reconcile_task_usage_from_magpie(store, store.get_task(task.id), usage_rows=[gateway]) == {
        "status": "skipped", "reason": "already_reconciled",
    }
    if marker_kind == "managed_numeric_unknown":
        # The public writer rejects numbers on UNKNOWN rows. Corrupt only this
        # fixture after reconciliation to exercise the settlement defense.
        store._conn.execute(
            "UPDATE task_usage_observations SET input_units=0 WHERE id=? AND task_id=?",
            ("cleanup-marker", task.id),
        )
    raw = store.list_usage_observations(task.id)
    magpie = next(o for o in raw if o.id == magpie_id)
    assert (magpie.execution_id, magpie.input_units, magpie.output_units, magpie.reasoning_units,
            magpie.cache_read_units, magpie.cache_write_units, magpie.cost_micro_units) == (
                task.execution_id, 1000, 250, 50, 4000, None if gateway_partial else 100, 45_000)

    control.complete_task_claim(window_id=win.id, task_id=task.id, owner="o", epoch=epoch, result="terminal:FAILED")
    row = store._conn.execute("SELECT * FROM platform_budget_reservations WHERE task_id=?", (task.id,)).fetchone()
    fact = json.loads(row["settlement_json"])
    cleanup_uncertain = marker_kind in {"canonical", "managed_canonical"}
    expected_observations = {magpie_id, "cleanup-marker"} if cleanup_uncertain else {magpie_id}
    assert (row["reserved_token_units"], row["reserved_cost_micro_units"]) == (50_000, 100_000)
    unknown = cleanup_uncertain or gateway_partial
    if unknown:
        assert (row["state"], row["quota_state"], row["observed_token_units"], row["observed_cost_micro_units"]) == (
            "UNKNOWN", "UNKNOWN", None, None)
        assert fact["cost_units"] is None and fact["actual_windows"] == {"five_hour": None, "weekly": None}
        if cleanup_uncertain:
            assert fact["tokens"] == dict.fromkeys(("input", "output", "reasoning", "cache_read", "cache_write"))
            assert fact["price_units"] is None
    else:
        assert (row["state"], row["quota_state"], row["observed_token_units"], row["observed_cost_micro_units"]) == (
            "RECONCILED", "ESTIMATED", 1825, 45_000)
        assert fact["tokens"] == {"input": 1000, "output": 300, "reasoning": 50, "cache_read": 4000, "cache_write": 100}
        assert fact["cost_units"] == 0.045
        assert fact["actual_windows"] == pytest.approx({"five_hour": 4.5, "weekly": 2.25})
    assert set(fact["observation_ids"]) == expected_observations

    after = control.get_window(win.id)
    assert after.unknown_observation_count == int(cleanup_uncertain) + int(gateway_partial)
    budget = control.window_budget_summary(win.id)
    if owner_window:
        # The Owner-window floor is charged once; UNKNOWN facts above are not invented measurements.
        charge = (50_000, 100_000) if unknown else (1825, 45_000)
        assert (after.status, after.observed_token_units, after.observed_cost_micro_units) == ("ACTIVE", *charge)
        assert (budget["reserved_token_units"], budget["reserved_cost_micro_units"]) == (0, 0)
        assert (budget["remaining_token_units"], budget["remaining_cost_micro_units"]) == (100_000 - charge[0], 500_000 - charge[1])
    else:
        assert (after.status, after.stop_reason) == ("BLOCKED", "usage_unknown")
        assert (after.observed_token_units, after.observed_cost_micro_units) == (0, 0)
        assert (budget["reserved_token_units"], budget["reserved_cost_micro_units"]) == (50_000, 100_000)

    # Even superseded local observations retain their raw counters and exactly one charge receipt.
    def charges():
        return [tuple(r) for r in store._conn.execute(
            "SELECT observation_id,task_id,window_id,claim_epoch FROM platform_usage_charges "
            "WHERE task_id=? ORDER BY observation_id", (task.id,))]

    expected_charges = sorted((o.id, task.id, win.id, epoch) for o in raw)
    assert charges() == expected_charges
    assert store.list_usage_observations(task.id) == raw
    with pytest.raises(TaskStoreError, match="coordinator_claim_fenced"):
        control.complete_task_claim(window_id=win.id, task_id=task.id, owner="o", epoch=epoch, result="terminal:FAILED")
    assert charges() == expected_charges
    assert control.window_budget_summary(win.id) == budget
    store._conn.close()


def test_unpriced_magpie_row_stays_unknown_cost_not_zero(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "unpriced.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    cash_win = _budget_window(autonomy, policy_id="cash-cap", max_tokens=100_000, reservation=50_000)
    control._conn.execute("UPDATE platform_autonomous_windows SET max_cost_micro_units = 5000000 WHERE id = ?", (cash_win.id,))
    control._conn.commit()

    task = store.create_task(title="unpriced-magpie", executor_kind="opencode", binding_ref="b1")
    epoch, _ = control.claim_task(window_id=cash_win.id, task_id=task.id, owner="o", lease_ms=60_000)
    store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="done", description="ok", metadata={"agent_session_id": "sess-unpriced"})

    res = reconcile_task_usage_from_magpie(
        store,
        store.get_task(task.id),
        usage_rows=[_magpie_row(rid="rid-u", session="sess-unpriced", cost=None, priced=False)],
    )
    assert res["status"] == "reconciled"
    assert res["cost_micro_units"] is None
    assert res["unpriced_calls"] == 1

    control.complete_task_claim(window_id=cash_win.id, task_id=task.id, owner="o", epoch=epoch, result="success")
    w = control.get_window(cash_win.id)
    # Fail-closed: cash-enforced window must NOT treat unpriced cost as $0.00!
    assert (w.status, w.stop_reason) == ("BLOCKED", "usage_unknown")
    store._conn.close()


def test_pre_dispatch_refusal_settles_confirmed_zero_in_owner_window(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "refusal.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    now = datetime.now(timezone.utc)
    policy = {
        "policy_id": "owner-zero-refusal",
        "policy_revision": 1,
        "owner_identity": "owner@example",
        "starts_at": (now - timedelta(seconds=5)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/Nerelan"],
        "capabilities": ["execute_task", "land_reviewed_pr"],
        "max_tasks": 12,
        "max_token_units": 80_000_000,
        "per_task_token_reservation": 6_600_000,
        "confirmation": "ACTIVATE",
    }
    autonomy.activate(policy)
    win = control.active_window()
    assert win is not None

    task = store.create_task(title="refused-review", repository="dddd2024/Nerelan", executor_kind="codex", binding_ref="chatgpt-gpt")
    epoch, _ = control.claim_task(window_id=win.id, task_id=task.id, owner="o", lease_ms=60_000)
    control._conn.execute("UPDATE platform_autonomous_windows SET confirmation_mode = ? WHERE id = ?", (OWNER_WINDOW_MODE, win.id))
    control._conn.commit()
    store.classify_failure(task.id, classification="review_not_independent", detail="review_not_independent")
    control.complete_task_claim(window_id=win.id, task_id=task.id, owner="o", epoch=epoch, result="terminal:FAILED")

    updated = control.get_window(win.id)
    res_row = store._conn.execute("SELECT state, observed_token_units FROM platform_budget_reservations WHERE task_id = ?", (task.id,)).fetchone()
    # Refused pre-dispatch task must settle at 0 rather than burning 6.6M UNKNOWN reservation!
    assert (res_row["state"], res_row["observed_token_units"]) == ("RECONCILED", 0)
    assert updated.observed_token_units == 0
    assert updated.unknown_observation_count == 0
    store._conn.close()


def test_settle_account_interval_from_store_delegates_to_magpie_settlement(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "interval.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    win = _budget_window(autonomy, policy_id="interval", max_tokens=100_000, reservation=50_000)

    t1 = store.create_task(title="wb-task", executor_kind="opencode", binding_ref="wb-b")
    e1, _ = control.claim_task(window_id=win.id, task_id=t1.id, owner="o", lease_ms=60_000)
    store.add_event(t1.id, event_type="EXECUTOR_COMPLETED", title="done", description="ok", metadata={"agent_session_id": "sess-wb"})
    rows = [_magpie_row(rid="rid-wb-1", session="sess-wb", cost=0.10, priced=True, t="2026-11-26T10:05:00Z")]
    reconcile_task_usage_from_magpie(store, store.get_task(t1.id), usage_rows=rows)
    control.complete_task_claim(window_id=win.id, task_id=t1.id, owner="o", epoch=e1, result="success")
    store._conn.execute("UPDATE platform_budget_reservations SET account_ref = 'acct-wb' WHERE task_id = ?", (t1.id,))
    store._conn.commit()

    before = {"account_ref": "acct-wb", "source": "magpie", "observed_at": "2026-11-26T10:00:00Z", "window": "credits", "credits_remaining": 500.0, "resets_at": "2026-12-01T00:00:00Z"}
    after = {"account_ref": "acct-wb", "source": "magpie", "observed_at": "2026-11-26T10:10:00Z", "window": "credits", "credits_remaining": 494.0, "resets_at": "2026-12-01T00:00:00Z"}
    conv = {"evidenced": True, "account_ref": "acct-wb", "window": "credits", "credits_per_usd": 60.0, "provenance": "magpie-ledger", "observed_at": "2026-11-26T10:10:00Z"}

    settled = settle_account_interval_from_store(store, before=before, after=after, magpie_rows=rows, account_ref="acct-wb", window_id=win.id, credit_conversion=conv)
    assert settled["status"] == "PARTIAL"  # money estimate stays ESTIMATED residual
    assert settled["account_delta_credits"] == 6.0
    assert settled["unattributed_residual_credits"] == 0.0
    assert len(settled["tasks"]) == 1
    store._conn.close()


def test_magpie_disabled_performs_zero_network_calls(tmp_path: Path, monkeypatch) -> None:
    store = TaskStore(tmp_path / "offline.sqlite3")
    task = store.create_task(title="offline", executor_kind="opencode")
    monkeypatch.delenv("REVERSE_AGENT_MAGPIE", raising=False)
    res = reconcile_task_usage_from_magpie(store, task, env={})
    assert res == {"status": "skipped", "reason": "magpie_disabled"}
    store._conn.close()


@pytest.mark.parametrize("owner_window", [False, True])
@pytest.mark.parametrize("case", ["team", "missing", "unbound", "outside", "outside_parts", "conflict", "wrong_epoch",
                                  "legacy_review_price", "step_review_price", "native_overlap", "free_route",
                                  "outside_larger", "team_larger", "single_complete", "single_missing",
                                  "same_role_missing", "single_local_missing"])
def test_mixed_role_budget_respects_gateway_coverage_and_independent_review(tmp_path, owner_window, case):
    from reverse_agent.model_access.magpie_usage import parse_usage_request
    from tests.platform_v1.test_magpie_reported_credit_receipts import _wire

    database = tmp_path / "mixed.sqlite"
    store = TaskStore(database)
    try:
        control = PlatformControlStore(store)
        service = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
        win = _budget_window(service, policy_id="mixed", max_tokens=200_000, reservation=50_000)
        single = case in {"single_complete", "single_missing", "single_local_missing"}
        outside = case in {"outside", "outside_parts", "legacy_review_price", "step_review_price", "native_overlap",
                           "outside_larger"}
        priced_cap = case in {"legacy_review_price", "step_review_price"}
        if priced_cap:
            store._conn.execute("UPDATE platform_autonomous_windows SET max_cost_micro_units=500000, "
                                "per_task_cost_reservation=5000 WHERE id=?", (win.id,))
        task = store.create_task(title="scope", executor_kind="codex" if case == "native_overlap" else "opencode",
                                 binding_ref="gpt-5",
                                 orchestration_mode="single" if outside or single else "sequential_team")
        if single or case == "same_role_missing":
            store._conn.execute("UPDATE platform_autonomous_windows SET max_token_units=50000 WHERE id=?", (win.id,))
        epoch, _ = control.claim_task(window_id=win.id, task_id=task.id, owner="owner", lease_ms=60_000)
        if owner_window:
            store._conn.execute("UPDATE platform_autonomous_windows SET confirmation_mode=? WHERE id=?",
                                (OWNER_WINDOW_MODE, win.id))
        if case == "free_route":
            store.add_event(task.id, event_type="MODEL_SELECTED", title="existing policy",
                            metadata={"binding_ref": "gpt-5", "candidates": [{"binding_id": "gpt-5", "cost_class": "free"}]})

        def observe(role, units, *, external=False, part=False):
            key = f"msg-{role}" + (":part" if part else "")
            kind = "step_finish" if part else "assistant_message"
            if case == "native_overlap" and not external:
                kind = "native_summary"
            price = 2000 if external else None
            if external and not part and priced_cap:
                price = 0 if case == "legacy_review_price" else None
            store.append_usage_observation(
                task.id, observation_id=key, execution_id=task.execution_id,
                role="executor" if single else role, model_id="gpt-5",
                provider_id="fixture", source_kind=kind, source_id=key,
                status="OBSERVED", input_units=units, output_units=0, cache_read_units=0,
                cache_write_units=0, reasoning_units=0, cost_micro_units=price)

        rows = []
        stages = [("executor", 40_000)] if outside else [("planner", 10_000), ("coder", 30_000), ("reviewer", 20_000)]
        for role, amount in stages:
            gap = case in {"same_role_missing", "single_local_missing"} and role == "coder"
            observe(role, 10_000 if gap else amount)
            rid, session = f"rid-{role}", "s-one" if single else f"s-{role}"
            meta = dict(agent_session_id=session, request_ids=[rid, "rid-extra"] if gap else [rid])
            if gap:
                rows.append(parse_usage_request(_wire("rid-extra", 1, session=session, model="gpt-5",
                                                     **{"in": 20_000, "out": 0})))
                amount = 10_000
            store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="receipt", metadata=meta)
            if case != "unbound":
                store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="role",
                                metadata=dict(meta, role="executor" if single else role, execution_id=task.execution_id))
            if case not in {"missing", "free_route", "single_missing"} or role != "reviewer":
                value = 0 if case == "conflict" and role == "reviewer" else amount
                if case == "outside_larger" or (case == "team_larger" and role == "coder"):
                    value += 40_000
                rows.append(parse_usage_request(_wire(rid, 1, session=session, model="gpt-5", **{"in": value, "out": 0})))
        if outside:
            observe("reviewer", 20_000, external=True)
            if case in {"outside_parts", "step_review_price"}:
                observe("reviewer", 20_000, external=True, part=True)
        if case == "wrong_epoch":
            store._conn.execute("UPDATE task_usage_observations SET claim_epoch=0 WHERE role='reviewer'")

        def fetch(*, base_url, query):
            return dict(status="ok", complete=True, rows=[r for r in rows if query in (r["session"], r["rid"])])

        result = reconcile_task_usage_from_magpie(store, task, usage_fetcher=fetch)
        assert result["status"] == "reconciled"
        raw = store.list_usage_observations(task.id)
        if case in {"same_role_missing", "single_local_missing"}:
            store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
        control.complete_task_claim(window_id=win.id, task_id=task.id, owner="owner", epoch=epoch, result="success")
    finally:
        store._conn.close()

    store = TaskStore(database)
    try:
        control = PlatformControlStore(store)
        reservation = store._conn.execute("SELECT * FROM platform_budget_reservations WHERE task_id=?", (task.id,)).fetchone()
        after = control.get_window(win.id)
        fact = json.loads(reservation["settlement_json"])
        if case in {"same_role_missing", "single_local_missing"}:
            from reverse_agent.platform_v1.usage_ledger import task_token_records

            assert all(r.status == "OBSERVED" for r in raw)
            assert sum(r.input_units for r in raw if r.source_kind != "magpie_measured") == 40_000
            assert task_token_records(store)[0]["tokens"]["input"] == 60_000
        if case in {"team", "outside", "outside_parts", "single_complete", "single_local_missing"}:
            assert reservation["state"] == "OVERRUN"
            assert reservation["observed_token_units"] == after.observed_token_units == fact["tokens"]["input"] == 60_000
            assert reservation["observed_cost_micro_units"] == (12_000 if outside else len(rows) * 10_000)
            assert len(fact["observation_ids"]) == (2 if outside else 1)
        else:
            assert reservation["state"] == reservation["quota_state"] == "UNKNOWN"
            assert reservation["observed_token_units"] is reservation["observed_cost_micro_units"] is None
            assert fact["cost_units"] is fact["price_units"] is None and fact["cost_basis"] == "unknown"
            if owner_window:
                expected = {"outside_larger": 100_000, "team_larger": 100_000, "free_route": 0}
                assert after.observed_token_units == expected.get(case, 60_000)
                if single or case == "same_role_missing":
                    assert (after.status, after.stop_reason) == ("BLOCKED", "usage_unknown_budget_reached")
                if priced_cap:
                    assert after.observed_cost_micro_units == (12_000 if case == "step_review_price" else 10_000)
            else:
                assert (after.status, after.stop_reason) == ("BLOCKED", "usage_unknown")
                assert control.window_budget_summary(win.id)["reserved_token_units"] == 50_000
        assert store.list_usage_observations(task.id) == raw
        with pytest.raises(TaskStoreError, match="fenced"):
            control.complete_task_claim(window_id=win.id, task_id=task.id, owner="owner", epoch=epoch, result="success")
        assert control.get_window(win.id).observed_token_units == after.observed_token_units
        charges = store._conn.execute(
            "SELECT observation_id FROM platform_usage_charges WHERE task_id=?", (task.id,)).fetchall()
        assert sorted(row["observation_id"] for row in charges) == sorted(r.id for r in raw)
    finally:
        store._conn.close()


@pytest.mark.parametrize("owner_window", [False, True])
@pytest.mark.parametrize("case", ["complete", "cleanup", "missing_role", "external", "no_price", "all_priced",
                                  "single_full", "single_missing", "single_priced", "single_low",
                                  "single_higher_step", "single_lower_step", "external_higher_step"])
def test_known_role_cost_still_bounds_an_unpriced_gateway_total(tmp_path, owner_window, case):
    from reverse_agent.model_access.magpie_usage import parse_usage_request
    from reverse_agent.platform_v1.opencode_evidence import _extract_usage_observations, _persist_usage_observations
    from tests.platform_v1.test_magpie_reported_credit_receipts import _wire

    store = TaskStore(tmp_path / "charge-limit.sqlite")
    try:
        control = PlatformControlStore(store)
        service = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
        win = _budget_window(service, policy_id="amount", max_tokens=200_000, reservation=50_000)
        store._conn.execute("UPDATE platform_autonomous_windows SET max_cost_micro_units=15000, "
                            "per_task_cost_reservation=5000 WHERE id=?", (win.id,))
        external = case in {"external", "external_higher_step"}
        single = case.startswith("single_")
        task = store.create_task(title="limit", binding_ref="gpt-5", executor_kind="opencode",
                                 orchestration_mode="single" if external or single else "sequential_team")
        epoch, _ = control.claim_task(window_id=win.id, task_id=task.id, owner="test", lease_ms=60_000)
        if owner_window:
            store._conn.execute("UPDATE platform_autonomous_windows SET confirmation_mode=? WHERE id=?",
                                (OWNER_WINDOW_MODE, win.id))

        def write(role, quantity, fee):
            event = dict(role="assistant", id="msg-"+role, cost=fee,
                         tokens=dict(input=quantity, output=0, cache=dict(read=0, write=0), reasoning=0))
            if ((case in {"single_higher_step", "single_lower_step"} and role == "planner")
                    or (case == "external_higher_step" and role == "reviewer")):
                step = dict(type="step-finish", id="part", messageID=event["id"], tokens=event["tokens"],
                            cost=.003 if case == "single_lower_step" else .020)
                _persist_usage_observations(store, task.id, _extract_usage_observations(
                    json.dumps(step), task_id=task.id, execution_id=task.execution_id,
                    role="executor" if single else role, fallback_model_id="gpt-5"))
                if case == "single_higher_step":
                    event["cost"] = .003
            _persist_usage_observations(store, task.id, _extract_usage_observations(
                json.dumps(event), task_id=task.id, execution_id=task.execution_id,
                role="executor" if single else role, fallback_model_id="gpt-5"))

        stages = [("executor", 40_000)] if external else [("planner", 10_000), ("coder", 30_000), ("reviewer", 20_000)]
        rows = []
        for role, units in stages:
            session, rid = ("single" if single else "s-" + role), "r-" + role
            if not single:
                store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="done", metadata={
                    "agent_session_id": session, "request_ids": [rid], "execution_id": task.execution_id, "role": role})
            if not external:
                write(role, units, .020 if role == "planner" and case != "no_price" else None)
            if case in {"missing_role", "single_missing"} and role == "reviewer":
                continue
            priced = case in {"all_priced", "single_priced", "single_low"} or (role != "coder" and not external)
            price = .001 if case == "single_low" else .01
            rows.append(parse_usage_request(_wire(rid, 3, session=session, model="gpt-5", priced=priced,
                                                  cost=price if priced else 0, **{"in": units, "out": 0})))
        if single:
            store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="done", metadata={
                "agent_session_id": "single", "request_ids": ["r-"+label for label, _ in stages],
                "execution_id": task.execution_id, "role": "executor"})
        result = reconcile_task_usage_from_magpie(store, task, usage_rows=rows)
        expected_total = {"all_priced": 30_000, "single_priced": 30_000, "single_low": 3000}
        assert result["cost_micro_units"] == expected_total.get(case)
        if external:
            # The final local price and separate review arrive before claim closure.
            write("executor", 40_000, .020)
            write("reviewer", 20_000, .002)
        if case == "cleanup":
            store.append_usage_observation(
                task.id, observation_id="marker", execution_id=task.execution_id, role="executor", model_id="gpt-5",
                provider_id="fixture", source_kind="cleanup_unconfirmed", source_id="owned-tree", status="UNKNOWN")
        raw = store.list_usage_observations(task.id)
        control.complete_task_claim(window_id=win.id, task_id=task.id, owner="test", epoch=epoch, result="success")
        assert store.list_usage_observations(task.id) == raw
        row = store._conn.execute("SELECT * FROM platform_budget_reservations WHERE task_id=?", (task.id,)).fetchone()
        after = control.get_window(win.id)
        if case in {"all_priced", "single_priced"}:
            assert row["state"] == "OVERRUN" and after.observed_cost_micro_units == 30_000
            return
        assert row["state"] == row["quota_state"] == "UNKNOWN" and row["observed_cost_micro_units"] is None
        assert json.loads(row["settlement_json"])["cost_units"] is None
        budget = control.window_budget_summary(win.id)
        if owner_window:
            expected = {"external": 22_000, "external_higher_step": 40_000, "no_price": 5000}.get(case, 20_000)
            assert after.observed_token_units == 60_000 and after.observed_cost_micro_units == expected
            assert budget["remaining_cost_micro_units"] == max(0, 15_000 - expected)
            if expected >= 15_000:
                assert (after.status, after.stop_reason) == ("BLOCKED", "usage_unknown_budget_reached")
            else:
                assert after.status == "ACTIVE"
        else:
            assert (after.status, after.stop_reason) == ("BLOCKED", "usage_unknown")
            assert after.observed_cost_micro_units == 0 and budget["reserved_cost_micro_units"] == 5000
    finally:
        store._conn.close()


@pytest.fixture
def identity_task():
    store = TaskStore(":memory:")
    task = store.create_task(title="filtered usage", executor_kind="opencode")
    store.add_event(
        task.id, event_type="EXECUTOR_COMPLETED", title="done",
        metadata={"agent_session_id": "sess-1", "request_ids": ["rid-1", "rid-2", "sess-1"]},
    )
    try:
        yield store, task
    finally:
        store._conn.close()


def test_default_fetcher_queries_each_distinct_identity_with_five_second_timeout(identity_task, monkeypatch):
    store, task = identity_task
    calls = []
    receipt = {
        "rid": "rid-1", "session": "sess-1", "t": "2026-11-26T10:01:00Z", "cost": 0.045, "priced": True,
        "in": 1000, "out": 250, "cache_read": 4000, "cache_write": 100, "reasoning": 50,
    }

    def open_request(request, timeout):
        calls.append((request.selector, timeout))
        if request.selector == "/api/hello":
            payload = {"name": "magpie", "version": "fixture"}
        else:
            rows = [receipt] if request.selector.endswith(("&q=sess-1", "&q=rid-1")) else []
            payload = {"offset": 0, "total": len(rows), "rows": rows}
        return addinfourl(BytesIO(json.dumps(payload).encode()), {}, request.full_url, 200)

    monkeypatch.setattr("reverse_agent.model_access.http_safe.urlopen", open_request)
    result = reconcile_task_usage_from_magpie(store, task, env={"REVERSE_AGENT_MAGPIE": "1"})

    assert calls == [
        (path, 5.0)
        for query in ("sess-1", "rid-1", "rid-2")
        for path in ("/api/hello", f"/v1/magpie/usage/requests?offset=0&limit=50&q={query}")
    ]
    assert result["status"] == "reconciled" and result["observation_status"] == "OBSERVED"
    assert result["requests"] == 1 and result["cost_micro_units"] == 45_000


@pytest.mark.parametrize("priced, expected_cost", [(True, 75_000), (False, None)])
def test_identity_queries_deduplicate_overlaps_and_require_exact_matches(identity_task, priced, expected_cost):
    store, task = identity_task
    calls = []
    shared = _magpie_row()
    rows = {
        "sess-1": [shared, _magpie_row(rid="session-only", cost=0.01),
                   _magpie_row(rid="unrelated", session="sess-10", cost=10.0)],
        "rid-1": [shared],
        "rid-2": [_magpie_row(rid="rid-2", session="other", cost=0.02, priced=priced)],
    }

    def fetch(*, base_url, query):
        calls.append((base_url, query))
        return {"status": "ok", "complete": True, "rows": rows[query]}

    url = "http://localhost:1234"
    result = reconcile_task_usage_from_magpie(store, task, magpie_url=url, usage_fetcher=fetch)
    assert calls == [(url, "sess-1"), (url, "rid-1"), (url, "rid-2")]
    assert result["status"] == "reconciled" and result["requests"] == 3
    observation, = store.list_usage_observations(task.id)
    assert observation.source_kind == "magpie_measured"
    assert observation.input_units == 3000 and observation.cost_micro_units == expected_cost


@pytest.mark.parametrize("reverse_queries", [False, True], ids=["query-order", "reversed-query-order"])
@pytest.mark.parametrize("change", [
    pytest.param({"input": 500}, id="tokens"),
    pytest.param({"cost_usd": 0.0}, id="priced-zero"),
    pytest.param({"priced": False}, id="price-unconfirmed"),
    pytest.param({"session": "another-session"}, id="session-attribution"),
    pytest.param({"provider_account": "another-fixture"}, id="account-attribution"),
    pytest.param({"served": "fixture/other"}, id="served-model"),
    pytest.param({"handed_on": True}, id="handed-on"),
    pytest.param({"t_epoch": None}, id="timestamp-unavailable"),
])
def test_scoped_conflicting_copies_do_not_replace_local_usage(tmp_path, reverse_queries, change):
    queries = ["rid", "rid-1"]
    if reverse_queries:
        queries.reverse()
    copies = {"rid": _magpie_row(), "rid-1": {**_magpie_row(), **change}}
    calls = []

    def fetch(*, base_url, query):
        calls.append(query)
        return {"status": "ok", "complete": True, "rows": [copies[query]]}

    db = tmp_path / "synthetic-conflict.sqlite3"
    store = TaskStore(db)
    try:
        task = store.create_task(title="Ordinary scoped read", executor_kind="opencode")
        store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="synthetic",
                        metadata={"request_ids": queries})
        retained = store.append_usage_observation(
            task.id, observation_id="local-partial", execution_id=task.execution_id,
            role="executor", model_id="fixture/model", provider_id="fixture",
            source_kind="step_finish", source_id="local", status="PARTIAL", input_units=3,
        )
    finally:
        store._conn.close()

    for _ in range(2):  # Repeat the ordinary read across reopen; no automatic retry.
        reopened = TaskStore(db)
        try:
            result = reconcile_task_usage_from_magpie(reopened, reopened.get_task(task.id), usage_fetcher=fetch)
            assert result == {"status": "incomplete", "reason": "incomplete_gateway_coverage"}
            assert reopened.list_usage_observations(task.id) == (retained,)
        finally:
            reopened._conn.close()
    assert calls == queries * 2


@pytest.mark.parametrize("include_match", [False, True], ids=["no-authoritative-row", "equivalent-copy"])
def test_incidental_and_unattributed_differences_do_not_create_a_hold(identity_task, include_match):
    store, task = identity_task

    def fetch(*, base_url, query):
        rows = []
        if query in {"sess-1", "rid-1"}:
            session_query = query == "sess-1"
            rows.append(_magpie_row(rid="unrelated", session="outside", inp=1 if session_query else 2))
            rows.append({**_magpie_row(inp=5 if session_query else 6), "rid": "rid-2", "handed_on": True})
            if include_match:
                # Same measured evidence; differences are merely diagnostic/formatting.
                rows.append({**_magpie_row(), "tries": 1 if session_query else 2,
                             "t": "2026-11-26T10:01:00Z" if session_query else "2026-11-26T10:01:00+00:00"})
        return {"status": "ok", "complete": True, "rows": rows}

    result = reconcile_task_usage_from_magpie(store, task, usage_fetcher=fetch)
    if include_match:
        assert result["status"] == "reconciled" and result["requests"] == 1
        (observation,) = store.list_usage_observations(task.id)
        assert (observation.status, observation.input_units, observation.cost_micro_units) == ("OBSERVED", 1000, 45_000)

        def unexpected_read(**kwargs):
            pytest.fail("already reconciled observations do not start a fresh read")

        assert reconcile_task_usage_from_magpie(store, task, usage_fetcher=unexpected_read) == {
            "status": "skipped", "reason": "already_reconciled",
        }
    else:
        assert result == {"status": "no_match", "reason": "no_matching_magpie_requests"}
        assert store.list_usage_observations(task.id) == ()


@pytest.mark.parametrize("missing_first", [True, False], ids=["absence-first", "absence-last"])
@pytest.mark.parametrize(("direct", "change", "status"), [
    pytest.param(True, {}, "reconciled", id="direct-rid-enrichment"),
    pytest.param(False, {}, "incomplete", id="session-only-insufficient"),
    pytest.param(True, {"provider_account": "fixture-other"}, "incomplete", id="account-conflict"),
    pytest.param(True, {"input": 28}, "incomplete", id="counter-conflict"),
    pytest.param(True, {"cost_usd": 0.0}, "incomplete", id="confirmed-price-conflict"),
])
def test_optional_session_enrichment_requires_direct_rid_and_equal_accounting(
    identity_task, missing_first, direct, change, status
):
    store, task = identity_task
    rid = "rid-1" if direct else "implicit-rid"
    missing = _magpie_row(rid=rid)
    missing.pop("session")
    enriched = {**_magpie_row(rid=rid, session="reported-session" if direct else "sess-1"), **change}
    copies = [missing, enriched] if missing_first else [enriched, missing]

    def fetch(*, base_url, query):
        selected = {"sess-1": [copies[0]], "rid-1": [copies[1]], "rid-2": []}
        return {"status": "ok", "complete": True, "rows": selected[query]}

    result = reconcile_task_usage_from_magpie(store, task, usage_fetcher=fetch)
    if status == "incomplete":
        assert result == {"status": "incomplete", "reason": "incomplete_gateway_coverage"}
        assert store.list_usage_observations(task.id) == ()
    else:
        assert result["status"] == "reconciled"
        assert result["requests"] == 1
        (measured,) = store.list_usage_observations(task.id)
        assert (measured.status, measured.input_units, measured.cost_micro_units) == ("OBSERVED", 1000, 45_000)


@pytest.mark.parametrize("omitted_at", [0, 1, 2])
def test_optional_session_enrichment_cannot_bridge_two_reported_sessions(identity_task, omitted_at):
    store, task = identity_task
    sessions = [_magpie_row(session="synthetic-session-a"), _magpie_row(session="synthetic-session-b")]
    missing = _magpie_row()
    missing.pop("session")
    sessions.insert(omitted_at, missing)

    def fetch(*, base_url, query):
        selected = {"sess-1": sessions[0], "rid-1": sessions[1], "rid-2": sessions[2]}
        return {"status": "ok", "complete": True, "rows": [selected[query]]}

    assert reconcile_task_usage_from_magpie(store, task, usage_fetcher=fetch) == {
        "status": "incomplete", "reason": "incomplete_gateway_coverage",
    }
    assert store.list_usage_observations(task.id) == ()


@pytest.mark.parametrize("positive_first", [False, True])
def test_session_only_attribution_conflict_checks_all_copies(identity_task, positive_first):
    store, task = identity_task
    rows = [_magpie_row(rid="implicit-task-request"),
            _magpie_row(rid="implicit-task-request", session="unrelated")]
    if not positive_first:
        rows.reverse()

    def fetch(*, base_url, query):
        selected = {"sess-1": [rows[0]], "rid-1": [rows[1]], "rid-2": []}
        return {"status": "ok", "complete": True, "rows": selected[query]}

    assert reconcile_task_usage_from_magpie(store, task, usage_fetcher=fetch) == {
        "status": "incomplete", "reason": "incomplete_gateway_coverage",
    }
    assert store.list_usage_observations(task.id) == ()


@pytest.mark.parametrize("failure, expected", [
    ({"status": "ok", "complete": False}, {"status": "incomplete", "reason": "incomplete_gateway_coverage"}),
    ({"status": "ok", "complete": 1}, {"status": "incomplete", "reason": "incomplete_gateway_coverage"}),
    ({"status": "unavailable", "reason": "request_timeout"}, {"status": "unavailable", "reason": "request_timeout"}),
    ({"status": "refused", "reason": "invalid_query"}, {"status": "unavailable", "reason": "invalid_query"}),
])
def test_failed_second_identity_scan_discards_first_scan(identity_task, failure, expected):
    store, task = identity_task
    calls = []

    def fetch(**kwargs):
        calls.append(kwargs["query"])
        if kwargs["query"] == "sess-1":
            return {"status": "ok", "complete": True, "rows": [_magpie_row()]}
        return failure

    assert reconcile_task_usage_from_magpie(store, task, usage_fetcher=fetch) == expected
    assert calls == ["sess-1", "rid-1"]
    assert store.list_usage_observations(task.id) == ()


def test_scrubbed_rid_cannot_be_counted_across_queries(identity_task):
    store, task = identity_task

    def fetch(*, base_url, query):
        row = _magpie_row()
        if query == "sess-1":
            row["rid"] = None
        return {"status": "ok", "complete": True, "rows": [row]}

    result = reconcile_task_usage_from_magpie(store, task, usage_fetcher=fetch)
    assert result == {"status": "incomplete", "reason": "incomplete_gateway_coverage"}
    assert store.list_usage_observations(task.id) == ()


def test_identity_query_cap_refuses_partial_coverage_before_fetch(identity_task):
    store, task = identity_task
    store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="more requests",
                    metadata={"request_ids": [f"rid-{i}" for i in range(1, 17)]})
    result = reconcile_task_usage_from_magpie(
        store, task, usage_fetcher=lambda **kwargs: pytest.fail("too many identities"),
    )
    assert result == {"status": "incomplete", "reason": "incomplete_gateway_coverage"}
    assert store.list_usage_observations(task.id) == ()


def test_legacy_base_url_fetcher_is_called_once_for_all_identities(identity_task):
    store, task = identity_task
    calls = []

    def fetch(base_url):
        calls.append(base_url)
        return {"status": "ok", "complete": True, "rows": [_magpie_row()]}

    result = reconcile_task_usage_from_magpie(store, task, env={}, usage_fetcher=fetch)
    assert calls == ["http://127.0.0.1:3425"]
    assert result["status"] == "reconciled" and result["cost_micro_units"] == 45_000


def test_pool_monitor_alerts_on_exhausted_stop_reason_and_unknown_usage() -> None:
    runtime = {
        "budget": {
            "max_token_units": 80_000_000,
            "remaining_token_units": 0,
            "stop_reason": "usage_unknown_budget_reached",
            "unknown_observation_count": 12,
        }
    }
    alerts = evaluate_alerts({"source": "none"}, runtime, MultiAccountConfig(), now=1000.0)
    keys = {(a.code, a.subject) for a in alerts}
    assert ("window_budget_exhausted", "window") in keys
    assert ("window_unknown_usage", "window") in keys


def test_incomplete_gateway_coverage_does_not_supersede_local_usage(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "incomplete.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    win = _budget_window(autonomy, policy_id="incomplete-cov", max_tokens=100_000, reservation=50_000)

    task = store.create_task(title="partial-scan", executor_kind="opencode", binding_ref="magpie-wb")
    epoch, _ = control.claim_task(window_id=win.id, task_id=task.id, owner="o", lease_ms=60_000)
    store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="done", description="ok", metadata={"agent_session_id": "sess-inc"})
    store.append_usage_observation(
        task.id,
        observation_id="local-partial-keep",
        execution_id=task.execution_id,
        role="executor",
        model_id="workbuddy/kimi-k3.1-pro",
        provider_id="magpie",
        source_kind="step_finish",
        source_id="local-inc",
        status="PARTIAL",
        input_units=5000,
        output_units=100,
        reasoning_units=None,
        cache_read_units=None,
        cache_write_units=None,
        cost_micro_units=None,
    )

    partial_payload = {
        "status": "ok",
        "reason": None,
        "complete": False,
        "reached_cap": True,
        "rows": [_magpie_row(rid="rid-subset", session="sess-inc", cost=0.01, priced=True)],
    }
    res = reconcile_task_usage_from_magpie(
        store,
        store.get_task(task.id),
        usage_fetcher=lambda **_: partial_payload,
    )
    assert res == {"status": "incomplete", "reason": "incomplete_gateway_coverage"}

    rows = store._conn.execute(
        "SELECT source_kind FROM task_usage_observations WHERE task_id = ?",
        (task.id,),
    ).fetchall()
    assert [r["source_kind"] for r in rows] == ["step_finish"]

    control.complete_task_claim(window_id=win.id, task_id=task.id, owner="o", epoch=epoch, result="terminal:FAILED")
    res_row = store._conn.execute(
        "SELECT state FROM platform_budget_reservations WHERE task_id = ?",
        (task.id,),
    ).fetchone()
    assert res_row["state"] == "UNKNOWN"
    store._conn.close()


def test_pre_dispatch_refusal_propagates_confirmed_zero_to_quota_settlement(tmp_path: Path) -> None:
    from reverse_agent.platform_v1 import quota_reservation

    store = TaskStore(tmp_path / "quota-zero.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    now = datetime.now(timezone.utc)
    policy = {
        "policy_id": "owner-quota-zero",
        "policy_revision": 1,
        "owner_identity": "owner@example",
        "starts_at": (now - timedelta(seconds=5)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/Nerelan"],
        "capabilities": ["execute_task"],
        "max_tasks": 12,
        "max_token_units": 80_000_000,
        "per_task_token_reservation": 6_600_000,
        "confirmation": "ACTIVATE",
    }
    autonomy.activate(policy)
    win = control.active_window()
    assert win is not None

    task = store.create_task(title="refused-quota", repository="dddd2024/Nerelan", executor_kind="codex", binding_ref="chatgpt-gpt")
    estimate = {
        "account_ref": "acct-codex-1",
        "estimate": {"model": "openai-codex/gpt-5.3-codex", "cost_p80": 0.5},
        "calibration": {"five_hour": 0.01, "weekly": 0.002},
        "windows": {"five_hour": 10.0, "weekly": 5.0},
    }
    epoch, _ = control.claim_task(
        window_id=win.id,
        task_id=task.id,
        owner="o",
        lease_ms=60_000,
    )
    store._conn.execute(
        "UPDATE platform_budget_reservations SET account_ref = ?, binding_ref = ?, "
        "quota_windows_json = ?, quota_state = ?, estimate_json = ? "
        "WHERE task_id = ? AND claim_epoch = ?",
        (
            "acct-codex-1",
            "chatgpt-gpt",
            json.dumps({"five_hour": 10.0, "weekly": 5.0}),
            "OBSERVED",
            json.dumps(estimate),
            task.id,
            epoch,
        ),
    )
    store._conn.commit()
    store.classify_failure(task.id, classification="review_not_independent", detail="review_not_independent")
    control.complete_task_claim(window_id=win.id, task_id=task.id, owner="o", epoch=epoch, result="terminal:FAILED")

    row = store._conn.execute(
        "SELECT state, quota_state, observed_token_units, settlement_json FROM platform_budget_reservations WHERE task_id = ?",
        (task.id,),
    ).fetchone()
    assert (row["state"], row["quota_state"], row["observed_token_units"]) == ("RECONCILED", "ESTIMATED", 0)
    settled = json.loads(row["settlement_json"])
    assert settled["cost_basis"] == "confirmed_zero"
    assert settled["cost_units"] == 0.0
    assert settled["actual_windows"] == {"five_hour": 0.0, "weekly": 0.0}

    # Finalized confirmed-zero reservation must charge 0 headroom in quota_reservation.admission().
    obs_ts = (now + timedelta(minutes=1)).isoformat()
    evidence = {
        "account_ref": "acct-codex-1",
        "source": "magpie",
        "observed_at": obs_ts,
        "windows": [
            {"window": "five_hour", "used_percent": 20.0, "resets_at": (now + timedelta(hours=3)).isoformat()},
            {"window": "weekly", "used_percent": 10.0, "resets_at": (now + timedelta(days=5)).isoformat()},
        ],
    }
    need = {"windows": {"five_hour": {"p80": 68.0}, "weekly": {"p80": 5.0}}}
    outstanding = [{
        "account_ref": "acct-codex-1",
        "state": row["state"],
        "quota_state": row["quota_state"],
        "reconciled_at": now.isoformat(),
        "quota_windows": {"five_hour": 10.0, "weekly": 5.0},
        "actual_windows": settled["actual_windows"],
        "actual_observations": settled["actual_observations"],
    }]
    # With buffer=10 and used=20, 68 + 0 <= 70 fits ONLY if finalized refusal charges 0 instead of reserved 10.
    decision = quota_reservation.admission(evidence, need, outstanding, now=now.timestamp() + 120)
    assert decision["decision"] == "ok"
    store._conn.close()


def test_opencode_identities_enable_magpie_reconciliation_without_manual_events(tmp_path: Path, monkeypatch) -> None:
    import reverse_agent.platform_v1.opencode_executor as oc_mod
    from reverse_agent.platform_v1.opencode_executor import OpenCodeExecutor, RoleContext, _extract_opencode_identities
    from reverse_agent.platform_v1.opencode_server_transport import ServerTransportResult

    events = [
        {"type": "step_start", "sessionID": "ses-oc-live-1", "request_id": "rid-oc-1"},
        {"type": "text", "sessionID": "ses-oc-live-1", "part": {"type": "text", "text": "done"}},
    ]
    assert _extract_opencode_identities(events) == ("ses-oc-live-1", ["rid-oc-1"])

    store = TaskStore(tmp_path / "opencode-id.sqlite3")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    win = _budget_window(autonomy, policy_id="oc-id", max_tokens=100_000, reservation=50_000)

    task = store.create_task(title="oc-reconcile", executor_kind="opencode", binding_ref="magpie-wb")
    epoch, _ = control.claim_task(window_id=win.id, task_id=task.id, owner="o", lease_ms=60_000)

    def _emit_cb(tid: str, ev: dict) -> None:
        store.add_event(
            tid,
            event_type=ev["type"],
            title=ev.get("title", ""),
            description=ev.get("description", ""),
            metadata=ev.get("metadata") or {},
        )

    monkeypatch.setattr(
        oc_mod,
        "run_managed_server_role",
        lambda **_kwargs: ServerTransportResult(
            success=False,
            failure_classification="server_session_error",
            server_version="1.0.0",
            session_digest="session-abcd",
            usage_event_count=1,
            session_id="ses-oc-srv-9",
        ),
    )

    class _StoreProxy:
        def active_usage_budget_snapshot(self, _tid: str) -> dict:
            return {"token_units": 0, "cost_micro_units": 0}

    executor = OpenCodeExecutor(model_id="openai-compatible/test")
    executor._run_server_executor_core(
        task_id=task.id,
        store=_StoreProxy(),
        worktree=tmp_path,
        execution_id=task.execution_id,
        cli_path="opencode",
        is_cmd=False,
        event_callback=_emit_cb,
        role_context=RoleContext(role="developer", task_id=task.id, workspace=tmp_path),
        prompt="hello",
    )

    res = reconcile_task_usage_from_magpie(
        store,
        store.get_task(task.id),
        usage_fetcher=lambda **_: {
            "status": "ok",
            "complete": True,
            "rows": [_magpie_row(rid="rid-srv-1", session="ses-oc-srv-9", cost=0.02, priced=True)],
        },
    )
    assert res["status"] == "reconciled"
    assert res["cost_micro_units"] == 20_000
    control.complete_task_claim(window_id=win.id, task_id=task.id, owner="o", epoch=epoch, result="terminal:FAILED")
    store._conn.close()
