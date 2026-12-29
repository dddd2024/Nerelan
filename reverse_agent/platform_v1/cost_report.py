"""Side-by-side cost report: old metric, new metric, three cost bases.

The Owner decision of 2026-11-04 keeps the decision target on the old
accepted-run metric until a controlled comparison and an independent review;
this module builds that comparison instead of changing any decision.

It joins three independent sources and never blends them:

* **list price** — ``usage_ledger.task_feedback_metrics`` (local estimate, always
  available, priced from the models.dev snapshot);
* **cash** — Magpie's per-request ``cost_usd`` for pay-as-you-go traffic;
* **quota** — Magpie's per-request ``cost_usd`` for subscription traffic, i.e.
  the opportunity value of consumed allowance.

Requests are attached to task attempts by the conservative
:func:`magpie_usage_ingest.correlate_usage` rules; an attempt that could not be
fully attributed carries ``None`` for the Magpie bases, so a comparison can
exclude it rather than treating invisible spend as free.

No dispatch or model calls. The planning-brief command reads a receipt CSV
or an existing campaign database and writes two local files without a Goal.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import sqlite3
import sys
import time
from collections import Counter
from contextlib import closing
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from sqlite3 import Row
from typing import Any, Mapping, Optional

from .magpie_usage_ingest import (
    attempts_from_store, correlate_usage, economics_runs, ingest_window, read_cache, read_usage_window,
)
from .orchestration_selector import (
    COST_BASIS_FIELDS, all_in_economics, cost_per_accepted_change,
)


def _list_price_runs(store: Any, attempts: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Legacy-shaped runs priced from the local estimate.

    Kept separate from the Magpie-based runs on purpose: this is the number the
    current decision uses, and mixing it with measured cash would make the
    comparison meaningless.
    """
    from .usage_ledger import task_feedback_metrics

    runs = []
    for attempt in attempts:
        metrics = task_feedback_metrics(store, str(attempt["task_id"]))
        runs.append({
            "mode": attempt.get("mode") or "single",
            "accepted": bool(attempt.get("accepted")),
            "cost_units": metrics.get("cost_units"),
            "task_count": 1,
            "tokens": {},
            "wall_seconds": metrics.get("wall_seconds"),
            "size_band": "unbanded",
            "task_id": attempt["task_id"],
        })
    return runs


_PLANNING_MEASURES = (
    "input_units", "output_units", "cache_read_units", "cache_write_units",
    "reasoning_units", "cost_micro_units", "wall_seconds",
)


def _planning_measure(receipts: list[Row], field: str) -> dict[str, Any]:
    values = [value for row in receipts
              if type(value := row[field]) in (int, float) and value >= 0 and math.isfinite(value)]
    subtotal = sum(values) if values else None
    return {
        "observed_subtotal": subtotal,
        "known_receipts": len(values),
        "unknown_receipts": len(receipts) - len(values),
        "total": subtotal if len(values) == len(receipts) else None,
    }


def _goal_planning_coverage(store: Any, *, limit: int) -> dict[str, Any]:
    """Read planning separately from execution attribution and policy feedback."""
    goal_limit = max(0, limit)
    coverage: dict[str, Any] = {
        "source": "task_store_goal_planning_receipts",
        "scope": "most_recent_created_goals_with_planning_receipts_or_completed_status",
        "goal_limit": goal_limit,
        "completed_goals": [],
        "planner_only_failures": [],
        "other_goals": [],
        "notes": [
            "Completion is the host Goal status. Independent acceptance and whole-workflow cost are not measured here.",
            "Planner-only failure means the latest receipt failed for the current revision and there are no task links.",
            "Planning totals cover persisted receipts across revisions. Missing receipts or measurements are unknown.",
            "Planning cost_micro_units are the stored counter. Cash, subscription quota and list-price costs are not inferred.",
        ],
    }
    with store._lock:
        tables = store._conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('platform_goals', 'platform_goal_planning_usage', 'platform_goal_task_links')"
        ).fetchone()[0]
        coverage["available"] = tables == 3
        if not coverage["available"]:
            return coverage
        rows = store._conn.execute(
            """
            WITH recent_goals AS (
                SELECT g.rowid AS goal_order, g.id AS goal_id, g.revision, g.status AS goal_status,
                       EXISTS (SELECT 1 FROM platform_goal_task_links l WHERE l.goal_id = g.id) AS has_task_links
                FROM platform_goals g
                WHERE g.status = 'COMPLETED'
                   OR EXISTS (SELECT 1 FROM platform_goal_planning_usage p WHERE p.goal_id = g.id)
                ORDER BY g.rowid DESC
                LIMIT ?
            )
            SELECT g.*, p.id AS receipt_id, p.goal_revision AS receipt_revision,
                   p.status AS receipt_status, p.usage_status, p.input_units, p.output_units,
                   p.cache_read_units, p.cache_write_units, p.reasoning_units, p.cost_micro_units, p.wall_seconds
            FROM recent_goals g
            LEFT JOIN platform_goal_planning_usage p ON p.goal_id = g.goal_id
            ORDER BY g.goal_order DESC, p.id
            """,
            (goal_limit,),
        ).fetchall()
    for goal_id, group in groupby(rows, key=lambda row: row["goal_id"]):
        goal_rows = list(group)
        goal = goal_rows[0]
        receipts = [row for row in goal_rows if row["receipt_id"] is not None]
        latest = receipts[-1] if receipts else None
        entry = {
            "goal_id": goal_id,
            "goal_revision": goal["revision"],
            "goal_status": goal["goal_status"],
            "has_task_links": bool(goal["has_task_links"]),
            "planning_receipts": len(receipts),
            "failed_receipts": sum(row["receipt_status"] == "FAILED" for row in receipts),
            "unsettled_receipts": sum(row["receipt_status"] == "RUNNING" for row in receipts),
            "confirmed_zero_receipts": sum(row["usage_status"] == "confirmed_zero" for row in receipts),
            "receipt_revisions": sorted({row["receipt_revision"] for row in receipts}),
            "measures": {field: _planning_measure(receipts, field) for field in _PLANNING_MEASURES},
        }
        if goal["goal_status"] == "COMPLETED":
            cohort = "completed_goals"
        elif (latest is not None and latest["receipt_revision"] == goal["revision"]
              and latest["receipt_status"] == "FAILED" and not goal["has_task_links"]):
            cohort = "planner_only_failures"
        else:
            cohort = "other_goals"
        coverage[cohort].append(entry)
    return coverage


def build_cost_report(store: Any, rows: list[Mapping[str, Any]], *,
                      limit: int = 200,
                      coverage_window: Optional[tuple[float, float]] = None) -> dict[str, Any]:
    """Everything needed to compare the old and the new metric honestly."""
    attempts = attempts_from_store(store, limit=limit)
    correlated = correlate_usage(rows, attempts, coverage_window=coverage_window)
    measured = economics_runs(correlated, strict=True)
    listed = _list_price_runs(store, attempts)
    legacy = cost_per_accepted_change(listed)

    return {
        "generated_at": time.time(),
        "decision_ready": False,
        "acceptance_basis": "task_execution_status_not_independent_review",
        "window": {"attempts": len(attempts), "requests": len(rows)},
        "attribution": correlated["summary"],
        "goal_planning_coverage": _goal_planning_coverage(store, limit=limit),
        "legacy": {
            "metric": "cost_per_accepted (accepted runs only)",
            "per_mode": legacy,
            "note": "The metric the selector uses today. Its numerator excludes "
                    "failed attempts, so it flatters flaky strategies.",
        },
        "all_in": {
            basis: {
                "metric": f"cost_per_accepted_all_in ({basis})",
                "per_mode": all_in_economics(listed if basis == "list_price" else measured,
                                             basis=basis),
            }
            for basis in sorted(COST_BASIS_FIELDS)
        },
        "caveats": [
            "accepted_runs here means task execution readiness, not independent product acceptance; do not promote policies from this report.",
            "list_price is an estimate from the published price list, not a bill.",
            "cash counts pay-as-you-go requests only; a subscription run bills 0 there.",
            "quota is the opportunity value of consumed allowance, priced by Magpie.",
            "An attempt with unattributed or unpriced requests carries null, never 0.",
            "Without verified export coverage, cash/quota all-in metrics remain unknown; matched rows are lower bounds.",
            "Attribution prefers session identity. A time-window and executor match cannot override a conflicting session.",
        ],
    }


def run_report(*, last: str = "6h", cache_path: Optional[Path] = None,
               from_cache: bool = False, limit: int = 200) -> dict[str, Any]:
    """Refresh (or reuse) Magpie usage, then build the report against the live store."""
    from .trusted_host import _make_task_store

    refresh = {"available": True, "reason": None, "added": 0}
    if from_cache:
        rows = read_cache(cache_path)
    else:
        refresh, rows = ingest_window(last=last, cache_path=cache_path)
    report = build_cost_report(_make_task_store(None), rows, limit=limit)
    report["ingest"] = {"available": refresh.get("available"), "reason": refresh.get("reason"),
                        "added": refresh.get("added"), "source": "cache" if from_cache else "cli"}
    return report


SNAPSHOT_VERSION = 2


def snapshot_document(report: Mapping[str, Any], *, label: str) -> dict[str, Any]:
    """The frozen, self-describing form of one report (no I/O)."""
    return {
        "version": SNAPSHOT_VERSION,
        "label": str(label),
        "generated_at": report.get("generated_at"),
        "window": dict(report.get("window") or {}),
        "attribution": dict(report.get("attribution") or {}),
        "goal_planning_coverage": report.get("goal_planning_coverage"),
        "legacy": report.get("legacy"),
        "all_in": report.get("all_in"),
        "caveats": list(report.get("caveats") or []),
    }


def snapshot(report: Mapping[str, Any], *, label: str, path: Path) -> dict[str, Any]:
    """Persist one labelled report so two later runs can be compared.

    A snapshot exists because the comparison experiment needs a *frozen* pair of
    measurements: recomputing later against a changed task history would compare
    two moving targets.
    """
    document = snapshot_document(report, label=label)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    return document


def compare_snapshots(baseline: Mapping[str, Any], candidate: Mapping[str, Any]) -> dict[str, Any]:
    """Per-basis deltas between two snapshots of the same schema.

    Refuses to compare across schema versions: a silently reinterpreted field
    would make the "improvement" meaningless.
    """
    left, right = int(baseline.get("version") or 0), int(candidate.get("version") or 0)
    if left != right or left != SNAPSHOT_VERSION:
        raise ValueError(f"incomparable snapshots: {left} vs {right} (expected {SNAPSHOT_VERSION})")

    def _number(value: Any) -> Optional[float]:
        return float(value) if isinstance(value, (int, float)) else None

    rows = []
    for section in ("legacy",):
        for mode, entry in ((baseline.get(section) or {}).get("per_mode") or {}).items():
            after = ((candidate.get(section) or {}).get("per_mode") or {}).get(mode, {})
            rows.append(_delta_row(section, "list_price", mode, entry, after,
                                   _number(entry.get("cost_per_accepted")),
                                   _number(after.get("cost_per_accepted"))))
    for basis, block in (baseline.get("all_in") or {}).items():
        for mode, entry in (block.get("per_mode") or {}).items():
            after = ((candidate.get("all_in") or {}).get(basis) or {}).get("per_mode", {}).get(mode, {})
            rows.append(_delta_row("all_in", basis, mode, entry, after,
                                   _number(entry.get("cost_per_accepted_all_in")),
                                   _number(after.get("cost_per_accepted_all_in"))))
    # A mode with no data on either side stays out: an all-null row is noise,
    # not a comparison.
    rows = [row for row in rows if not (row["before"] is None and row["after"] is None)]
    return {
        "baseline": baseline.get("label"),
        "candidate": candidate.get("label"),
        "rows": rows,
        "attribution": {
            "baseline": baseline.get("attribution"),
            "candidate": candidate.get("attribution"),
        },
        "note": "A cheaper number with fewer accepted results is a regression, "
                "never a saving: read accepted_runs beside every delta.",
    }


def _delta_row(section: str, basis: str, mode: str, before: Mapping[str, Any],
               after: Mapping[str, Any], before_value: Optional[float],
               after_value: Optional[float]) -> dict[str, Any]:
    delta = None if before_value is None or after_value is None else round(after_value - before_value, 6)
    relative = (round(delta / before_value, 4)
                if delta is not None and before_value else None)
    return {
        "section": section, "basis": basis, "mode": mode,
        "before": before_value, "after": after_value,
        "delta": delta, "relative": relative,
        "before_runs": before.get("runs"), "after_runs": after.get("runs"),
        "before_accepted": before.get("accepted_runs"), "after_accepted": after.get("accepted_runs"),
    }


def doctor_report(*, exe_configured: bool, magpie_status: Optional[str],
                  rows: list[Mapping[str, Any]], attempts: list[Mapping[str, Any]],
                  correlated: Mapping[str, Any]) -> dict[str, Any]:
    """Can the comparison experiment actually run right now?

    Pure: every input is already measured. The point is to say *why not* in
    operator language, because the usual failure is not an error — it is a
    silently empty dataset that would produce a beautiful `n/a` report.
    """
    summary = correlated.get("summary") or {}
    with_session = sum(1 for attempt in attempts if attempt.get("agent_session_id"))
    checks: dict[str, dict[str, Any]] = {
        "magpie_cli_configured": {
            "ok": bool(exe_configured),
            "detail": "REVERSE_AGENT_MAGPIE_EXE points at a real file" if exe_configured
                      else "set REVERSE_AGENT_MAGPIE_EXE to read real cost",
        },
        "magpie_reachable": {
            "ok": magpie_status == "available",
            "detail": f"magpie status={magpie_status or 'unknown'}",
        },
        "usage_rows": {
            "ok": bool(rows),
            "detail": f"{len(rows)} requests in the window",
        },
        "tasks_with_session_id": {
            "ok": with_session > 0,
            "detail": f"{with_session}/{len(attempts)} attempts carry agent_session_id "
                      "(only runs after the join-key change have one)",
        },
        "windows_overlap": {
            "ok": summary.get("overlap") in {"full", "partial"},
            "detail": f"overlap={summary.get('overlap')} "
                      f"({summary.get('overlap_attempts', 0)} attempts in the usage window)",
        },
        "complete_cost_evidence": {
            "ok": bool(summary.get("coverage_complete"))
                  and summary.get("attributed", 0) > 0
                  and not summary.get("ambiguous") and not summary.get("unattributed"),
            "detail": "requires verified export coverage and no unresolved request attribution",
        },
    }
    blockers = [name for name, check in checks.items() if not check["ok"]]
    ambiguity = summary.get("ambiguity_rate")
    warnings = []
    if isinstance(ambiguity, (int, float)) and ambiguity > 0.2:
        warnings.append(f"ambiguity_rate={ambiguity}: attribution is mostly by time window")
    if summary.get("attributed") == 0:
        warnings.append("no request was attributed to a task")
    mismatches = summary.get("session_mismatches", 0)
    if mismatches:
        warnings.append(f"{mismatches} requests excluded because the task and request sessions differ")
        next_step = "check session identities and export coverage in the existing records, then re-run --doctor"
    elif blockers:
        next_step = "produce at least one run with a session id and overlapping usage, then re-run --doctor"
    else:
        next_step = "run the comparison: --save baseline.json before switching strategy"
    return {
        "ready": not blockers,
        "checks": checks,
        "blockers": blockers,
        "warnings": warnings,
        "next": next_step,
    }


def run_doctor(*, last: str = "6h", limit: int = 200) -> dict[str, Any]:
    """Measure the four inputs the report needs, then explain what is missing."""
    from .magpie_usage_ingest import (
        attempts_from_store, correlate_usage, magpie_executable, read_usage,
    )
    from .trusted_host import _make_task_store

    exe = magpie_executable()
    status: Optional[str] = None
    if exe is not None:
        try:
            from ..model_access.magpie import fetch_magpie_snapshot
            status = fetch_magpie_snapshot().get("status")
        except Exception:  # noqa: BLE001 - reachability is one of the checks
            status = "unavailable"
    rows = read_usage_window(read_usage(exe, last=last)) if exe is not None else []
    store = _make_task_store(None)
    attempts = attempts_from_store(store, limit=limit)
    correlated = correlate_usage(rows, attempts)
    report = doctor_report(exe_configured=exe is not None, magpie_status=status,
                           rows=rows, attempts=attempts, correlated=correlated)
    report["window"] = {"requests": len(rows), "attempts": len(attempts)}
    report["attribution"] = correlated.get("summary")
    return report


def _brief_rows(args):
    from .control_store import _RESEARCH_CAMPAIGN_GOALS

    if args.csv:
        if args.repository or args.campaign:
            raise ValueError("CSV input cannot select a database campaign")
        with args.csv.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            header = reader.fieldnames or []
            required = {"id", "round", "status", "error", "wall_ms", "input_units", "output_units"}
            if not required.issubset(header) or len(header) != len(set(header)):
                raise ValueError("invalid planning receipt header")
            for row in reader:
                if None in row or None in row.values():
                    raise ValueError(f"incomplete CSV row {reader.line_num}")
                yield row
        return
    if not args.campaign or not args.repository or not args.out:
        raise ValueError("--db requires --repository, --campaign and --out")
    prefix = args.campaign + "-round-"
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        # The same Goal may appear in both binding tables. Count each receipt once.
        yield from db.execute(_RESEARCH_CAMPAIGN_GOALS + """
            SELECT DISTINCT p.id, g.round_number AS round, p.status, p.error,
                   round(p.wall_seconds * 1000) AS wall_ms, p.input_units, p.output_units
            FROM campaign_goals g JOIN platform_goal_planning_usage p ON p.goal_id=g.id
            ORDER BY p.id
        """, dict(repository=args.repository, campaign_id=args.campaign, prefix=prefix, pattern=prefix + "*"))


def _brief_number(value):
    if value is None or value == "":
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if not str(value).isascii() or not str(value).isdigit() or len(str(value)) > 19:
        raise ValueError("expected a nonnegative integer or blank")
    return int(value)


def _planning_brief(receipts, bounds):
    from .control_store import _sanitize_planning_error

    attempts = {}
    for raw in receipts:
        row = {key: _brief_number(raw[key]) for key in ("id", "round", "input_units", "output_units", "wall_ms")}
        if not row["id"] or not row["round"] or row["id"] in attempts:
            raise ValueError("missing or duplicate receipt identity")
        status, error = raw["status"], raw["error"] or ""
        if status not in {"PLANNED", "FAILED", "RUNNING"} or error != _sanitize_planning_error(error):
            raise ValueError("invalid planning status or error code")
        attempts[row["id"]] = dict(row, status=status, error=error or "UNKNOWN")
    rows = [row for row in attempts.values() if not bounds or bounds[0] <= row["round"] <= bounds[1]]
    if not rows:
        raise ValueError("no planning receipts in the requested range")
    rounds = {row["round"] for row in rows}
    counts = Counter(row["status"] for row in rows)
    failed = sorted((row for row in rows if row["status"] == "FAILED"), key=lambda row: row["id"])
    reasons = Counter(row["error"] for row in failed)
    # Match the database receipt order and preserve the single-reason JSON schema.
    top = max(reasons, key=reasons.get, default=None)
    leaders = [reason for reason in reasons if reasons[reason] == reasons[top]] if top else []
    top_rows = [row for row in failed if row["error"] == top]
    report = dict(rounds=len(rounds), attempts=len(rows), planned=counts["PLANNED"], failed=len(failed),
        unsettled=counts["RUNNING"], missing_usage=sum(
            row["input_units"] is None or row["output_units"] is None for row in rows),
        observed_failed_input=_planning_measure(failed, "input_units")["observed_subtotal"],
        observed_failed_output=_planning_measure(failed, "output_units")["observed_subtotal"],
        failed_ms=_planning_measure(failed, "wall_ms")["total"], top_error=top,
        top_error_count=len(top_rows), top_error_ms=_planning_measure(top_rows, "wall_ms")["total"],
        cash="UNKNOWN")  # cost_micro_units alone does not identify a cash debit
    display = {key: value if value is not None else "UNKNOWN" for key, value in report.items()}
    lines = [f"# 第 {min(rounds)} 至 {max(rounds)} 轮规划简报", "",
        "共 {rounds} 轮，{attempts} 次尝试。生成计划 {planned} 次，失败 {failed} 次，另有 {unsettled} 次未结算。".format(**display)]
    if top:
        if len(leaders) > 1:
            names = "、".join(f"`{reason}`" for reason in leaders)
            lines += ["", f"并列最多的失败原因：{names}，各 {reasons[top]} 次。"]
        else:
            lines += ["", "最常见的失败是 `{top_error}`，共 {top_error_count} 次，累计 {top_error_ms} 毫秒。".format(**display)]
        lines += ["失败累计耗时 {failed_ms} 毫秒。已观测失败输入 {observed_failed_input}、输出 {observed_failed_output} Token。".format(**display)]
    lines += ["", "全部记录中有 {missing_usage} 条缺少输入或输出计量。现金成本为 UNKNOWN。各次耗时相加不能代表可节省的时间。".format(**display)]
    if top:
        if len(leaders) > 1:
            action = "先分别核对并列原因，再决定哪些任务需要换路、修正或重试。"
        elif top in {"quota_exhausted", "agent_planner_error:quota_exhausted"}:
            action = "先暂停同一账户的重复尝试，核实额度恢复时间。有符合要求的其他账户时再换路。"
        elif top == "artifact_input_requires_functional_checks":
            action = "先核对交付依赖的两端。产出步骤和接收步骤都应列出可运行的校验，审查步骤也要列出。"
        elif top == "invalid_functional_allowed_paths":
            action = "先核对写入范围，使用仓库相对文件名或以 /** 结尾的目录规则。"
        else:
            action = f"先核对回执 {top_rows[0]['id']} 的失败步骤，再决定是否重试同类任务。"
        lines += ["", action]
    return report, "\n".join(lines) + "\n"


def _brief_command(argv):
    parser = argparse.ArgumentParser(
        prog="cost_report planning-brief", description="从规划回执生成 summary.md 和 summary.json，无需模型。",
        epilog="CSV 需包含 id, round, status, error, wall_ms, input_units, output_units。空白表示未知。")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--csv", type=Path, help="按行记录规划尝试的 UTF-8 CSV")
    source.add_argument("--db", type=Path, help="现有 TaskStore，仅读取指定项目和科研任务")
    parser.add_argument("--repository")
    parser.add_argument("--campaign")
    parser.add_argument("--rounds", type=int, nargs=2, metavar=("FIRST", "LAST"))
    parser.add_argument("--out", type=Path, help="输出目录，默认与 CSV 同目录，不覆盖已有结果")
    args = parser.parse_args(argv)
    if args.rounds and not 1 <= args.rounds[0] <= args.rounds[1]:
        parser.error("expected positive rounds in ascending order")
    try:
        report, text = _planning_brief(_brief_rows(args), args.rounds)
        folder = args.out or args.csv.parent
        files = {folder / "summary.json": json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                 folder / "summary.md": text}
        folder.mkdir(exist_ok=True)
        pending = {}
        for path, content in files.items():
            payload = content.encode("utf-8")
            if path.is_symlink() or path.exists():
                if path.is_symlink() or not path.is_file() or path.read_bytes() != payload:
                    raise ValueError("output already exists with different contents, choose a new --out directory")
            else:
                pending[path] = payload
        for path, payload in pending.items():
            with path.open("xb") as stream:
                stream.write(payload)
    except (OSError, csv.Error, sqlite3.Error, ValueError) as exc:
        parser.error(str(exc))
    print(*files, sep="\n")
    return 0


def _display_cost(value: float | None) -> str:
    if value is None:
        return "n/a"
    if 0 < abs(value) < 0.01:
        return format(Decimal(str(value)), "f")
    return str(round(value, 4))


def main(argv: Optional[list[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["planning-brief"]:
        return _brief_command(argv[1:])
    parser = argparse.ArgumentParser(
        description="Compare the accepted-only cost metric with all-in costs per basis (read-only).",
        epilog="For a local planning report use cost_report planning-brief --help.")
    parser.add_argument("--last", default="6h", help="Magpie usage window such as 2h, 90m, 7d")
    parser.add_argument("--from-cache", action="store_true", help="skip the CLI and reuse the cache")
    parser.add_argument("--limit", type=int, default=200, help="how many recent tasks and Goals to consider per readout")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--save", type=Path, help="write a labelled snapshot for later comparison")
    parser.add_argument("--label", default="", help="snapshot label, e.g. local-routing-7d")
    parser.add_argument("--compare", type=Path, help="compare this run with an earlier snapshot")
    parser.add_argument("--doctor", action="store_true",
                        help="check whether the comparison can run at all, then exit")
    args = parser.parse_args(argv)
    if args.doctor:
        doctor = run_doctor(last=args.last, limit=args.limit)
        if args.json:
            print(json.dumps(doctor, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            for name, check in doctor["checks"].items():
                print(f"{'ok  ' if check['ok'] else 'FAIL'} {name}: {check['detail']}")
            for warning in doctor["warnings"]:
                print(f"warn {warning}")
            print("READY" if doctor["ready"] else f"NOT READY: {', '.join(doctor['blockers'])}")
            print(doctor["next"])
        return 0 if doctor["ready"] else 1
    report = run_report(last=args.last, from_cache=args.from_cache, limit=args.limit)
    if args.save:
        snapshot(report, label=args.label or "unlabelled", path=args.save)
    if args.compare:
        baseline = json.loads(Path(args.compare).read_text(encoding="utf-8"))
        comparison = compare_snapshots(baseline, snapshot_document(report, label=args.label or "candidate"))
        if args.json:
            print(json.dumps(comparison, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            print(f"compare {comparison['baseline']} -> {comparison['candidate']}")
            for row in comparison["rows"]:
                mark = "" if row["delta"] is None else (" better" if row["delta"] < 0 else " worse")
                print(f"{row['basis']:<11}{row['mode']:<11}"
                      f"{row['before']!s:>10} -> {row['after']!s:>10}{mark}"
                      f"  accepted {row['before_accepted']} -> {row['after_accepted']}")
            print(comparison["note"])
        return 0
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    attribution = report["attribution"]
    print(f"attempts={report['window']['attempts']} requests={report['window']['requests']} "
          f"attributed={attribution['attributed']} ambiguous={attribution['ambiguous']} "
          f"session_mismatches={attribution.get('session_mismatches', 0)} overlap={attribution['overlap']}")
    planning = report["goal_planning_coverage"]
    if planning["available"]:
        print(f"goal planning coverage: completed={len(planning['completed_goals'])} "
              f"planner_only_failures={len(planning['planner_only_failures'])} "
              f"other={len(planning['other_goals'])} (--json for receipt coverage)")
    else:
        print("goal planning coverage: UNKNOWN")
    print(f"{'basis':<12}{'mode':<12}{'runs':>6}{'accepted':>9}{'per_accepted':>14}")
    for name, block in report["all_in"].items():
        for mode, entry in block["per_mode"].items():
            value = entry["cost_per_accepted_all_in"]
            print(f"{name:<12}{mode:<12}{entry['runs']:>6}{entry['accepted_runs']:>9}"
                  f"{_display_cost(value):>14}")
    for mode, entry in report["legacy"]["per_mode"].items():
        value = entry["cost_per_accepted"]
        print(f"{'legacy':<12}{mode:<12}{entry['runs']:>6}{entry['accepted_runs']:>9}"
              f"{_display_cost(value):>14}")
    return 0


if __name__ == "__main__":  # pragma: no cover - manual entry point
    raise SystemExit(main())
