"""The old metric and the new metric, side by side, from one dataset.

The point of this suite is that the numbers must be *comparable but not
blended*: the legacy metric sees only accepted runs, the all-in metrics see every
attempt, and the three bases stay apart.
"""
from __future__ import annotations

import json
import socket
import subprocess

import pytest

from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.cost_report import build_cost_report, main
from reverse_agent.platform_v1.magpie_usage_ingest import parse_usage_csv
from reverse_agent.platform_v1.run_store import TaskStore

# Same column order Magpie prints; kept local so this suite stands alone.
COLUMNS = ("time", "agent", "requested_model", "provider", "host", "model", "served_model",
           "swapped", "effort", "input_tokens", "output_tokens", "cache_write_tokens",
           "cache_read_tokens", "reasoning_tokens", "cost_usd", "duration_ms", "ttft_ms",
           "status", "error", "session", "kind", "provider_key_id", "provider_key_name",
           "provider_account", "route_id", "request_id", "rejected", "session_account")


def _row(**values: str) -> str:
    return ",".join(str(values.get(name, "")) for name in COLUMNS)

T_START = "2026-11-04T09:00:00+00:00"
T_END_OK = "2026-11-04T09:10:00+00:00"
T_END_BAD = "2026-11-04T09:20:00+00:00"


def _seed(store, *, title: str, status: str, created: str, updated: str,
          model: str = "claude-sonnet-5-5", tokens=(1000, 500, 100, 2000, 0)):
    task = store.create_task(title=title, executor_kind="codex", binding_ref="b-binding",
                             repository="o/r")
    store._conn.execute("UPDATE tasks SET status=?, created_at=?, updated_at=? WHERE id=?",
                        (status, created, updated, task.id))
    store._conn.execute(
        "INSERT INTO task_usage_observations (id, task_id, window_id, claim_epoch, execution_id, "
        "role, model_id, provider_id, source_kind, source_id, status, input_units, output_units, "
        "reasoning_units, cache_read_units, cache_write_units, payload_digest, created_at) "
        "VALUES (?, ?, '', 0, 'e', 'executor', ?, 'p', 's', ?, 'OBSERVED', ?, ?, ?, ?, ?, '', '')",
        (f"u-{task.id}", task.id, model, f"src-{task.id}", *tokens))
    store._conn.commit()
    return task.id


def _usage_row(request_id: str, at: str, cost: str, *, account: str = "") -> dict:
    text = ",".join(COLUMNS) + "\n" + _row(
        time=at, agent="codex", provider="openai", served_model="claude-sonnet-5-5",
        cost_usd=cost, status="200", rejected="false", request_id=request_id,
        session_account=account, provider_key_id="fixture-key")
    return parse_usage_csv(text)[0]


def test_report_keeps_legacy_and_all_in_side_by_side():
    store = TaskStore(":memory:")
    ok = _seed(store, title="ok", status="READY_FOR_REVIEW", created=T_START, updated=T_END_OK)
    bad = _seed(store, title="bad", status="FAILED", created=T_END_OK, updated=T_END_BAD)

    rows = [
        _usage_row("r-ok", "2026-11-04T09:05:00+00:00", "0.10"),
        _usage_row("r-bad", "2026-11-04T09:15:00+00:00", "0.40"),
    ]
    report = build_cost_report(store, rows, coverage_window=(1793782800, 1793784000))

    assert report["attribution"]["attributed"] == 2
    assert report["attribution"]["overlap"] == "full"  # both attempts sit inside the usage window
    assert report["window"] == {"attempts": 2, "requests": 2}

    cash = report["all_in"]["cash"]["per_mode"]["single"]
    assert cash["accepted_runs"] == 1 and cash["runs"] == 2
    # 0.50 spent across both attempts, 0.40 of it bought nothing accepted.
    assert cash["total_cost"] == 0.5
    assert cash["cost_per_accepted_all_in"] == 0.5
    assert cash["failed_cost_share"] == 0.8

    legacy = report["legacy"]["per_mode"]["single"]
    # The legacy metric sees only the accepted attempt, so it looks cheaper.
    assert legacy["accepted_runs"] == 1
    assert legacy["cost_per_accepted"] is not None
    assert legacy["cost_per_accepted"] < cash["cost_per_accepted_all_in"]
    assert report["all_in"]["cash"]["metric"].endswith("(cash)")
    assert report["all_in"]["quota"]["per_mode"]["single"]["total_cost"] == 0.0
    assert json.dumps(report)  # JSON-safe end to end


def test_console_does_not_round_a_small_positive_estimate_to_zero(monkeypatch, capsys):
    from reverse_agent.platform_v1 import cost_report

    store = TaskStore(":memory:")
    try:
        _seed(store, title="small", status="READY_FOR_REVIEW", model="gpt-5", tokens=(8, 0, 0, 0, 0),
              created=T_START, updated=T_END_OK)
        report = build_cost_report(store, [])
        assert report["all_in"]["list_price"]["per_mode"]["single"]["cost_per_accepted_all_in"] == 0.00001
        monkeypatch.setattr(cost_report, "run_report", lambda **kwargs: report)
        assert main(["--from-cache"]) == 0
        lines = capsys.readouterr().out.splitlines()
        for basis in ("list_price", "legacy"):
            line, = [text for text in lines if text.split()[:2] == [basis, "single"]]
            assert line.split()[-1] == "0.00001"
        for basis in ("cash", "quota"):
            line, = [text for text in lines if text.split()[:2] == [basis, "single"]]
            assert line.split()[-1] == "n/a"
    finally:
        store._conn.close()


def test_report_refuses_to_invent_magpie_numbers_without_usage():
    store = TaskStore(":memory:")
    _seed(store, title="ok", status="READY_FOR_REVIEW", created=T_START, updated=T_END_OK)
    report = build_cost_report(store, [])

    assert report["attribution"]["attributed"] == 0
    for basis in ("cash", "quota"):
        entry = report["all_in"][basis]["per_mode"]["single"]
        assert entry["cost_per_accepted_all_in"] is None
        assert entry["unpriced_runs"] == entry["runs"]
    # The local estimate still works — that is exactly why it stays as fallback.
    assert report["legacy"]["per_mode"]["single"]["cost_per_accepted"] is not None
    assert report["all_in"]["list_price"]["per_mode"]["single"][
        "cost_per_accepted_all_in"] is not None


def test_report_states_its_caveats_and_provenance():
    store = TaskStore(":memory:")
    report = build_cost_report(store, [])
    caveats = " ".join(report["caveats"])
    assert "list_price is an estimate" in caveats
    assert "subscription run bills 0" in caveats
    assert "carries null, never 0" in caveats
    assert "time-window" in caveats
    assert report["goal_planning_coverage"]["available"] is False


# --- comparison snapshots (the experiment harness) ------------------------------

from reverse_agent.platform_v1.cost_report import (  # noqa: E402
    SNAPSHOT_VERSION, compare_snapshots, snapshot, snapshot_document,
)


def _report_for(store, rows):
    return build_cost_report(store, rows, coverage_window=(1793782800, 1793784000))


def _goal(control, title):
    return control.create_goal(title=title, objective=title, repository="o/r", idempotency_key=title)


def test_planner_only_failure_coverage_retains_attempts_before_task_creation():
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    r31 = _goal(control, "Round 31")
    r32 = _goal(control, "Round 32")
    _goal(control, "Unrelated draft")
    for goal, input_units, output_units, wall_seconds, error in (
        (r31, 86_579, 11_642, 119.17457795143127, "plan_path_scope_requires_functional_execution"),
        (r32, 72_750, 8_777, 89.02173638343811, "artifact_input_not_dependency"),
    ):
        control.record_planning_usage(
            goal.id, goal_revision=goal.revision, executor_kind="codex", binding_ref="p",
            status="FAILED", usage_status="observed_tokens", error=error,
            usage={"input_tokens": input_units, "output_tokens": output_units}, wall_seconds=wall_seconds,
        )

    report = build_cost_report(store, [], limit=2)
    planning = report["goal_planning_coverage"]
    failures = planning["planner_only_failures"]
    assert report["decision_ready"] is False
    assert report["window"]["attempts"] == 0
    assert planning["available"] is True
    assert planning["completed_goals"] == planning["other_goals"] == []
    assert [entry["goal_id"] for entry in failures] == [r32.id, r31.id]
    assert all(entry["goal_status"] == "DRAFT" and not entry["has_task_links"] for entry in failures)
    assert sum(entry["measures"]["input_units"]["total"] for entry in failures) == 159_329
    assert sum(entry["measures"]["output_units"]["total"] for entry in failures) == 20_419
    for entry in failures:
        assert entry["planning_receipts"] == entry["failed_receipts"] == 1
        for field in ("cache_read_units", "cache_write_units", "cost_micro_units"):
            assert entry["measures"][field] == {
                "known_receipts": 0, "unknown_receipts": 1, "total": None, "observed_subtotal": None,
            }
    assert snapshot_document(report, label="planning-failures")["goal_planning_coverage"] == planning
    latest = build_cost_report(store, [], limit=1)["goal_planning_coverage"]
    assert [entry["goal_id"] for entry in latest["planner_only_failures"]] == [r32.id]


def test_completed_goal_planning_coverage_distinguishes_absent_partial_and_zero():
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    complete = _goal(control, "Completed after planning")
    no_receipts = _goal(control, "Completed with no planning receipt")
    pending = _goal(control, "Awaiting planner settlement")
    retry = _goal(control, "Retried planner")
    task_id = _seed(store, title="Implementation", status="READY_FOR_REVIEW", created=T_START, updated=T_END_OK)
    store._conn.execute("UPDATE platform_goals SET status='COMPLETED' WHERE id IN (?, ?)",
                        (complete.id, no_receipts.id))
    store._conn.execute("UPDATE platform_goals SET revision=2 WHERE id=?", (complete.id,))
    store._conn.execute("INSERT INTO platform_goal_task_links VALUES (?, 2, 'T001', ?, '[]', 1)",
                        (complete.id, task_id))
    store._conn.commit()

    for goal, rev, status, usage_status, usage in (
        (complete, 1, "FAILED", "observed_tokens", {"input_tokens": 800, "output_tokens": 100}),
        (complete, 2, "PLANNED", "confirmed_zero", {}),
        (complete, 2, "FAILED", "unknown", None),
        (pending, 1, "RUNNING", "unknown", None),
        (retry, 1, "FAILED", "unknown", None),
        (retry, 1, "PLANNED", "confirmed_zero", {}),
    ):
        control.record_planning_usage(
            goal.id, goal_revision=rev, executor_kind="codex", binding_ref="p",
            status=status, usage_status=usage_status, usage=usage,
        )

    report = build_cost_report(store, [])
    assert report["window"]["attempts"] == 1
    planning = report["goal_planning_coverage"]
    assert planning["planner_only_failures"] == []
    absent, partial = planning["completed_goals"]
    assert absent["goal_id"] == no_receipts.id and absent["planning_receipts"] == 0
    assert absent["measures"]["input_units"]["total"] is None
    assert partial["goal_id"] == complete.id and partial["has_task_links"]
    assert partial["receipt_revisions"] == [1, 2]
    assert partial["planning_receipts"] == 3 and partial["confirmed_zero_receipts"] == 1
    assert partial["measures"]["input_units"] == {
        "known_receipts": 2, "unknown_receipts": 1, "total": None, "observed_subtotal": 800,
    }
    assert partial["measures"]["cost_micro_units"] == {
        "known_receipts": 1, "unknown_receipts": 2, "total": None, "observed_subtotal": 0,
    }
    retried, unsettled = planning["other_goals"]
    assert retried["goal_id"] == retry.id and retried["failed_receipts"] == 1
    assert unsettled["goal_id"] == pending.id and unsettled["unsettled_receipts"] == 1


def test_snapshot_roundtrips_and_compare_writes_nothing(tmp_path):
    store = TaskStore(":memory:")
    _seed(store, title="ok", status="READY_FOR_REVIEW", created=T_START, updated=T_END_OK)
    report = _report_for(store, [_usage_row("r-ok", "2026-11-04T09:05:00+00:00", "0.10")])

    path = tmp_path / "baseline.json"
    document = snapshot(report, label="local-routing", path=path)
    assert document["version"] == SNAPSHOT_VERSION
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["label"] == "local-routing"
    assert on_disk["all_in"]["cash"]["metric"]

    # Comparing must not overwrite the baseline it reads.
    before = path.read_text(encoding="utf-8")
    comparison = compare_snapshots(on_disk, snapshot_document(report, label="candidate"))
    assert path.read_text(encoding="utf-8") == before
    assert comparison["baseline"] == "local-routing"
    assert comparison["candidate"] == "candidate"
    assert any(row["basis"] == "cash" for row in comparison["rows"])
    assert "regression" in comparison["note"]


def test_compare_reports_the_direction_and_keeps_accepted_runs_in_view(tmp_path):
    store = TaskStore(":memory:")
    _seed(store, title="ok", status="READY_FOR_REVIEW", created=T_START, updated=T_END_OK)
    cheap = snapshot_document(_report_for(store, [
        _usage_row("r1", "2026-11-04T09:05:00+00:00", "0.10")]), label="cheap")
    pricey = snapshot_document(_report_for(store, [
        _usage_row("r1", "2026-11-04T09:05:00+00:00", "0.30")]), label="pricey")

    comparison = compare_snapshots(cheap, pricey)
    cash = next(row for row in comparison["rows"] if row["basis"] == "cash"
                and row["section"] == "all_in" and row["mode"] == "single")
    assert cash["before"] == 0.1 and cash["after"] == 0.3
    assert cash["delta"] == 0.2 and cash["relative"] == 2.0
    assert cash["before_accepted"] == 1 and cash["after_accepted"] == 1

    reversed_direction = compare_snapshots(pricey, cheap)
    cash_back = next(row for row in reversed_direction["rows"] if row["basis"] == "cash"
                     and row["section"] == "all_in" and row["mode"] == "single")
    assert all(row["before"] is not None or row["after"] is not None
               for row in reversed_direction["rows"])
    assert cash_back["delta"] == -0.2


def test_compare_refuses_incomparable_versions():
    import pytest as _pytest

    with _pytest.raises(ValueError):
        compare_snapshots({"version": SNAPSHOT_VERSION + 1, "all_in": {}},
                          {"version": SNAPSHOT_VERSION, "all_in": {}})


# --- doctor: can the experiment run at all? -------------------------------------

from reverse_agent.platform_v1.cost_report import doctor_report  # noqa: E402


def _doctor(**overrides):
    base = dict(exe_configured=True, magpie_status="available",
                rows=[{"request_id": "r1"}],
                attempts=[{"task_id": "t1", "agent_session_id": "sess-1"}],
                correlated={"summary": {"overlap": "full", "overlap_attempts": 1,
                                        "attributed": 1, "ambiguity_rate": 0.0,
                                        "coverage_complete": True}})
    base.update(overrides)
    return doctor_report(**base)


def test_doctor_is_ready_when_every_input_exists():
    report = _doctor()
    assert report["ready"] is True and report["blockers"] == []
    assert report["next"].startswith("run the comparison")
    assert all(check["ok"] for check in report["checks"].values())


def test_doctor_names_every_missing_input_instead_of_failing_vaguely():
    report = _doctor(exe_configured=False, magpie_status=None, rows=[],
                     attempts=[{"task_id": "t1", "agent_session_id": None}],
                     correlated={"summary": {"overlap": "none", "overlap_attempts": 0,
                                             "attributed": 0, "ambiguity_rate": None}})
    assert report["ready"] is False
    assert set(report["blockers"]) == {
        "magpie_cli_configured", "magpie_reachable", "usage_rows",
        "tasks_with_session_id", "windows_overlap", "complete_cost_evidence"}
    assert "no request was attributed to a task" in report["warnings"]
    assert "re-run --doctor" in report["next"]


def test_doctor_warns_when_attribution_is_mostly_a_time_guess():
    report = _doctor(correlated={"summary": {"overlap": "partial", "overlap_attempts": 3,
                                             "attributed": 4, "ambiguity_rate": 0.5}})
    assert report["ready"] is False  # partial evidence cannot authorize cost decisions
    assert any("ambiguity_rate=0.5" in warning for warning in report["warnings"])


def test_doctor_reports_conflicting_sessions_without_requesting_another_run():
    report = _doctor(correlated={"summary": {"overlap": "full", "overlap_attempts": 1,
                                              "attributed": 1, "unattributed": 2,
                                              "session_mismatches": 2, "coverage_complete": True}})
    assert not report["ready"]
    assert any("2 requests excluded" in warning for warning in report["warnings"])
    assert "existing records" in report["next"]


def test_doctor_reports_the_new_run_requirement_in_plain_language():
    report = _doctor(attempts=[{"task_id": "t1", "agent_session_id": None}] * 3)
    detail = report["checks"]["tasks_with_session_id"]["detail"]
    assert detail.startswith("0/3")
    assert "only runs after the join-key change" in detail


_RECEIPTS = "id,round,status,error,wall_ms,input_units,output_units,cost_micro_units\n"


def test_local_brief_counts_receipts_without_invoking_an_agent_or_overwriting(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("a local tabulation must not start a subprocess or use the network")

    monkeypatch.setattr(socket.socket, "connect", unexpected)
    monkeypatch.setattr(subprocess, "Popen", unexpected)
    source = tmp_path / "attempts.csv"
    source.write_text(_RECEIPTS + "7,8,FAILED,quota_exhausted,401,20,,5\n"
                      "8,8,FAILED,quota_exhausted,703,,0,8\n9,9,PLANNED,,62,0,15,5\n"
                      "10,10,RUNNING,,,,,0\n", encoding="utf-8-sig")
    args = ["planning-brief", "--csv", str(source)]
    assert main(args) == 0
    data, brief = tmp_path / "summary.json", tmp_path / "summary.md"
    assert json.loads(data.read_text(encoding="utf8")) == {
        "rounds": 3, "attempts": 4, "planned": 1, "failed": 2, "unsettled": 1, "missing_usage": 3,
        "observed_failed_input": 20, "observed_failed_output": 0, "failed_ms": 1104,
        "top_error": "quota_exhausted", "top_error_count": 2, "top_error_ms": 1104, "cash": "UNKNOWN"}
    text = brief.read_text(encoding="utf8")
    assert "第 8 至 10 轮" in text and "额度恢复" in text and "UNKNOWN" in text
    before = [p.stat().st_mtime_ns for p in (data, brief)]
    assert main(args) == 0 and before == [p.stat().st_mtime_ns for p in (data, brief)]
    data.unlink()
    brief.write_text("user edit", encoding="utf8")
    with pytest.raises(SystemExit):
        main(args)
    assert not data.exists() and brief.read_text(encoding="utf8") == "user edit"


def test_planning_brief_reads_only_the_requested_campaign_once(tmp_path):
    db = tmp_path / "tasks.sqlite3"
    store = TaskStore(str(db))
    control = PlatformControlStore(store)
    for i, name in enumerate(("other", "example", "example"), 1):
        goal = _goal(control, f"item {i}")
        scope = (goal.id, name, i, "o/r")
        store._conn.execute("INSERT INTO platform_research_goal_sources VALUES(?,?,?,?,?)", (*scope, "a" * 40))
        store._conn.execute("INSERT INTO platform_research_goal_dispatch_scopes VALUES(?,?,?,?)", scope)
        control.record_planning_usage(goal.id, goal_revision=1, executor_kind="opencode", binding_ref="p",
            status="FAILED", usage_status="unknown", usage=None, wall_seconds=0.0357,
            error="artifact_input_requires_functional_checks")
    store._conn.close()
    before = db.read_bytes()
    args = ["planning-brief", "--db", str(db), "--repository", "o/r", "--campaign", "example",
            "--rounds", "1", "2", "--out", str(tmp_path)]
    assert main(args) == 0 and db.read_bytes() == before
    data = json.loads((tmp_path / "summary.json").read_text(encoding="utf8"))
    assert data["attempts"] == data["failed"] == data["missing_usage"] == 1
    assert data["top_error_ms"] == 36 and data["observed_failed_input"] is None
    assert "两端" in (tmp_path / "summary.md").read_text(encoding="utf8")


@pytest.mark.parametrize("body", ["", "1,1,FAILED,x,5,0,0,\n1,1,FAILED,x,5,0,0,", "2,1,PLANNED,,1,2",
                                  "1,1,FAILED,x,5," + "9" * 400 + ",0,",
                                  "2,1,FAILED,raw text,1,2,,", "2,1,RUNNING,,-20,1,1,"])
def test_bad_planning_input_never_creates_a_report(tmp_path, body):
    source = tmp_path / "receipts.csv"
    source.write_text(_RECEIPTS + body, encoding="utf8")
    with pytest.raises(SystemExit):
        main(["planning-brief", "--csv", str(source)])
    assert list(tmp_path.iterdir()) == [source]


def test_planning_brief_tied_reasons_are_independent_of_csv_order(tmp_path):
    rows = [
        "2,44,FAILED,quota_exhausted,400,,,",
        "10,44,FAILED,artifact_input_requires_functional_checks,200,22,10,",
        "14,45,PLANNED,,100,0,0,",
    ]
    source = tmp_path / "receipts.csv"
    args = ["planning-brief", "--csv", str(source)]
    source.write_text(_RECEIPTS + "\n".join(rows) + "\n", encoding="utf8")
    assert main(args) == 0
    data_file, brief_file = tmp_path / "summary.json", tmp_path / "summary.md"
    data = json.loads(data_file.read_text(encoding="utf8"))
    assert (data["top_error"], data["top_error_ms"], data["failed_ms"]) == ("quota_exhausted", 400, 600)
    assert data["cash"] == "UNKNOWN"
    brief = brief_file.read_text(encoding="utf8")
    assert "并列最多的失败原因：`quota_exhausted`、`artifact_input_requires_functional_checks`，各 1 次" in brief
    assert "先分别核对并列原因" in brief
    assert "先暂停同一账户" not in brief
    before = [p.stat().st_mtime_ns for p in (data_file, brief_file)]
    source.write_text(_RECEIPTS + "\n".join(reversed(rows)) + "\n", encoding="utf8")
    assert main(args) == 0
    assert before == [p.stat().st_mtime_ns for p in (data_file, brief_file)]
