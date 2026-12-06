"""End-of-window report for an unattended autonomous window.

Read-only: no writes, no network, no model calls. Builds a single dict that
summarises what a window did and why it stopped, then renders it as Markdown.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Mapping

from .run_store import TaskStore, TaskStoreError

_SUCCESS_STATES = frozenset({"READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE", "COMPLETED"})


def build_report(control_store: Any, task_store: TaskStore, window_id: str) -> dict[str, Any]:
    """Read-only summary of one autonomous window.

    The report carries the window status and stop reason, every Goal with its
    tasks (status, failure classification, executor, binding and any draft PR),
    per-binding aggregates (task count, successes, tokens, wall seconds), and a
    failure-classification histogram.
    """
    window = control_store.get_window(window_id)
    goals = control_store.list_window_goals(window_id)

    goal_blocks: list[dict[str, Any]] = []
    bindings: dict[str, dict[str, Any]] = {}
    failures_by_class: dict[str, int] = {}
    draft_prs: list[dict[str, str]] = []

    token_totals = _window_task_tokens(task_store, window_id)

    for goal in goals:
        links = control_store.list_goal_tasks(goal.id)
        task_blocks: list[dict[str, Any]] = []
        for link in links:
            task_id = str(link["task_id"])
            try:
                task = task_store.get_task(task_id)
            except TaskStoreError:
                continue
            publication = control_store.get_publication(task_id)
            pr_url = publication.pr_url if publication is not None else ""
            if pr_url:
                draft_prs.append({"task_id": task_id, "pr_url": pr_url})
            task_blocks.append({
                "id": task.id,
                "title": task.title,
                "status": task.status,
                "failure_classification": task.failure_classification,
                "executor_kind": task.executor_kind,
                "binding_ref": task.binding_ref,
                "draft_pr_url": pr_url,
            })
            binding = task.binding_ref or ""
            bucket = bindings.setdefault(binding, _empty_binding())
            bucket["task_count"] += 1
            if task.status in _SUCCESS_STATES:
                bucket["success_count"] += 1
            charged = token_totals.get(task_id, {})
            bucket["total_tokens"] += int(charged.get("raw", 0))
            bucket["cost_equivalent_tokens"] += int(charged.get("cost_equivalent", 0))
            wall = _task_wall_seconds(task_store, task.id)
            if wall is not None:
                bucket["total_wall_seconds"] += wall
            classification = task.failure_classification or ""
            if classification:
                failures_by_class[classification] = failures_by_class.get(classification, 0) + 1
        goal_blocks.append({
            "id": goal.id,
            "title": goal.title,
            "status": goal.status,
            "stop_reason": "source_issue_closed" if goal.status == "SUPERSEDED" else "",
            "tasks": task_blocks,
        })

    raw_totals = _window_raw_tokens(task_store, window_id)
    accepted_delivery_costs, cost_per_delivery = _accepted_delivery_costs(control_store, task_store, goals)
    return {
        "window_id": window.id,
        "window": {
            "status": window.status,
            "stop_reason": window.stop_reason,
            "starts_at": window.starts_at,
            "expires_at": window.expires_at,
            "observed_token_units": int(window.observed_token_units),
            "raw_token_units": raw_totals["total"],
            "raw_token_counters": raw_totals["counters"],
            "observed_cost_micro_units": int(window.observed_cost_micro_units),
            "unknown_observation_count": int(window.unknown_observation_count),
        },
        "goals": goal_blocks,
        "bindings": bindings,
        "failures_by_class": failures_by_class,
        "draft_prs": draft_prs,
        "accepted_delivery_costs": accepted_delivery_costs,
        "cost_per_accepted_delivery": cost_per_delivery,
    }


def _all_goal_task_rows(control_store: Any, task_store: TaskStore, goal_id: str) -> list[dict[str, str]]:
    try:
        rows = task_store._conn.execute(
            "SELECT l.plan_task_id, l.task_id, t.status, t.failure_classification "
            "FROM platform_goal_task_links l JOIN tasks t ON t.id = l.task_id "
            "WHERE l.goal_id = ? ORDER BY l.seq ASC, l.rowid ASC",
            (goal_id,),
        ).fetchall()
    except Exception:
        rows = []
    if rows:
        seen: dict[str, dict[str, str]] = {}
        for r in rows:
            tid = str(r["task_id"])
            if tid not in seen:
                seen[tid] = {
                    "plan_task_id": str(r["plan_task_id"] or ""),
                    "task_id": tid,
                    "status": str(r["status"] or ""),
                    "failure_classification": str(r["failure_classification"] or ""),
                }
        return list(seen.values())
    return [
        {
            "plan_task_id": str(link.get("plan_task_id") or ""),
            "task_id": str(link["task_id"]),
            "status": str(link.get("status") or ""),
            "failure_classification": str(link.get("failure_classification") or ""),
        }
        for link in control_store.list_goal_tasks(goal_id)
    ]


def _accepted_delivery_costs(
    control_store: Any, task_store: TaskStore, goals: Any
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Lifecycle cost per accepted Goal (#1533/#1304/#1267/#1527), keeping unknown distinct from 0."""
    from .usage_ledger import cost_equivalent_units

    conn = task_store._conn
    try:
        has_usage_table = bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'task_usage_observations'"
        ).fetchone())
    except Exception:
        has_usage_table = False

    deliveries: list[dict[str, Any]] = []
    for goal in goals:
        if getattr(goal, "status", "") != "COMPLETED":
            continue
        task_rows = _all_goal_task_rows(control_store, task_store, goal.id)
        if not task_rows:
            continue
        attempt_count = len(task_rows)
        failed_attempts = 0
        rework_attempts = 0
        review_attempts = 0
        planning_attempts = 0
        observed_usage_tasks = 0
        unknown_usage_tasks = 0
        observed_equiv_tasks = 0
        observed_cost_tasks = 0
        unknown_cost_tasks = 0
        total_tokens_sum = 0
        cache_read_sum = 0
        cost_equivalent_sum = 0
        cost_micro_sum = 0
        wall_seconds_sum = 0.0
        wall_observed = 0

        for item in task_rows:
            tid = item["task_id"]
            plan_id = item["plan_task_id"]
            status = item["status"]
            if status in {"FAILED", "BLOCKED", "INTERRUPTED", "CANCELLED"}:
                failed_attempts += 1
            if plan_id.startswith("conflict-repair:") or plan_id.startswith("repair"):
                rework_attempts += 1
            else:
                try:
                    if conn.execute(
                        "SELECT 1 FROM task_evidence WHERE task_id = ? AND category = 'ReviewRepair' LIMIT 1",
                        (tid,),
                    ).fetchone():
                        rework_attempts += 1
                except Exception:
                    pass
            try:
                ev = conn.execute(
                    "SELECT metadata FROM task_events WHERE task_id = ? AND type = 'MODEL_SELECTED' ORDER BY seq DESC LIMIT 1",
                    (tid,),
                ).fetchone()
                if ev and ev["metadata"]:
                    import json
                    meta = json.loads(ev["metadata"])
                    kind = str(meta.get("kind") or "")
                    if kind == "review":
                        review_attempts += 1
                    elif kind in {"analysis", "research_design"} or "plan" in plan_id.lower():
                        planning_attempts += 1
                elif "review" in plan_id.lower():
                    review_attempts += 1
                elif "plan" in plan_id.lower():
                    planning_attempts += 1
            except Exception:
                pass

            wall = _task_wall_seconds(task_store, tid)
            if wall is not None:
                wall_seconds_sum += wall
                wall_observed += 1

            obs_rows = []
            if has_usage_table:
                try:
                    obs_rows = [dict(r) for r in conn.execute(
                        "SELECT source_kind, status, input_units, cache_read_units, cache_write_units, "
                        "output_units, reasoning_units, cost_micro_units "
                        "FROM task_usage_observations WHERE task_id = ?",
                        (tid,),
                    ).fetchall()]
                except Exception:
                    obs_rows = []
            if not obs_rows:
                unknown_usage_tasks += 1
                unknown_cost_tasks += 1
                continue
            has_tokens = all(
                row.get("status") in {"OBSERVED", "PARTIAL"}
                and (
                    any(type(row.get(k)) is int and row[k] >= 0 for k in ("input_units", "cache_read_units", "cache_write_units", "output_units"))
                    or (row.get("source_kind") != "native_summary" and type(row.get("reasoning_units")) is int and row["reasoning_units"] >= 0)
                )
                for row in obs_rows
            )
            if has_tokens:
                observed_usage_tasks += 1
                for row in obs_rows:
                    reasoning = 0 if row.get("source_kind") == "native_summary" else int(row.get("reasoning_units") or 0)
                    cache_read = int(row.get("cache_read_units") or 0)
                    cache_read_sum += cache_read
                    total_tokens_sum += (
                        int(row.get("input_units") or 0)
                        + cache_read
                        + int(row.get("cache_write_units") or 0)
                        + int(row.get("output_units") or 0)
                        + reasoning
                    )
            else:
                unknown_usage_tasks += 1
            eq_vals = [cost_equivalent_units(row) for row in obs_rows]
            if all(v is not None for v in eq_vals):
                observed_equiv_tasks += 1
                cost_equivalent_sum += sum(int(v) for v in eq_vals if v is not None)
            if all(row.get("status") == "OBSERVED" and type(row.get("cost_micro_units")) is int for row in obs_rows):
                observed_cost_tasks += 1
                cost_micro_sum += sum(int(row["cost_micro_units"]) for row in obs_rows)
            else:
                unknown_cost_tasks += 1

        usage_cov = (
            "observed" if unknown_usage_tasks == 0 and observed_usage_tasks > 0
            else "partial" if observed_usage_tasks > 0
            else "unknown"
        )
        cost_cov = (
            "observed" if unknown_cost_tasks == 0 and observed_cost_tasks > 0
            else "partial" if observed_cost_tasks > 0
            else "unknown"
        )
        deliveries.append({
            "goal_id": goal.id,
            "title": goal.title,
            "attempt_count": attempt_count,
            "planning_attempts": planning_attempts,
            "review_attempts": review_attempts,
            "failed_attempts": failed_attempts,
            "rework_attempts": rework_attempts,
            "usage_coverage": usage_cov,
            "cost_coverage": cost_cov,
            "observed_usage_tasks": observed_usage_tasks,
            "unknown_usage_tasks": unknown_usage_tasks,
            "total_tokens": total_tokens_sum if observed_usage_tasks > 0 else None,
            "cache_read_tokens": cache_read_sum if observed_usage_tasks > 0 else None,
            "cost_equivalent_tokens": cost_equivalent_sum if observed_equiv_tasks == attempt_count and observed_equiv_tasks > 0 else None,
            "cost_micro_units": cost_micro_sum if observed_cost_tasks > 0 else None,
            "wall_seconds": round(wall_seconds_sum, 3) if wall_observed > 0 else None,
        })

    accepted_count = len(deliveries)
    obs_deliv = [d for d in deliveries if d["total_tokens"] is not None]
    obs_eq_deliv = [d for d in deliveries if d["cost_equivalent_tokens"] is not None]
    obs_cost_deliv = [d for d in deliveries if d["cost_micro_units"] is not None]
    summary = {
        "accepted_goal_count": accepted_count,
        "observed_usage_deliveries": len(obs_deliv),
        "observed_cost_deliveries": len(obs_cost_deliv),
        "usage_coverage": (
            "observed" if accepted_count and len(obs_deliv) == accepted_count and all(d["usage_coverage"] == "observed" for d in deliveries)
            else "partial" if obs_deliv
            else "unknown"
        ),
        "cost_coverage": (
            "observed" if accepted_count and len(obs_cost_deliv) == accepted_count and all(d["cost_coverage"] == "observed" for d in deliveries)
            else "partial" if obs_cost_deliv
            else "unknown"
        ),
        "avg_tokens_per_delivery": round(sum(d["total_tokens"] for d in obs_deliv) / len(obs_deliv), 2) if obs_deliv else None,
        "avg_cost_equivalent_per_delivery": round(sum(d["cost_equivalent_tokens"] for d in obs_eq_deliv) / len(obs_eq_deliv), 2) if obs_eq_deliv else None,
        "avg_cost_micro_units_per_delivery": round(sum(d["cost_micro_units"] for d in obs_cost_deliv) / len(obs_cost_deliv), 2) if obs_cost_deliv else None,
        "total_attempts": sum(d["attempt_count"] for d in deliveries),
        "total_failed_attempts": sum(d["failed_attempts"] for d in deliveries),
        "total_rework_attempts": sum(d["rework_attempts"] for d in deliveries),
        "total_review_attempts": sum(d["review_attempts"] for d in deliveries),
    }
    return deliveries, summary


def _empty_binding() -> dict[str, Any]:
    return {"task_count": 0, "success_count": 0, "total_tokens": 0,
            "cost_equivalent_tokens": 0, "total_wall_seconds": 0.0}


_USAGE_COUNTERS = ("input_units", "cache_read_units", "cache_write_units",
                   "output_units", "reasoning_units")


def _window_usage_rows(task_store: TaskStore, window_id: str) -> list[dict[str, Any]]:
    conn = task_store._conn
    try:
        rows = conn.execute(
            "SELECT task_id, source_kind, status, input_units, cache_read_units, "
            "cache_write_units, output_units, reasoning_units "
            "FROM task_usage_observations WHERE window_id = ? AND status = 'OBSERVED'",
            (window_id,),
        ).fetchall()
    except Exception:
        return []
    return [dict(row) for row in rows]


def _window_task_tokens(task_store: TaskStore, window_id: str) -> dict[str, dict[str, int]]:
    """Per task: the raw counter sum and the cost-equivalent charged units (#1504)."""
    from .usage_ledger import cost_equivalent_units
    totals: dict[str, dict[str, int]] = {}
    for row in _window_usage_rows(task_store, window_id):
        entry = totals.setdefault(str(row["task_id"]), {"raw": 0, "cost_equivalent": 0})
        entry["raw"] += sum(int(row[key] or 0) for key in _USAGE_COUNTERS)
        entry["cost_equivalent"] += cost_equivalent_units(row) or 0
    return totals


def _window_raw_tokens(task_store: TaskStore, window_id: str) -> dict[str, Any]:
    counters = {key: 0 for key in _USAGE_COUNTERS}
    for row in _window_usage_rows(task_store, window_id):
        for key in counters:
            counters[key] += int(row[key] or 0)
    return {"total": sum(counters.values()), "counters": counters}


def _task_wall_seconds(task_store: TaskStore, task_id: str) -> float | None:
    try:
        from .usage_ledger import task_feedback_metrics
    except Exception:
        return None
    try:
        metrics = task_feedback_metrics(task_store, task_id)
    except Exception:
        return None
    wall = metrics.get("wall_seconds")
    if isinstance(wall, (int, float)):
        return float(wall)
    return None


def render_markdown(report: Mapping[str, Any]) -> str:
    window = report.get("window") or {}
    lines: list[str] = []
    lines.append(f"# Window report: {report.get('window_id', '')}")
    lines.append("")
    lines.append("## Window")
    lines.append(f"- status: {window.get('status', '')}")
    lines.append(f"- stop_reason: {window.get('stop_reason', '')}")
    lines.append(f"- starts_at: {window.get('starts_at', '')}")
    lines.append(f"- expires_at: {window.get('expires_at', '')}")
    lines.append(f"- observed_token_units: {window.get('observed_token_units', 0)}")
    lines.append(f"- raw_token_units: {window.get('raw_token_units', 0)}")
    counters = window.get("raw_token_counters") or {}
    lines.append("- raw_token_counters: " + ", ".join(
        f"{key}={counters.get(key, 0)}" for key in (
            "input_units", "cache_read_units", "cache_write_units",
            "output_units", "reasoning_units")))
    lines.append(f"- observed_cost_micro_units: {window.get('observed_cost_micro_units', 0)}")
    lines.append(f"- unknown_observation_count: {window.get('unknown_observation_count', 0)}")

    lines.append("")
    lines.append("## Goals")
    goals = report.get("goals") or []
    if not goals:
        lines.append("_no goals_")
    for goal in goals:
        lines.append("")
        lines.append(f"### {goal.get('title', '')} ({goal.get('id', '')})")
        lines.append(f"- status: {goal.get('status', '')}")
        if goal.get("stop_reason") == "source_issue_closed":
            lines.append("- The source issue closed. The goal stopped scheduling work.")
        tasks = goal.get("tasks") or []
        if not tasks:
            lines.append("- _no tasks_")
            continue
        lines.append("")
        lines.append("| task | status | executor | binding | failure | draft PR |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for task in tasks:
            pr = task.get("draft_pr_url", "")
            pr_cell = pr if pr else ""
            lines.append(
                f"| {task.get('title', '')} ({task.get('id', '')}) | "
                f"{task.get('status', '')} | "
                f"{task.get('executor_kind', '')} | "
                f"{task.get('binding_ref', '')} | "
                f"{task.get('failure_classification', '')} | "
                f"{pr_cell} |"
            )

    lines.append("")
    lines.append("## Bindings")
    bindings = report.get("bindings") or {}
    if not bindings:
        lines.append("_no bindings_")
    else:
        lines.append("")
        lines.append("| binding | tasks | successes | tokens | cost_eq_tokens | wall_seconds |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for binding, agg in bindings.items():
            wall = agg.get("total_wall_seconds", 0.0)
            wall_text = f"{wall:.3f}" if isinstance(wall, (int, float)) else str(wall)
            lines.append(
                f"| {binding} | {agg.get('task_count', 0)} | "
                f"{agg.get('success_count', 0)} | "
                f"{agg.get('total_tokens', 0)} | "
                f"{agg.get('cost_equivalent_tokens', 0)} | "
                f"{wall_text} |"
            )

    lines.append("")
    lines.append("## Failures by class")
    failures = report.get("failures_by_class") or {}
    if not failures:
        lines.append("_none_")
    else:
        for classification, count in sorted(failures.items()):
            lines.append(f"- {classification}: {count}")

    lines.append("")
    lines.append("## Draft PRs")
    draft_prs = report.get("draft_prs") or []
    if not draft_prs:
        lines.append("_none_")
    else:
        for item in draft_prs:
            lines.append(f"- {item.get('task_id', '')}: {item.get('pr_url', '')}")

    lines.append("")
    lines.append("## Accepted delivery unit costs")
    summary = report.get("cost_per_accepted_delivery") or {}
    deliveries = report.get("accepted_delivery_costs") or []
    lines.append(f"- accepted_goal_count: {summary.get('accepted_goal_count', 0)}")
    lines.append(f"- usage_coverage: {summary.get('usage_coverage', 'unknown')}")
    lines.append(f"- cost_coverage: {summary.get('cost_coverage', 'unknown')}")
    lines.append(f"- avg_tokens_per_delivery: {summary.get('avg_tokens_per_delivery')}")
    lines.append(f"- avg_cost_equivalent_per_delivery: {summary.get('avg_cost_equivalent_per_delivery')}")
    lines.append(f"- avg_cost_micro_units_per_delivery: {summary.get('avg_cost_micro_units_per_delivery')}")
    if deliveries:
        lines.append("")
        lines.append("| goal | attempts | failed | rework | review | tokens | cost_micro_units | usage_cov | cost_cov |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for d in deliveries:
            lines.append(
                f"| {d.get('goal_id', '')} | {d.get('attempt_count', 0)} | {d.get('failed_attempts', 0)} | "
                f"{d.get('rework_attempts', 0)} | {d.get('review_attempts', 0)} | {d.get('total_tokens')} | "
                f"{d.get('cost_micro_units')} | {d.get('usage_coverage', 'unknown')} | {d.get('cost_coverage', 'unknown')} |"
            )

    return "\n".join(lines) + "\n"


def _open_stores() -> tuple[TaskStore, Any]:
    from .control_store import PlatformControlStore
    from .trusted_host import _make_task_store

    store = _make_task_store(None)
    control = PlatformControlStore(store)
    return store, control


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or not args[0]:
        sys.stderr.write("usage: python -m reverse_agent.platform_v1.window_report <window_id>\n")
        return 2
    window_id = args[0]
    store, control = _open_stores()
    try:
        report = build_report(control, store, window_id)
    except TaskStoreError as exc:
        sys.stderr.write(f"window_not_found: {exc}\n")
        return 1
    sys.stdout.write(render_markdown(report))
    return 0


if __name__ == "__main__":  # pragma: no cover - manual entry point
    raise SystemExit(main())
