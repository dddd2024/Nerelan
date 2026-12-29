"""End-of-window report for an unattended autonomous window.

Read-only: no writes, no network, no model calls. Builds a single dict that
summarises what a window did and why it stopped, then renders it as Markdown.
"""

from __future__ import annotations

import os
import sys
from functools import cache
from typing import Any, Callable, Mapping, NamedTuple

from .run_store import USAGE_COUNTERS as _USAGE_COUNTERS
from .run_store import TaskStore, TaskStoreError, reported_usage_cost

_SUCCESS_STATES = frozenset({"READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE", "COMPLETED"})


class _ReportUsage(NamedTuple):
    delivery_rows: list[dict[str, Any]]
    window_rows: list[dict[str, Any]]
    cost_rows: list[dict[str, Any]]
    partial_fees: int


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

    @cache
    def usage_rows(task_id: str) -> _ReportUsage:
        return _report_usage_rows(task_store, task_id, window_id)

    token_totals, raw_totals = _window_tokens(task_store, window_id, usage_rows)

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
            if task_id in token_totals:
                charged = token_totals[task_id]
                bucket["total_tokens"] += charged["raw"]
                bucket["cost_equivalent_tokens"] += charged["cost_equivalent"]
                bucket["observations"] += charged["observations"]
                bucket["unreconciled"] += charged["unreconciled"]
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

    for bucket in bindings.values():
        observed = bucket.pop("observations")
        if bucket.pop("unreconciled"):
            bucket["measured_tokens"] = bucket["total_tokens"] if observed else None
            bucket["measured_cost_equivalent_tokens"] = bucket["cost_equivalent_tokens"] if observed else None
            bucket["total_tokens"] = bucket["cost_equivalent_tokens"] = None
    accepted_delivery_costs, cost_per_delivery = _accepted_delivery_costs(control_store, task_store, goals, usage_rows)
    return {
        "window_id": window.id,
        "window": {
            "status": window.status,
            "stop_reason": window.stop_reason,
            "starts_at": window.starts_at,
            "expires_at": window.expires_at,
            "observed_token_units": int(window.observed_token_units),
            **raw_totals,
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


def _all_goal_task_rows(control_store: Any, task_store: TaskStore, goal_id: str) -> list[dict[str, Any]]:
    """Collect every attempt (active links + superseded escalations) for one Goal (#1533)."""
    conn = task_store._conn
    seen: dict[str, dict[str, Any]] = {}
    try:
        links = conn.execute(
            "SELECT l.goal_revision, l.plan_task_id, l.task_id, t.status, t.failure_classification "
            "FROM platform_goal_task_links l JOIN tasks t ON t.id = l.task_id "
            "WHERE l.goal_id = ? ORDER BY l.goal_revision ASC, l.seq ASC, l.rowid ASC",
            (goal_id,),
        ).fetchall()
    except Exception:
        links = []
    for r in links:
        tid = str(r["task_id"])
        seen[tid] = {
            "goal_revision": int(r["goal_revision"] or 0),
            "plan_task_id": str(r["plan_task_id"] or ""),
            "task_id": tid,
            "status": str(r["status"] or ""),
            "failure_classification": str(r["failure_classification"] or ""),
            "escalation_reasons": [],
            "active": True,
        }
    try:
        escalations = conn.execute(
            "SELECT e.goal_revision, e.plan_task_id, e.from_task_id, e.to_task_id, e.reason, "
            "ft.status AS from_status, ft.failure_classification AS from_failure, "
            "tt.status AS to_status, tt.failure_classification AS to_failure "
            "FROM platform_task_escalations e "
            "LEFT JOIN tasks ft ON ft.id = e.from_task_id "
            "LEFT JOIN tasks tt ON tt.id = e.to_task_id "
            "WHERE e.goal_id = ? ORDER BY e.goal_revision ASC, e.step ASC",
            (goal_id,),
        ).fetchall()
    except Exception:
        escalations = []
    for e in escalations:
        rev = int(e["goal_revision"] or 0)
        pid = str(e["plan_task_id"] or "")
        reason = str(e["reason"] or "")
        from_id = str(e["from_task_id"] or "")
        to_id = str(e["to_task_id"] or "")
        if from_id and from_id not in seen:
            seen[from_id] = {
                "goal_revision": rev,
                "plan_task_id": pid,
                "task_id": from_id,
                "status": str(e["from_status"] or ""),
                "failure_classification": str(e["from_failure"] or ""),
                "escalation_reasons": [],
                "active": False,
            }
        if to_id:
            entry = seen.get(to_id)
            if entry is None:
                entry = {
                    "goal_revision": rev,
                    "plan_task_id": pid,
                    "task_id": to_id,
                    "status": str(e["to_status"] or ""),
                    "failure_classification": str(e["to_failure"] or ""),
                    "escalation_reasons": [],
                    "active": False,
                }
                seen[to_id] = entry
            if reason:
                entry["escalation_reasons"].append(reason)
    if seen:
        return list(seen.values())
    return [
        {
            "goal_revision": int(link.get("goal_revision") or 0),
            "plan_task_id": str(link.get("plan_task_id") or ""),
            "task_id": str(link["task_id"]),
            "status": str(link.get("status") or ""),
            "failure_classification": str(link.get("failure_classification") or ""),
            "escalation_reasons": [],
            "active": True,
        }
        for link in control_store.list_goal_tasks(goal_id)
    ]


def _goal_acceptance_basis(
    task_store: TaskStore, goal: Any, task_rows: list[dict[str, Any]]
) -> str | None:
    """Require durable acceptance evidence bound to the current Goal revision (#1533)."""
    import json
    conn = task_store._conn
    current_rev = int(getattr(goal, "revision", 1) or 1)
    current_tasks = [r for r in task_rows if r.get("active") and int(r.get("goal_revision") or 0) == current_rev]
    task_ids = [r["task_id"] for r in current_tasks]
    placeholders = ",".join("?" for _ in task_ids)

    accepted_commits: set[str] = set()
    accepted_task_ids: set[str] = set()
    if task_ids:
        try:
            accepted_rows = conn.execute(
                f"SELECT task_id, detail FROM task_evidence WHERE task_id IN ({placeholders}) "
                "AND category = 'AcceptedArtifact' AND status = 'BOUND'",
                tuple(task_ids),
            ).fetchall()
        except Exception:
            accepted_rows = []
        for ar in accepted_rows:
            try:
                adoc = json.loads(ar["detail"] or "{}")
            except (TypeError, ValueError):
                continue
            doc_rev = adoc.get("goal_revision")
            if doc_rev is not None and int(doc_rev) != current_rev:
                continue
            accepted_task_ids.add(str(ar["task_id"]))
            if isinstance(adoc.get("commit"), str) and adoc["commit"]:
                accepted_commits.add(adoc["commit"])
            if isinstance(adoc.get("source_head"), str) and adoc["source_head"]:
                accepted_commits.add(adoc["source_head"])

    pub_commits: set[str] = set()
    if current_rev > 1 and task_ids:
        try:
            pub_rows = conn.execute(
                f"SELECT commit_sha FROM platform_publications WHERE task_id IN ({placeholders})",
                tuple(task_ids),
            ).fetchall()
            pub_commits = {str(r["commit_sha"] or "") for r in pub_rows if r["commit_sha"]}
        except Exception:
            pub_commits = set()

    try:
        landed = conn.execute(
            "SELECT head_sha FROM platform_landing_state WHERE goal_id = ? AND phase = 'COMPLETE' LIMIT 1",
            (goal.id,),
        ).fetchone()
        if not landed:
            landed = conn.execute(
                "SELECT s.head_sha FROM platform_landing_receipts r "
                "JOIN platform_landing_state s ON s.identity = r.identity "
                "WHERE s.goal_id = ? AND r.operation = 'merge' AND r.outcome = 'SUCCEEDED' LIMIT 1",
                (goal.id,),
            ).fetchone()
        if landed and not (
            current_tasks and any(r["status"] in {"PENDING", "PREPARING_WORKSPACE", "RUNNING", "FAILED", "BLOCKED"} for r in current_tasks)
        ):
            head_sha = str(landed["head_sha"] or "")
            if current_rev <= 1 or (head_sha and head_sha in (accepted_commits | pub_commits)):
                return "landing_merged"
    except Exception:
        pass

    if getattr(goal, "status", "") != "COMPLETED" or not current_tasks:
        return None
    if any(r.get("status") == "READY_FOR_REVIEW_FIXTURE" for r in current_tasks):
        return None
    try:
        # Raw rows are candidates only. Use the same authority check as detail
        # and saved-version export, including when another task is malformed.
        local_rows = conn.execute(
            f"SELECT DISTINCT task_id FROM task_evidence WHERE task_id IN ({placeholders}) "
            "AND category = 'LocalDelivery' AND status = 'DELIVERED'",
            tuple(task_ids),
        ).fetchall()
        for (task_id,) in local_rows:
            task = task_store.get_task(task_id, event_limit=0)
            if any(e["category"] == "LocalDelivery" and e["status"] == "DELIVERED"
                   for e in task.evidence_refs):
                return "local_delivery"
        dir_row = conn.execute(
            f"SELECT 1 FROM task_evidence WHERE task_id IN ({placeholders}) "
            "AND category = 'DirectoryDelivery' AND status IN ('BOUND', 'DELIVERED') LIMIT 1",
            tuple(task_ids),
        ).fetchone()
        if dir_row:
            return "directory_delivery"
        if accepted_task_ids:
            from . import model_review
            review_rows = conn.execute(
                f"SELECT e.task_id, e.detail FROM task_evidence e JOIN tasks t ON t.id = e.task_id "
                f"WHERE e.task_id IN ({placeholders}) AND e.category = 'ModelReview' "
                "AND e.status = 'BOUND' AND t.status IN ('READY_FOR_REVIEW', 'COMPLETED')",
                tuple(task_ids),
            ).fetchall()
            for r in review_rows:
                try:
                    payload = json.loads(r["detail"] or "{}")
                except (TypeError, ValueError):
                    continue
                result_doc = payload.get("result") if isinstance(payload.get("result"), Mapping) else payload
                if not isinstance(result_doc, Mapping):
                    continue
                verdict = str(result_doc.get("verdict") or "").upper()
                if verdict not in {"ACCEPT", "REJECT"}:
                    continue
                if model_review.gate_decision(result_doc) != "ACCEPT":
                    continue
                in_row = conn.execute(
                    "SELECT detail FROM task_evidence WHERE task_id = ? AND category = 'ArtifactInput' AND status = 'BOUND' LIMIT 1",
                    (r["task_id"],),
                ).fetchone()
                if in_row is not None:
                    try:
                        in_doc = json.loads(in_row["detail"] or "{}")
                        prod_id = str((in_doc.get("producer") or {}).get("task_id") or "")
                        if prod_id and prod_id not in accepted_task_ids:
                            continue
                    except (TypeError, ValueError):
                        continue
                rev_head = str(payload.get("head") or result_doc.get("head") or "")
                if rev_head and accepted_commits and rev_head not in accepted_commits:
                    continue
                return "independent_model_review"
    except Exception:
        return None
    return None


def _row_usage_state(row: Mapping[str, Any]) -> tuple[str, int, int]:
    """Classify one usage row as observed/partial/unknown without inventing missing counters."""
    status = str(row.get("status") or "")
    if status not in {"OBSERVED", "PARTIAL"}:
        return "unknown", 0, 0
    required = ["input_units", "cache_read_units", "cache_write_units", "output_units"]
    if row.get("source_kind") != "native_summary":
        required.append("reasoning_units")
    present = [type(row.get(k)) is int and row[k] >= 0 for k in required]
    if not any(present):
        return "unknown", 0, 0
    cache_read = int(row.get("cache_read_units") or 0) if type(row.get("cache_read_units")) is int else 0
    reasoning = (
        0
        if row.get("source_kind") == "native_summary" or type(row.get("reasoning_units")) is not int
        else int(row.get("reasoning_units") or 0)
    )
    measured = (
        (int(row["input_units"]) if type(row.get("input_units")) is int else 0)
        + cache_read
        + (int(row["cache_write_units"]) if type(row.get("cache_write_units")) is int else 0)
        + (int(row["output_units"]) if type(row.get("output_units")) is int else 0)
        + reasoning
    )
    if status == "OBSERVED" and all(present):
        return "observed", measured, cache_read
    return "partial", measured, cache_read


def _planning_row_state(row: Mapping[str, Any], cost_eq_fn: Any) -> dict[str, Any]:
    """Classify one persisted planning attempt without silently dropping cost or coverage gaps."""
    executor_kind = str(row.get("executor_kind") or "")
    usage_status = str(row.get("usage_status") or "")
    failed = str(row.get("status") or "") == "FAILED"
    raw_wall = row.get("wall_seconds")
    wall = float(raw_wall) if isinstance(raw_wall, (int, float)) and raw_wall >= 0 else None
    if usage_status == "confirmed_zero":
        return {
            "failed": failed,
            "wall": wall,
            "token_state": "observed",
            "measured": 0,
            "cache_read": 0,
            "cost_eq": 0,
            "cost_state": "observed",
            "cost_micro": 0,
        }
    if usage_status != "observed_tokens":
        return {
            "failed": failed,
            "wall": wall,
            "token_state": "unknown",
            "measured": 0,
            "cache_read": 0,
            "cost_eq": None,
            "cost_state": "unknown",
            "cost_micro": 0,
        }
    is_native = executor_kind in {"codex", "claude_code"}
    if executor_kind == "codex":
        required = ("input_units", "cache_read_units", "output_units")
    elif executor_kind == "claude_code":
        required = ("input_units", "cache_read_units", "cache_write_units", "output_units")
    else:
        required = ("input_units", "cache_read_units", "cache_write_units", "output_units", "reasoning_units")
    present_any = any(type(row.get(k)) is int and row[k] >= 0 for k in _USAGE_COUNTERS)
    if not present_any:
        token_state = "unknown"
        measured = 0
        cache_read = 0
        cost_eq = None
    else:
        complete = all(type(row.get(k)) is int and row[k] >= 0 for k in required)
        token_state = "observed" if complete else "partial"
        cache_read = int(row["cache_read_units"]) if type(row.get("cache_read_units")) is int and row["cache_read_units"] >= 0 else 0
        reasoning = (
            0
            if is_native or type(row.get("reasoning_units")) is not int or row["reasoning_units"] < 0
            else int(row["reasoning_units"])
        )
        measured = (
            (int(row["input_units"]) if type(row.get("input_units")) is int and row["input_units"] >= 0 else 0)
            + cache_read
            + (int(row["cache_write_units"]) if type(row.get("cache_write_units")) is int and row["cache_write_units"] >= 0 else 0)
            + (int(row["output_units"]) if type(row.get("output_units")) is int and row["output_units"] >= 0 else 0)
            + reasoning
        )
        obs_like = {
            "status": "OBSERVED" if token_state == "observed" else "PARTIAL",
            "source_kind": "native_summary" if is_native else "opencode",
            **{k: row.get(k) for k in _USAGE_COUNTERS},
        }
        cost_eq = cost_eq_fn(obs_like) if token_state == "observed" else None
    cost_u = row.get("cost_micro_units")
    has_cost = type(cost_u) is int and cost_u >= 0
    return {
        "failed": failed,
        "wall": wall,
        "token_state": token_state,
        "measured": measured,
        "cache_read": cache_read,
        "cost_eq": cost_eq,
        "cost_state": "observed" if has_cost else "unknown",
        "cost_micro": int(cost_u) if has_cost else 0,
    }



def _report_usage_rows(task_store: TaskStore, task_id: str, window_id: str) -> _ReportUsage:
    """A late total may replace an earlier receipt only within the same reporting scope."""
    from .usage_ledger import prefer_bound_role_subtotal

    def project(rows, unresolved, disputed):
        return [{"window_id": r.window_id, "status": "UNRECONCILED"} if r.id in unresolved
                else dict(vars(r), cost_micro_units=None) if r.id in disputed else vars(r) for r in rows]

    def token_rows(rows, unresolved):
        # Do not substitute a gateway price for the original cost evidence.
        unresolved = set(unresolved)
        for gateway in rows:
            if gateway.source_kind != "magpie_measured" or gateway.id not in unresolved:
                continue
            local = [r for r in rows if r.execution_id == gateway.execution_id and r.id != gateway.id]
            if (not any(r.id in unresolved for r in local)
                    and prefer_bound_role_subtotal(task_store, vars(gateway), [vars(r) for r in local])):
                unresolved.remove(gateway.id)
                unresolved.update(r.id for r in local)
        return project(rows, unresolved, set())

    with task_store._lock:
        raw = task_store.list_usage_observations(task_id)
        selection = task_store.select_report_usage(raw)
        unresolved = selection.unresolved
        costs = project(selection.rows, unresolved, selection.disputed_prices)
        delivery = token_rows(selection.rows, unresolved) if unresolved else costs
        scoped = [r for r in raw if r.window_id == window_id]
        if len(scoped) == len(raw):
            return _ReportUsage(delivery, delivery, costs, selection.partial_fees)
        # Preserve global conflicts, including an unbound gateway receipt
        # discovered after claim close. Deduplicate the remaining rows locally.
        window = task_store.select_report_usage([r for r in scoped if r.id not in unresolved])
        markers = [r for r in scoped if r.id in unresolved]
        projected = token_rows([*window.rows, *markers], unresolved | window.unresolved)
        return _ReportUsage(delivery, projected, costs, selection.partial_fees)


def _accepted_delivery_costs(
    control_store: Any, task_store: TaskStore, goals: Any,
    usage_rows: Callable[[str], _ReportUsage],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Lifecycle cost per accepted Goal (#1533/#1304/#1267/#1527), keeping unknown/partial distinct from complete."""
    from .usage_ledger import cost_equivalent_units

    conn = task_store._conn
    try:
        has_usage_table = bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'task_usage_observations'"
        ).fetchone())
    except Exception:
        has_usage_table = False
    planning_probe_failed = False
    try:
        has_planning_table = bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'platform_goal_planning_usage'"
        ).fetchone())
    except Exception:
        has_planning_table = False
        planning_probe_failed = True

    deliveries: list[dict[str, Any]] = []
    for goal in goals:
        task_rows = _all_goal_task_rows(control_store, task_store, goal.id)
        if not task_rows:
            continue
        acceptance_basis = _goal_acceptance_basis(task_store, goal, task_rows)
        if acceptance_basis is None:
            continue
        planning_rows: list[dict[str, Any]] = []
        planning_read_failed = planning_probe_failed
        if has_planning_table:
            try:
                planning_rows = [dict(r) for r in conn.execute(
                    "SELECT executor_kind, status, usage_status, input_units, cache_read_units, "
                    "cache_write_units, output_units, reasoning_units, cost_micro_units, wall_seconds "
                    "FROM platform_goal_planning_usage WHERE goal_id = ? ORDER BY id ASC",
                    (goal.id,),
                ).fetchall()]
            except Exception:
                planning_rows = []
                planning_read_failed = True
        attempt_count = len(task_rows) + len(planning_rows)
        failed_attempts = 0
        rework_attempts = 0
        review_attempts = 0
        planning_attempts = len(planning_rows)
        observed_usage_tasks = 0
        partial_usage_tasks = 0
        unknown_usage_tasks = 1 if planning_read_failed else 0
        observed_equiv_tasks = 0
        observed_cost_tasks = 0
        partial_cost_tasks = 0
        unknown_cost_tasks = 1 if planning_read_failed else 0
        measured_tokens_sum = 0
        cache_read_sum = 0
        cost_equivalent_sum = 0
        cost_micro_sum = 0
        wall_seconds_sum = 0.0
        wall_observed = 0

        for prow in planning_rows:
            pstate = _planning_row_state(prow, cost_equivalent_units)
            if pstate["failed"]:
                failed_attempts += 1
            if pstate["wall"] is not None:
                wall_seconds_sum += pstate["wall"]
                wall_observed += 1
            if pstate["token_state"] == "observed":
                observed_usage_tasks += 1
                measured_tokens_sum += pstate["measured"]
                cache_read_sum += pstate["cache_read"]
            elif pstate["token_state"] == "partial":
                partial_usage_tasks += 1
                measured_tokens_sum += pstate["measured"]
                cache_read_sum += pstate["cache_read"]
            else:
                unknown_usage_tasks += 1
            if pstate["cost_eq"] is not None:
                observed_equiv_tasks += 1
                cost_equivalent_sum += int(pstate["cost_eq"])
            if pstate["cost_state"] == "observed":
                observed_cost_tasks += 1
                cost_micro_sum += pstate["cost_micro"]
            else:
                unknown_cost_tasks += 1

        for item in task_rows:
            tid = item["task_id"]
            plan_id = item["plan_task_id"]
            status = item["status"]
            esc_reasons = tuple(item.get("escalation_reasons") or ())
            if status in {"FAILED", "BLOCKED", "INTERRUPTED", "CANCELLED"}:
                failed_attempts += 1
            if (
                plan_id.startswith("conflict-repair:")
                or plan_id.startswith("repair")
                or any(r.startswith("model_review_repair:") or "repair" in r or "conflict" in r for r in esc_reasons)
            ):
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
            partial_fees = 0
            if has_usage_table:
                try:
                    usage = usage_rows(tid)
                    obs_rows, partial_fees = usage.delivery_rows, usage.partial_fees
                except Exception:
                    obs_rows = []
            if not obs_rows:
                unknown_usage_tasks += 1
                unknown_cost_tasks += 1
                continue

            row_states = [_row_usage_state(row) for row in obs_rows]
            if all(state == "observed" for state, _, _ in row_states):
                observed_usage_tasks += 1
                measured_tokens_sum += sum(m for _, m, _ in row_states)
                cache_read_sum += sum(c for _, _, c in row_states)
            elif any(state in {"observed", "partial"} for state, _, _ in row_states):
                partial_usage_tasks += 1
                measured_tokens_sum += sum(m for state, m, _ in row_states if state in {"observed", "partial"})
                cache_read_sum += sum(c for state, _, c in row_states if state in {"observed", "partial"})
            else:
                unknown_usage_tasks += 1

            eq_vals = [cost_equivalent_units(row) for row in obs_rows]
            if all(v is not None for v in eq_vals):
                observed_equiv_tasks += 1
                cost_equivalent_sum += sum(int(v) for v in eq_vals if v is not None)
            eligible_cash = [reported_usage_cost(row) for row in usage.cost_rows]
            measured_cash = [cost for cost in eligible_cash if cost is not None]
            if not partial_fees and len(measured_cash) == len(usage.cost_rows) and all(
                    row["status"] == "OBSERVED" for row in usage.cost_rows):
                observed_cost_tasks += 1
            elif measured_cash or partial_fees:
                partial_cost_tasks += 1
            else:
                unknown_cost_tasks += 1
            cost_micro_sum += sum(measured_cash) + partial_fees

        usage_cov = (
            "observed" if observed_usage_tasks == attempt_count and partial_usage_tasks == 0 and unknown_usage_tasks == 0
            else "partial" if (observed_usage_tasks > 0 or partial_usage_tasks > 0)
            else "unknown"
        )
        cost_cov = (
            "observed" if observed_cost_tasks == attempt_count and partial_cost_tasks == 0 and unknown_cost_tasks == 0
            else "partial" if (observed_cost_tasks > 0 or partial_cost_tasks > 0)
            else "unknown"
        )
        deliveries.append({
            "goal_id": goal.id,
            "title": goal.title,
            "acceptance_basis": acceptance_basis,
            "attempt_count": attempt_count,
            "planning_attempts": planning_attempts,
            "review_attempts": review_attempts,
            "failed_attempts": failed_attempts,
            "rework_attempts": rework_attempts,
            "usage_coverage": usage_cov,
            "cost_coverage": cost_cov,
            "observed_usage_tasks": observed_usage_tasks,
            "partial_usage_tasks": partial_usage_tasks,
            "unknown_usage_tasks": unknown_usage_tasks,
            "total_tokens": measured_tokens_sum if usage_cov == "observed" else None,
            "measured_tokens": measured_tokens_sum if usage_cov != "unknown" else None,
            "cache_read_tokens": cache_read_sum if usage_cov != "unknown" else None,
            "cost_equivalent_tokens": (
                cost_equivalent_sum
                if not planning_read_failed and observed_equiv_tasks == attempt_count and observed_equiv_tasks > 0
                else None
            ),
            "cost_micro_units": cost_micro_sum if cost_cov == "observed" else None,
            "measured_cost_micro_units": cost_micro_sum if cost_cov != "unknown" else None,
            "wall_seconds": round(wall_seconds_sum, 3) if wall_observed > 0 else None,
        })

    accepted_count = len(deliveries)
    obs_deliv = [d for d in deliveries if d["total_tokens"] is not None]
    partial_deliv = [d for d in deliveries if d["usage_coverage"] == "partial"]
    measured_deliv = [d for d in deliveries if d["measured_tokens"] is not None]
    obs_eq_deliv = [d for d in deliveries if d["cost_equivalent_tokens"] is not None]
    obs_cost_deliv = [d for d in deliveries if d["cost_micro_units"] is not None]
    summary = {
        "accepted_goal_count": accepted_count,
        "observed_usage_deliveries": len(obs_deliv),
        "partial_usage_deliveries": len(partial_deliv),
        "observed_cost_deliveries": len(obs_cost_deliv),
        "usage_coverage": (
            "observed" if accepted_count and len(obs_deliv) == accepted_count and all(d["usage_coverage"] == "observed" for d in deliveries)
            else "partial" if measured_deliv
            else "unknown"
        ),
        "cost_coverage": (
            "observed" if accepted_count and len(obs_cost_deliv) == accepted_count and all(d["cost_coverage"] == "observed" for d in deliveries)
            else "partial" if any(d["measured_cost_micro_units"] is not None for d in deliveries)
            else "unknown"
        ),
        "avg_tokens_per_delivery": round(sum(d["total_tokens"] for d in obs_deliv) / len(obs_deliv), 2) if obs_deliv else None,
        "avg_measured_tokens_per_delivery": round(sum(d["measured_tokens"] for d in measured_deliv) / len(measured_deliv), 2) if measured_deliv else None,
        "avg_cost_equivalent_per_delivery": round(sum(d["cost_equivalent_tokens"] for d in obs_eq_deliv) / len(obs_eq_deliv), 2) if obs_eq_deliv else None,
        "avg_cost_micro_units_per_delivery": round(sum(d["cost_micro_units"] for d in obs_cost_deliv) / len(obs_cost_deliv), 2) if obs_cost_deliv else None,
        "total_attempts": sum(d["attempt_count"] for d in deliveries),
        "total_planning_attempts": sum(d["planning_attempts"] for d in deliveries),
        "total_failed_attempts": sum(d["failed_attempts"] for d in deliveries),
        "total_rework_attempts": sum(d["rework_attempts"] for d in deliveries),
        "total_review_attempts": sum(d["review_attempts"] for d in deliveries),
    }
    return deliveries, summary


def _empty_binding() -> dict[str, Any]:
    return {"task_count": 0, "success_count": 0, "total_tokens": 0,
            "cost_equivalent_tokens": 0, "total_wall_seconds": 0.0, "observations": 0, "unreconciled": 0}


def _window_tokens(
    task_store: TaskStore, window_id: str, usage_rows: Callable[[str], _ReportUsage],
) -> tuple[dict[str, dict[str, int]], dict[str, Any]]:
    """Keep recorded budget settlement separate from attributable raw counters."""
    from .usage_ledger import cost_equivalent_units

    try:
        tasks = task_store._conn.execute(
            "SELECT DISTINCT task_id FROM task_usage_observations WHERE window_id = ?",
            (window_id,),
        ).fetchall()
    except Exception:
        tasks = []
    totals: dict[str, dict[str, int]] = {}
    counters = {key: 0 for key in _USAGE_COUNTERS}
    for task in tasks:
        tid = task["task_id"]
        entry = totals[tid] = dict(raw=0, cost_equivalent=0, observations=0, unreconciled=0)
        for row in usage_rows(tid).window_rows:
            if row["status"] == "UNRECONCILED":
                entry["unreconciled"] += 1
            if row["status"] != "OBSERVED":
                continue
            entry["observations"] += 1
            for key in counters:
                count = int(row[key] or 0)
                counters[key] += count
                entry["raw"] += count
            entry["cost_equivalent"] += cost_equivalent_units(row) or 0
    unknown = sum(e["unreconciled"] for e in totals.values())
    if unknown:
        observed = any(e["observations"] for e in totals.values())
        return totals, {
            "raw_token_units": None, "raw_token_counters": dict.fromkeys(counters),
            "unreconciled_observation_count": unknown,
            "measured_raw_token_units": sum(counters.values()) if observed else None,
            "measured_raw_token_counters": counters if observed else None,
        }
    return totals, {"raw_token_units": sum(counters.values()), "raw_token_counters": counters}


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
    def amount(value: Any) -> str:
        return "UNKNOWN" if value is None else str(value)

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
    lines.append(f"- raw_token_units: {amount(window.get('raw_token_units', 0))}")
    counters = window.get("raw_token_counters") or {}
    lines.append("- raw_token_counters: " + ", ".join(
        f"{key}={amount(counters.get(key, 0))}" for key in (
            "input_units", "cache_read_units", "cache_write_units",
            "output_units", "reasoning_units")))
    lines.append(f"- observed_cost_micro_units: {window.get('observed_cost_micro_units', 0)}")
    if window.get("unreconciled_observation_count"):
        lines.append(f"- UNRECONCILED — excluded {window['unreconciled_observation_count']} observations. "
                     f"Attributable raw tokens = {amount(window['measured_raw_token_units'])}. "
                     "Observed units retain the recorded budget settlement.")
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
                f"{amount(agg.get('total_tokens', 0))} | "
                f"{amount(agg.get('cost_equivalent_tokens', 0))} | "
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
    lines.append(f"- avg_tokens_per_delivery: {amount(summary.get('avg_tokens_per_delivery'))}")
    lines.append(f"- avg_cost_equivalent_per_delivery: {amount(summary.get('avg_cost_equivalent_per_delivery'))}")
    lines.append(f"- avg_cost_micro_units_per_delivery: {amount(summary.get('avg_cost_micro_units_per_delivery'))}")
    if deliveries:
        lines.append("")
        lines.append("| goal | attempts | failed | rework | review | tokens | cost_micro_units | usage_cov | cost_cov |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for d in deliveries:
            lines.append(
                f"| {d.get('goal_id', '')} | {d.get('attempt_count', 0)} | {d.get('failed_attempts', 0)} | "
                f"{d.get('rework_attempts', 0)} | {d.get('review_attempts', 0)} | {amount(d.get('total_tokens'))} | "
                f"{amount(d.get('cost_micro_units'))} | {d.get('usage_coverage', 'unknown')} | {d.get('cost_coverage', 'unknown')} |"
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
