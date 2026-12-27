"""Regression tests for the production dispatch seams (flag-gated, zero-risk-off).

These verify that the multi-account brain is wired into the dispatch path
(goal_service orchestration-mode decision and functional_validation outcome
recording) WITHOUT changing behaviour when ``REVERSE_AGENT_MULTI_ACCOUNT_ENABLED``
is off, and only overriding the legacy default with *measured* evidence.
"""
import json
import os
from unittest import mock

import pytest

import reverse_agent.platform_v1.functional_validation as functional_validation_module
import reverse_agent.platform_v1.goal_service as goal_service_module
from reverse_agent.platform_v1.goal_service import _resolve_orchestration_mode
from reverse_agent.platform_v1.multi_account import dispatch as ma_dispatch
from reverse_agent.platform_v1.multi_account.status import (
    AccountHealth, AccountStatus, WindowStatus,
)

_FLAG = "REVERSE_AGENT_MULTI_ACCOUNT_ENABLED"


def _status(account_ref, health, *, windows=None):
    return AccountStatus(
        account_ref=account_ref, health=health, windows=windows or [],
        raw={"account_ref": account_ref})


# --- Seam C: goal_service guard integration (extracted helper) ----------------
class _FakeGS:
    def __init__(self, provider=None, resolver=None):
        self.account_status_provider = provider
        self.binding_account_resolver = resolver


def _exhausted_provider():
    return [_status("acc-bad", AccountHealth.EXHAUSTED)]


def _healthy_provider():
    return [_status("acc-ok", AccountHealth.HEALTHY)]


def _resolver(binding_ref):
    return "acc-bad" if binding_ref == "b-bad" else ("acc-ok" if binding_ref == "b-ok" else None)


def test_reroute_guard_skip_off_when_flag_unset(monkeypatch):
    monkeypatch.delenv(_FLAG, raising=False)
    gs = _FakeGS(provider=_exhausted_provider, resolver=_resolver)
    assert _resolve_orchestration_mode  # noqa: B018 - import sanity
    assert goal_service_module._reroute_guard_skip(gs, {"binding_ref": "b-bad"}) == (False, None)


def test_reroute_guard_skip_requires_providers(monkeypatch):
    monkeypatch.setenv(_FLAG, "1")
    assert goal_service_module._reroute_guard_skip(_FakeGS(provider=None, resolver=_resolver),
                                                  {"binding_ref": "b-bad"}) == (False, None)
    assert goal_service_module._reroute_guard_skip(_FakeGS(provider=_exhausted_provider, resolver=None),
                                                  {"binding_ref": "b-bad"}) == (False, None)


def test_reroute_guard_skip_exhausted_candidate(monkeypatch):
    monkeypatch.setenv(_FLAG, "1")
    gs = _FakeGS(provider=_exhausted_provider, resolver=_resolver)
    assert goal_service_module._reroute_guard_skip(gs, {"binding_ref": "b-bad"}) == (True, "acc-bad")


def test_reroute_guard_skip_healthy_candidate(monkeypatch):
    monkeypatch.setenv(_FLAG, "1")
    gs = _FakeGS(provider=_healthy_provider, resolver=_resolver)
    assert goal_service_module._reroute_guard_skip(gs, {"binding_ref": "b-ok"}) == (False, "acc-ok")


def test_reroute_guard_skip_unmappable_binding(monkeypatch):
    monkeypatch.setenv(_FLAG, "1")
    gs = _FakeGS(provider=_exhausted_provider, resolver=_resolver)
    # "b-unknown" resolves to None -> must not skip (legacy reroute proceeds).
    assert goal_service_module._reroute_guard_skip(gs, {"binding_ref": "b-unknown"}) == (False, None)


def test_reroute_guard_skip_provider_failure_is_safe(monkeypatch):
    monkeypatch.setenv(_FLAG, "1")

    def boom():
        raise RuntimeError("perception down")

    gs = _FakeGS(provider=boom, resolver=_resolver)
    assert goal_service_module._reroute_guard_skip(gs, {"binding_ref": "b-bad"}) == (False, None)


# --- Seam C: account-aware reroute guard -------------------------------------
def test_reroute_guard_skips_exhausted_and_abnormal():
    statuses = [_status("acc-a", AccountHealth.EXHAUSTED), _status("acc-b", AccountHealth.ABNORMAL)]
    assert ma_dispatch.reroute_guard(statuses, "acc-a")["skip"] is True
    assert ma_dispatch.reroute_guard(statuses, "acc-b")["skip"] is True


def test_reroute_guard_allows_healthy_degraded_stale_unknown():
    statuses = [
        _status("h", AccountHealth.HEALTHY),
        _status("d", AccountHealth.DEGRADED),
        _status("s", AccountHealth.STALE),
        _status("u", AccountHealth.UNKNOWN),
    ]
    for ref in ("h", "d", "s", "u"):
        assert ma_dispatch.reroute_guard(statuses, ref)["skip"] is False


def test_reroute_guard_allows_unknown_account():
    assert ma_dispatch.reroute_guard([_status("x", AccountHealth.HEALTHY)], "other")["skip"] is False
    assert ma_dispatch.reroute_guard([], "x")["skip"] is False


def test_reroute_guard_never_raises():
    # A non-iterable / malformed input must degrade to "do not block reroute".
    assert ma_dispatch.reroute_guard(None, "x")["skip"] is False
    assert ma_dispatch.reroute_guard("not-a-list", "x")["skip"] is False



# --- Seam A: goal-level orchestration mode ------------------------------------
def test_resolve_mode_default_without_flag(monkeypatch):
    monkeypatch.delenv(_FLAG, raising=False)
    assert _resolve_orchestration_mode({}) == "sequential_team"


def test_resolve_mode_explicit_pin_always_wins(monkeypatch):
    monkeypatch.setenv(_FLAG, "1")
    assert _resolve_orchestration_mode({"orchestration_mode": "agent_team"}) == "agent_team"
    assert _resolve_orchestration_mode({"orchestration_mode": "single"}) == "single"


def test_resolve_mode_never_maps_break_even_onto_routing(monkeypatch):
    # "single" routing would put the review on the author's binding; the
    # economic recommendation must not flip it, even with measured evidence.
    monkeypatch.setenv(_FLAG, "1")
    with mock.patch.object(ma_dispatch, "recommend_orchestration_mode",
                           return_value={"mode": "single", "reason": "measured_break_even"}) as rec:
        assert _resolve_orchestration_mode({}) == "sequential_team"
        assert _resolve_orchestration_mode({"size_estimate": {"task_count": 1}}) == "sequential_team"
    rec.assert_not_called()


# --- Seam B: functional-validation outcome recording -------------------------
def _write_passing_junit(path):
    path.write_text(
        '<?xml version="1.0"?><testsuite name="x" tests="1" failures="0">'
        '<testcase classname="C" name="t"/></testsuite>', encoding="utf-8")


def test_test_report_never_writes_modeless_break_even_rows(monkeypatch, tmp_path):
    monkeypatch.setenv(_FLAG, "1")
    with mock.patch.object(ma_dispatch, "record_goal_outcome") as record:
        report = tmp_path / "r.xml"
        _write_passing_junit(report)
        result = functional_validation_module._test_report("junit", report, b"")
    assert result["accepted"] is True
    record.assert_not_called()


def _goal_with_links(tmp_path, plan, statuses):
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.run_store import TaskStore
    store = TaskStore(str(tmp_path / "goals.db"))
    control = PlatformControlStore(store)
    goal = control.create_goal(title="G", objective="Ship one fix", repository="o/r",
                               idempotency_key="g-1", orchestration_mode="agent_team", executor_kind="codex")
    store._conn.execute("UPDATE platform_goals SET tasks_json = ? WHERE id = ?", (json.dumps(plan), goal.id))
    for seq, (plan_task, status) in enumerate(zip(plan, statuses), start=1):
        task = store.create_task(title=plan_task["id"], repository="o/r")
        store._conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task.id))
        store._conn.execute(
            "INSERT INTO platform_goal_task_links (goal_id, goal_revision, plan_task_id, task_id, dependencies_json, seq) "
            "VALUES (?, ?, ?, ?, '[]', ?)", (goal.id, goal.revision, plan_task["id"], task.id, seq))
    store._conn.commit()
    return store, control, goal


_IMPLEMENT = {"id": "implement", "kind": "code"}
_REVIEW = {"id": "review", "kind": "review", "agent_role": "reviewer"}


def test_single_implementation_with_independent_review_records_single(monkeypatch, tmp_path):
    import reverse_agent.platform_v1.control_store as control_store_module
    monkeypatch.setenv(_FLAG, "1")
    store, control, goal = _goal_with_links(tmp_path, [_IMPLEMENT, _REVIEW], ["READY_FOR_REVIEW"] * 2)
    recorded = []
    monkeypatch.setattr(control_store_module, "task_feedback_metrics",
                        lambda ts, tid: {"cost_units": 0.5, "wall_seconds": 10.0})
    monkeypatch.setattr(ma_dispatch, "record_goal_outcome",
                        lambda outcome, *, store_path=None: recorded.append(dict(outcome)) or {})
    assert control.refresh_goal_status(goal.id).status == "COMPLETED"
    # Without verified functional evidence, COMPLETED is not accepted.
    assert recorded == [{"outcome_id": f"goal:{goal.id}:r{goal.revision}", "mode": "single",
                         "accepted": False, "cost_units": 1.0, "task_count": 1, "wall_seconds": 20.0}]
    store._conn.close()


def test_completed_goal_with_verified_functional_evidence_records_accepted(monkeypatch, tmp_path):
    import reverse_agent.platform_v1.control_store as control_store_module
    monkeypatch.setenv(_FLAG, "1")
    store, control, goal = _goal_with_links(tmp_path, [_IMPLEMENT, _REVIEW], ["READY_FOR_REVIEW"] * 2)
    recorded = []
    monkeypatch.setattr(control_store_module, "task_feedback_metrics",
                        lambda ts, tid: {"cost_units": 0.5, "wall_seconds": 10.0})
    monkeypatch.setattr(functional_validation_module, "functional_evidence",
                        lambda task: {"status": "VERIFIED", "verified": True})
    monkeypatch.setattr(ma_dispatch, "record_goal_outcome",
                        lambda outcome, *, store_path=None: recorded.append(dict(outcome)) or {})
    assert control.refresh_goal_status(goal.id).status == "COMPLETED"
    assert recorded == [{"outcome_id": f"goal:{goal.id}:r{goal.revision}", "mode": "single",
                         "accepted": True, "cost_units": 1.0, "task_count": 1, "wall_seconds": 20.0}]
    store._conn.close()


def test_unpriced_attempt_keeps_goal_cost_unknown(monkeypatch, tmp_path):
    import reverse_agent.platform_v1.control_store as control_store_module
    monkeypatch.setenv(_FLAG, "1")
    plan = [_IMPLEMENT, {"id": "docs", "kind": "code"}]
    store, control, goal = _goal_with_links(tmp_path, plan, ["READY_FOR_REVIEW", "FAILED"])
    costs = iter([0.5, None])
    recorded = []
    monkeypatch.setattr(control_store_module, "task_feedback_metrics",
                        lambda ts, tid: {"cost_units": next(costs), "wall_seconds": None})
    monkeypatch.setattr(ma_dispatch, "record_goal_outcome",
                        lambda outcome, *, store_path=None: recorded.append(dict(outcome)) or {})
    assert control.refresh_goal_status(goal.id).status == "BLOCKED"
    assert recorded[0]["mode"] == "agent_team" and recorded[0]["task_count"] == 2
    assert recorded[0]["accepted"] is False and recorded[0]["cost_units"] is None
    store._conn.close()
