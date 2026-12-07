"""Per-agent profiles learned from real task outcomes (provider-free observation).

Each Binding pins one model behind one executor, so a profile keyed by binding_ref is a
(model x executor) profile: how often it succeeds, how it fails, how long a successful
turn takes and how many tokens it uses. Planning, policy and execution read these instead
of assuming every model behaves alike; e.g. a slow but productive model gets a longer turn.
"""

from __future__ import annotations

from datetime import datetime
import json
import math
import re
import threading
import time
from statistics import median
from typing import Any, Mapping, Sequence

from .model_availability import (EXECUTOR_TERMINATED, HOST_RETRY_CLASSES, HOST_VERSION_CHANGED,
                                 OWNER_WINDOW_POOL_MISROUTE, REVIEW_REFUSED_RE, external_termination,
                                 no_credits_error, provider_rate_limit_reply, transient_overload,
                                 UPSTREAM_CONNECTION, upstream_connection_failure)

from .durable_execution import DEFAULT_EXECUTOR_TIMEOUT_SECONDS, MAX_EXECUTOR_TIMEOUT_SECONDS
from .quota_guard import LIMIT_HIT
from .run_store import ORPHANED_PREPARATION
from .subscription_gateway import BLOCKED_CLASS

OK_STATUSES = frozenset({"READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE", "COMPLETED"})
# OpenCode's typed provider-side quota limit: capacity evidence, never a capability
# failure. Kept apart from the account's own quota answers, so it starts no hold.
PROVIDER_QUOTA_LIMIT = "provider_quota_limit"
# OpenCode reports EXECUTOR_RUNNING; native CLIs start right after WORKSPACE_READY.
_STARTS, _ENDS = ("EXECUTOR_RUNNING", "WORKSPACE_READY"), ("EXECUTOR_COMPLETED", "EXECUTOR_FINISHED")
MIN_SAMPLES = 2
MIN_REVIEW_ADJUDICATIONS = 5
MAX_REVIEW_FALSE_ACCEPT_RATE = 0.2
REVIEW_OUTCOMES = frozenset({"true_accept", "false_accept", "true_reject", "false_reject"})
RELIABILITY_HALF_LIFE_SECONDS = 72 * 3600

# Failures that say nothing about what the model can do, so they are neither an
# attempt nor a failure in its profile (the stored class names the cause):
# - HOST_RETRY_CLASSES (goal decision B): a stall with no output, an external kill,
#   a redeploy under the run. LIMIT_HIT: the account's quota/rate answer (429,
#   rate/usage limit, quota_exhausted), which holds the account instead.
# - ORPHANED_PREPARATION: interrupted before anything was dispatched.
# - Plumbing the host owns: a reviewer call that ended with no reply, a review the
#   router could not keep independent, a second dispatch the host refused, a failed
#   dispatch, an unconfirmed cleanup, a diff too large for the reviewer's packet,
#   and a CLI event line larger than the host's frame buffer (the frame limit is a
#   transport bound, not a judgement of the turn; runaway turns hit the event limit).
_RECLASSIFIED_EXECUTOR_CLASSES = frozenset({
    "codex_tool_launch_failed", "claude_code_tool_launch_failed", "auth_provider_route_failure",
})
_RECLASSIFIED_VALIDATION_DETAILS = frozenset({
    "functional_dependencies_unavailable", "model_review_input_mutation",
})
HOST_PLUMBING_CLASSES = _RECLASSIFIED_EXECUTOR_CLASSES | frozenset({
    ORPHANED_PREPARATION, "model_review_abandoned_no_reply", "review_not_independent",
    "ambiguous_external_operation", "executor_dispatch_failed", "cleanup_unconfirmed",
    "review_diff_too_large", "codex_frame_limit_exceeded", "claude_code_frame_limit_exceeded",
    "codex_stream_limit_exceeded", "claude_code_stream_limit_exceeded",
    # The host dispatched a binding the Owner's window never confirmed (2026-11-19, #1551 review).
    OWNER_WINDOW_POOL_MISROUTE,
    # The host refused a paid subscription behind a gateway before any model call (#1743).
    BLOCKED_CLASS,
    # Host-enforced OpenCode Server stream budget guards and transport plumbing (#1267, #1718).
    "stream_budget_abort_confirmed", "stream_budget_abort_unknown",
    "stream_budget_usage_unknown_before_dispatch", "stream_budget_exhausted_before_dispatch",
    "server_budget_snapshot_unavailable", "server_budget_snapshot_invalid",
    "server_transport_failed", "server_transport_internal_failure",
    "server_session_error", "server_role_deadline_exceeded",
    "server_event_too_large", "server_event_disconnected", "server_event_connect_failed",
    "server_event_content_type_invalid", "server_event_malformed", "server_event_shape_invalid",
    "server_connected_event_missing", "server_http_request_failed", "server_http_status_invalid",
    "server_json_too_large", "server_json_malformed", "server_json_content_type_invalid",
    "server_empty_response_expected", "server_request_path_invalid", "server_request_too_large",
    "server_redirect_forbidden", "server_endpoint_not_loopback", "server_process_start_failed",
    "server_process_exited_before_health", "server_health_timeout", "server_model_provider_required"})
_NONZERO_EXIT = re.compile(r"opencode_nonzero:exit=(\d+)")

# Execution-reliability tracking (#1890), keyed by binding and task kind from the
# same task rows capability reads. These classes never judge the model, so they
# stay capability-neutral below, but a binding that only ever produces them never
# returned a usable answer: routing needs to stop treating it as a clean unproven
# route. No-reply/abandoned reviewer calls, host retry and plumbing classes,
# entitlement answers, transport and dispatch failures are non-completions; a
# finished attempt — success, a real model failure, a refusal, a REJECT review
# (reclassified to COMPLETED above) — is a completed execution. Provider capacity
# answers (quota/rate limits, overload, billing) say nothing about the route's
# reliability and count as neither.
RELIABILITY_WINDOW = 10
# Over this many consecutive non-completions (recency-weighted, newest first), a
# binding is not a clean unproven route for the kind: it may only be explored
# under the exploration budget, with a backoff that grows with the streak.
RELIABILITY_MAX_STREAK = 3
RELIABILITY_MIN_SAMPLE = 3
# Over this share of non-completions in the recent window, the binding is not
# clean unproven for the kind even without a long consecutive streak.
RELIABILITY_NONCOMPLETION_RATIO = .8
# Functional validation that failed before judging the model's patch: the attempt was
# prepared on a base other than the contract's (#1526 host bug), outside the worktree
# root, or the host could not read its own contract or observation.
HOST_VALIDATION_DETAILS = _RECLASSIFIED_VALIDATION_DETAILS | frozenset({
    "functional_base_mismatch",
    "functional_worktree_root_required",
    "functional_check_not_run",
})
HOST_VALIDATION_PREFIXES = ("functional_contract_", "functional_observation_failed:")

# The stored classes an execution can end with without the route ever answering:
# host retry/plumbing classes, entitlement answers and transport/dispatch
# failures (#1890, see RELIABILITY_WINDOW above for how they are used).
EXECUTION_NONCOMPLETION_CLASSES = (
    HOST_PLUMBING_CLASSES
    | HOST_RETRY_CLASSES
    | HOST_VALIDATION_DETAILS
    | frozenset({EXECUTOR_TERMINATED, HOST_VERSION_CHANGED, UPSTREAM_CONNECTION})
)


def neutral_failure(classification: str, detail: str) -> str:
    """The host-side cause of a failure that is no capability evidence, or ''.

    Model failures keep counting: a failed check, a missing implementation, a patch
    that breaks hygiene, a turn that ended with no product change, a timeout.
    """
    classification = (classification or "").strip()
    detail = (detail or "").strip()
    lowered = classification.lower()
    if lowered in HOST_RETRY_CLASSES or lowered in HOST_PLUMBING_CLASSES:
        return lowered
    if lowered == "functional_check_not_run":
        return "functional_check_not_run"
    if lowered.startswith("model_review_abandoned_no_reply"):
        return "model_review_abandoned_no_reply"
    if REVIEW_REFUSED_RE.search(f"{classification} {detail}"):
        return "review_refused_by_upstream"
    if LIMIT_HIT.search(lowered):
        return "quota_or_rate_limit"
    if upstream_connection_failure(classification, detail):
        return UPSTREAM_CONNECTION
    if lowered == "executor_nonzero":
        if provider_rate_limit_reply(detail):
            return "quota_or_rate_limit"
        exit_code = _NONZERO_EXIT.match(detail)
        if exit_code and external_termination(int(exit_code.group(1))):
            return EXECUTOR_TERMINATED  # logoff/shutdown or a closed console ended the CLI
    if lowered == "deterministic_validation_failure":
        head = detail.split("\n", 1)[0]
        if head == "functional_observation_failed:artifact_path_outside_allowlist":
            return ""  # the patch left its approved scope: the attempt's own doing
        if head in HOST_VALIDATION_DETAILS or head.startswith(HOST_VALIDATION_PREFIXES):
            return head.split(":", 1)[0]
    return ""


def _seconds(start: str, end: str) -> float | None:
    try:
        parse = lambda value: datetime.fromisoformat(value.replace("Z", "+00:00"))
        delta = (parse(end) - parse(start)).total_seconds()
    except (TypeError, ValueError):
        return None
    return delta if delta >= 0 else None


def _p90(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, math.ceil(0.9 * len(ordered)) - 1)]


def _recency_weight(updated_at: Any, now_ts: float) -> float:
    """Exponential time decay weight (72h half-life) so stale failures fade cleanly."""
    if not isinstance(updated_at, str) or not updated_at:
        return 1.0
    try:
        ts = datetime.fromisoformat(updated_at.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 1.0
    return 0.5 ** (max(0.0, now_ts - ts) / RELIABILITY_HALF_LIFE_SECONDS)


def _execution_reliability(profile: dict[str, Any], kind: Any, status: str, classification: str,
                           detail: str, weight: float, refused: bool = False) -> None:
    """One task row's contribution to the binding's execution reliability for its kind.

    Completed executions (successes, real model failures, refusals) and the
    no-reply/transport/dispatch classes above count; provider capacity answers
    (quota/rate limits, overload, billing) and unfinished tasks count as neither.
    Rows arrive newest-first, so the consecutive streak resets at the first
    completed execution met, which is the newest one.
    """
    if not isinstance(kind, str) or not kind:
        return
    if status in OK_STATUSES or refused:
        outcome = "completed"
    elif status != "FAILED":
        return  # unfinished rows carry no outcome
    elif classification == PROVIDER_QUOTA_LIMIT:
        return  # provider capacity answer: no evidence about the route answering
    elif (classification in EXECUTION_NONCOMPLETION_CLASSES
          or classification.startswith(("model_unavailable", "model_review_abandoned_no_reply"))
          or upstream_connection_failure(classification, detail)):
        outcome = "non_completion"
    else:
        neutral = neutral_failure(classification, detail)
        if neutral == "quota_or_rate_limit":
            return  # capacity or the account's answer: no evidence about the route answering
        outcome = "non_completion" if neutral else "completed"
    reliability = profile["_reliability"].setdefault(
        kind, {"completed": 0, "non_completions": 0, "_recent_completed": 0.0, "_recent_non_completions": 0.0,
               "consecutive_non_completions": 0, "_streak_done": False})
    reliability["completed" if outcome == "completed" else "non_completions"] += 1
    recent_key = "_recent_completed" if outcome == "completed" else "_recent_non_completions"
    if reliability["_recent_completed"] + reliability["_recent_non_completions"] < RELIABILITY_WINDOW:
        reliability[recent_key] += weight
    if outcome == "completed":
        reliability["_streak_done"] = True  # streak counts only the newest rows
    elif not reliability["_streak_done"]:
        reliability["consecutive_non_completions"] += 1


def _finalize_reliability(profile: dict[str, Any]) -> None:
    """Publish per-kind execution reliability: totals, recency-weighted window and streak."""
    tracked = profile.pop("_reliability")
    if not tracked:
        return
    published = {}
    for kind, row in tracked.items():
        recent_completed = round(row["_recent_completed"], 4)
        recent_non = round(row["_recent_non_completions"], 4)
        sample = recent_completed + recent_non
        published[kind] = {
            "completed": row["completed"], "non_completions": row["non_completions"],
            "consecutive_non_completions": row["consecutive_non_completions"],
            "recent_completed": recent_completed, "recent_non_completions": recent_non,
            "recent_non_completion_ratio": round(recent_non / sample, 4) if sample else None,
            # A completed execution restores eligibility: only an unbroken streak of
            # non-completions (by count, or by share of the recent window) keeps the
            # route unreliable (#1890: explore with backoff until it completes once).
            "reliable": not (
                row["consecutive_non_completions"] > RELIABILITY_MAX_STREAK
                or (row["consecutive_non_completions"] > 0 and sample >= RELIABILITY_MIN_SAMPLE
                    and recent_non >= RELIABILITY_NONCOMPLETION_RATIO * sample))}
    profile["execution_reliability"] = published


def compute_agent_profiles(store: Any, *, limit: int = 500, now: float | None = None) -> dict[str, dict[str, Any]]:
    """Profiles for the most recent ``limit`` model-backed tasks, keyed by binding_ref."""
    return _compute_agent_profiles(store, limit=limit, now=now, reclassify=True)


def _artifact_producer(payload: Mapping[str, Any]) -> tuple[str, str]:
    producer = payload.get("producer")
    if isinstance(producer, Mapping):
        ptask = str(producer.get("task_id") or payload.get("producer_task_id") or "")
        pexec = str(producer.get("execution_id") or payload.get("producer_execution_id") or "")
        return ptask, pexec
    return str(payload.get("producer_task_id") or ""), str(payload.get("producer_execution_id") or "")


def _review_adjudications(
    conn: Any, review_rows: Sequence[Any], ids: Sequence[str]
) -> dict[str, str]:
    """Derive deterministic review quality outcomes from recorded host facts (#1908).

    Returns ``task_id -> outcome`` in ``REVIEW_OUTCOMES`` using:
    1. Explicit ``ReviewAdjudication`` evidence rows;
    2. Deterministic correlation with ``ArtifactInput`` (``producer.task_id`` /
       ``producer.execution_id``), ``FunctionalValidation``, ``ReviewRepair``
       (linked by ``review_task_id`` or producer), and non-empty ``task_changed_files``.
    Unadjudicated valid review replies are omitted (remain unadjudicated).
    """
    adjudicated: dict[str, str] = {}
    if not review_rows:
        return adjudicated
    marks = ",".join("?" * len(ids))
    # 1. Explicit ReviewAdjudication evidence rows (including calibration & CI/revert records).
    explicit_adjudicated: dict[str, str] = {}
    for row in conn.execute(
        f"SELECT task_id, detail FROM task_evidence WHERE category='ReviewAdjudication' AND task_id IN ({marks}) ORDER BY rowid",
        ids,
    ):
        try:
            payload = json.loads(row["detail"] or "{}")
        except (ValueError, TypeError):
            payload = {}
        target = str(payload.get("task_id") or row["task_id"])
        outcome = str(payload.get("outcome") or "").lower()
        if target in ids and outcome in REVIEW_OUTCOMES:
            adjudicated[target] = outcome
            explicit_adjudicated[target] = outcome

    # 2. Deterministic inference from ArtifactInput + ReviewRepair + FunctionalValidation.
    inputs: dict[str, tuple[str, str]] = {}
    for row in conn.execute(
        f"SELECT task_id, detail FROM task_evidence WHERE category='ArtifactInput' AND task_id IN ({marks})",
        ids,
    ):
        try:
            payload = json.loads(row["detail"] or "{}")
        except (ValueError, TypeError):
            continue
        ptask, pexec = _artifact_producer(payload)
        if ptask:
            inputs[row["task_id"]] = (ptask, pexec)

    if not inputs:
        return adjudicated

    producer_ids = sorted({pt for pt, _ in inputs.values()})
    pmarks = ",".join("?" * len(producer_ids))
    failed_validations: set[tuple[str, str]] = set()
    for row in conn.execute(
        f"SELECT task_id, detail FROM task_evidence WHERE category='FunctionalValidation' AND task_id IN ({pmarks})",
        producer_ids,
    ):
        try:
            payload = json.loads(row["detail"] or "{}")
        except (ValueError, TypeError):
            continue
        if payload.get("passed") is False:
            failed_validations.add((row["task_id"], str(payload.get("execution_id") or "")))

    # All reviews pointing to the same producers (to correlate same-head vs post-fix verdicts).
    all_reviews: list[dict[str, Any]] = []
    for row in conn.execute(
        "SELECT e.task_id, e.detail, t.status, t.failure_classification, t.rowid "
        "FROM task_evidence e JOIN tasks t ON t.id = e.task_id "
        "WHERE e.category='ArtifactInput' ORDER BY t.rowid",
    ):
        try:
            payload = json.loads(row["detail"] or "{}")
        except (ValueError, TypeError):
            continue
        ptask, pexec = _artifact_producer(payload)
        if ptask not in producer_ids:
            continue
        clf = (row["failure_classification"] or "").lower()
        if row["status"] in OK_STATUSES:
            verdict = "accept"
        elif row["status"] == "FAILED" and clf == "model_review_rejected":
            verdict = "reject"
        else:
            verdict = ""
        if verdict:
            all_reviews.append({
                "task_id": row["task_id"], "ptask": ptask, "pexec": pexec,
                "verdict": verdict, "rowid": row["rowid"],
            })

    # ReviewRepair lives on the repair task (with review_task_id + producer) in production,
    # or on the producer task itself in legacy fixtures.
    repairs_by_review: dict[str, list[tuple[str, set[str]]]] = {}
    repairs_by_producer: dict[str, list[tuple[str, set[str]]]] = {}
    repair_task_ids: set[str] = set(producer_ids)
    for row in conn.execute(
        "SELECT task_id, detail FROM task_evidence WHERE category='ReviewRepair' ORDER BY rowid",
    ):
        try:
            payload = json.loads(row["detail"] or "{}")
        except (ValueError, TypeError):
            continue
        rev_tid = str(payload.get("review_task_id") or "")
        rptask, _ = _artifact_producer(payload)
        if rev_tid not in ids and row["task_id"] not in producer_ids and rptask not in producer_ids:
            continue
        paths = {str(f.get("path") or "") for f in (payload.get("findings") or []) if isinstance(f, dict) and f.get("path")}
        repair_task_ids.add(row["task_id"])
        if rev_tid:
            repairs_by_review.setdefault(rev_tid, []).append((row["task_id"], paths))
        owner_ptask = rptask or (row["task_id"] if row["task_id"] in producer_ids else "")
        if owner_ptask:
            repairs_by_producer.setdefault(owner_ptask, []).append((row["task_id"], paths))

    rmarks = ",".join("?" * len(repair_task_ids))
    changed_by_task: dict[str, set[str]] = {}
    for row in conn.execute(
        f"SELECT task_id, path FROM task_changed_files WHERE task_id IN ({rmarks})",
        sorted(repair_task_ids),
    ):
        changed_by_task.setdefault(row["task_id"], set()).add(row["path"])

    ok_repair_tasks: set[str] = set()
    for row in conn.execute(
        f"SELECT id, status FROM tasks WHERE id IN ({rmarks})",
        sorted(repair_task_ids),
    ):
        if row["status"] in OK_STATUSES:
            ok_repair_tasks.add(row["id"])

    by_producer: dict[str, list[dict[str, Any]]] = {}
    for item in all_reviews:
        by_producer.setdefault(item["ptask"], []).append(item)

    def _has_verified_repair(review_tid: str, ptask: str, rowid: int, pexec: str) -> bool:
        siblings = by_producer.get(ptask, [])
        has_later_accept = any(
            s["pexec"] != pexec and s["verdict"] == "accept" and s["rowid"] > rowid
            for s in siblings
        )
        candidates = repairs_by_review.get(review_tid)
        if candidates is None:
            if not has_later_accept:
                return False
            candidates = repairs_by_producer.get(ptask, [])
        for repair_tid, finding_paths in candidates:
            changed = changed_by_task.get(repair_tid, set())
            if not changed:
                continue
            if finding_paths and not (finding_paths & changed):
                continue
            if repair_tid in ok_repair_tasks:
                return True
        return False

    for row in review_rows:
        tid = row["id"]
        if tid in adjudicated or tid not in inputs:
            continue
        ptask, pexec = inputs[tid]
        status = row["status"]
        clf = (row["failure_classification"] or "").lower()
        is_accept = status in OK_STATUSES
        is_reject = status == "FAILED" and clf == "model_review_rejected"
        siblings = by_producer.get(ptask, [])
        if is_accept:
            if (ptask, pexec) in failed_validations:
                adjudicated[tid] = "false_accept"
                continue
            same_head_rejects = [
                s for s in siblings
                if s["task_id"] != tid and s["pexec"] == pexec and s["verdict"] == "reject"
            ]
            if any(
                explicit_adjudicated.get(s["task_id"]) == "true_reject"
                or _has_verified_repair(s["task_id"], ptask, s["rowid"], pexec)
                for s in same_head_rejects
            ):
                adjudicated[tid] = "false_accept"
        elif is_reject:
            # True REJECT requires objective repair/diff evidence matching findings (never empty diffs).
            if _has_verified_repair(tid, ptask, row["rowid"], pexec):
                adjudicated[tid] = "true_reject"
            # Never manufacture false_reject from an unadjudicated sibling ACCEPT; require
            # explicit true_accept adjudication on the exact same producer execution.
            elif (
                (ptask, pexec) not in failed_validations
                and (ptask, "") not in failed_validations
                and any(
                    s["task_id"] != tid and s["pexec"] == pexec
                    and explicit_adjudicated.get(s["task_id"]) == "true_accept"
                    for s in siblings
                )
            ):
                adjudicated[tid] = "false_reject"
    return adjudicated


def _empty_quality() -> dict[str, Any]:
    return {"adjudicated": 0, "agreed": 0, "true_accept": 0, "false_accept": 0,
            "true_reject": 0, "false_reject": 0, "accuracy": None, "false_accept_rate": None}


def _finalize_quality(counts: Mapping[str, Any]) -> dict[str, Any]:
    adj = int(counts.get("adjudicated", 0))
    agreed = int(counts.get("true_accept", 0)) + int(counts.get("true_reject", 0))
    fa = int(counts.get("false_accept", 0))
    return {
        "adjudicated": adj,
        "agreed": agreed,
        "true_accept": int(counts.get("true_accept", 0)),
        "false_accept": fa,
        "true_reject": int(counts.get("true_reject", 0)),
        "false_reject": int(counts.get("false_reject", 0)),
        "accuracy": round(agreed / adj, 4) if adj else None,
        "false_accept_rate": round(fa / adj, 4) if adj else None,
    }


def _compute_agent_profiles(store: Any, *, limit: int, now: float | None,
                            reclassify: bool) -> dict[str, dict[str, Any]]:
    now_ts = time.time() if now is None else float(now)
    conn = store._conn
    tasks = conn.execute(
        "SELECT rowid, id, binding_ref, executor_kind, status, failure_classification, failure_detail, updated_at FROM tasks "
        "WHERE binding_ref <> '' ORDER BY updated_at DESC, rowid DESC LIMIT ?", (limit,)).fetchall()
    if not tasks:
        return {}
    ids = [row["id"] for row in tasks]
    marks = ",".join("?" * len(ids))
    spans: dict[str, list[str]] = {}
    for row in conn.execute(f"SELECT task_id, type, timestamp FROM task_events WHERE task_id IN ({marks}) "
                            "AND type IN (?, ?, ?, ?) ORDER BY seq", [*ids, *_STARTS, *_ENDS]):
        span = spans.setdefault(row["task_id"], ["", ""])
        if row["type"] in _STARTS and not span[0]:
            span[0] = row["timestamp"]
        elif row["type"] in _ENDS:
            span[1] = row["timestamp"]
    tokens: dict[str, int] = {}
    for row in conn.execute(
            f"SELECT task_id, SUM(COALESCE(input_units,0) + COALESCE(output_units,0)) AS units "
            f"FROM task_usage_observations WHERE status = 'OBSERVED' AND task_id IN ({marks}) GROUP BY task_id", ids):
        tokens[row["task_id"]] = int(row["units"] or 0)
    # Native CLIs keep budget usage UNKNOWN (no reasoning/cost figures), but their completion event
    # carries the token counts they did report; profiles use those for comparison only.
    for row in conn.execute(f"SELECT task_id, metadata FROM task_events WHERE type = 'EXECUTOR_COMPLETED' "
                            f"AND task_id IN ({marks})", ids):
        if row["task_id"] in tokens:
            continue
        try:
            usage = json.loads(row["metadata"] or "{}").get("token_usage")
        except (ValueError, AttributeError):
            usage = None
        if isinstance(usage, dict):
            counts = [usage.get(key) for key in ("input_tokens", "output_tokens")]
            if all(type(value) is int and value >= 0 for value in counts):
                tokens[row["task_id"]] = sum(counts)

    traits, contents, task_kinds = {}, {}, {}
    for row in conn.execute(f"SELECT task_id, metadata FROM task_events WHERE type = 'MODEL_SELECTED' "
                            f"AND task_id IN ({marks}) ORDER BY seq", ids):
        try:
            data = json.loads(row["metadata"] or "{}")
            task_kinds[row["task_id"]] = data.get("kind")
            contents[row["task_id"]] = data.get("content_class", data.get("kind", "code"))
            if data.get("kind") and type(data.get("difficulty")) is int:
                traits[row["task_id"]] = f"{data['kind']}:{data['difficulty']}"
        except (ValueError, AttributeError):
            continue
    refused_tasks = {row["task_id"] for row in conn.execute(
        f"SELECT DISTINCT task_id FROM task_events WHERE type='MODEL_REFUSED' AND task_id IN ({marks})", ids)}
    review_rows = [row for row in tasks if task_kinds.get(row["id"]) == "review"]
    review_adjudications = _review_adjudications(conn, review_rows, ids) if reclassify else {}
    grouped: dict[str, dict[str, Any]] = {}
    # Rows are newest-first (ORDER BY updated_at DESC, rowid DESC above), so the
    # reliability counters a task updates always describe the attempts newer than it.
    for row in tasks:
        profile = grouped.setdefault(row["binding_ref"], {
            "binding_ref": row["binding_ref"], "executor_kind": row["executor_kind"], "attempts": 0,
            "ok": 0, "failed": 0, "timeouts": 0, "rate_limited": 0, "failure_kinds": {}, "observed_tokens": 0,
            "failure_attribution": {"capability": 0, "upstream": 0, "executor": 0},
            "review_reliability": {"attempts": 0, "ok": 0, "rate": None},
            "review_quality": _empty_quality(),
            "_recent_attempts": 0.0, "_recent_ok": 0.0,
            "_ok_seconds": [], "_timeout_seconds": [], "_ok_tokens": [], "_reliability": {}})
        attribution = profile["failure_attribution"]
        weight = _recency_weight(row["updated_at"], now_ts)
        status = row["status"]
        classification = (row["failure_classification"] or "").lower()
        span = spans.get(row["id"], ["", ""])
        seconds = _seconds(span[0], span[1]) if span[0] and span[1] else None
        if classification.startswith("model_unavailable"):
            _execution_reliability(profile, task_kinds.get(row["id"]), status, classification,
                                   row["failure_detail"] or "", weight)
            if status == "FAILED":
                attribution["executor"] += 1
            continue  # entitlement and transient dispatch errors are not capability evidence
        if classification in {EXECUTOR_TERMINATED, HOST_VERSION_CHANGED}:
            _execution_reliability(profile, task_kinds.get(row["id"]), status, classification,
                                   row["failure_detail"] or "", weight)
            if status == "FAILED":
                attribution["executor"] += 1
            continue  # the machine stopped the agent (shutdown, closed console, redeploy): no evidence
        if status == "FAILED" and transient_overload(classification, row["failure_detail"] or ""):
            # Provider capacity is availability evidence, never capability evidence.
            profile["overloaded"] = profile.get("overloaded", 0) + 1
            attribution["upstream"] += 1
            continue
        if status == "FAILED" and classification == PROVIDER_QUOTA_LIMIT:
            # Provider-side capacity, seen before any capability was exercised:
            # keep only the tokens the attempt already spent.
            profile["observed_tokens"] += tokens.get(row["id"], 0)
            profile["provider_quota_limited"] = profile.get("provider_quota_limited", 0) + 1
            attribution["upstream"] += 1
            continue
        detail = row["failure_detail"] or ""
        if (status == "FAILED" and classification.split(":", 1)[0] == "quota_exhausted"
                and (no_credits_error(detail)
                     or "status=402" in detail.partition("message=")[0].split())):
            # Billing refusal is availability evidence. Preserve measured usage,
            # but exclude it before capability, content and difficulty counts.
            # Only the diagnostic's status field, not a quoted message, proves 402.
            profile["observed_tokens"] += tokens.get(row["id"], 0)
            profile["billing_refused"] = profile.get("billing_refused", 0) + 1
            attribution["upstream"] += 1
            continue
        # A valid REJECT completes the reviewer's job; implementation attribution is separate.
        if (reclassify and status == "FAILED" and classification == "model_review_rejected"
                and task_kinds.get(row["id"]) == "review"):
            status = "COMPLETED"
        neutral = "" if status in OK_STATUSES else neutral_failure(classification, detail)
        if not reclassify and neutral in (_RECLASSIFIED_EXECUTOR_CLASSES | _RECLASSIFIED_VALIDATION_DETAILS):
            neutral = ""
        _execution_reliability(profile, task_kinds.get(row["id"]), status, classification, detail, weight,
                               refused=row["id"] in refused_tasks or classification in {"model_refused", "no_willing_model"})
        if neutral:
            # Host, quota or plumbing failure: keep the tokens it spent and the cause,
            # never an attempt or a failure of this model (nor a content/difficulty count).
            profile["observed_tokens"] += tokens.get(row["id"], 0)
            causes = profile.setdefault("neutral_failures", {})
            causes[neutral] = causes.get(neutral, 0) + 1
            if neutral in {"quota_or_rate_limit", UPSTREAM_CONNECTION, "review_refused_by_upstream"}:
                attribution["upstream"] += 1
                if neutral == "quota_or_rate_limit":
                    profile["rate_limited"] += 1  # availability evidence, still shown
            else:
                attribution["executor"] += 1
            continue
        content = contents.get(row["id"], "code")
        refused = row["id"] in refused_tasks or classification in {"model_refused", "no_willing_model"}
        if refused or status in OK_STATUSES or status == "FAILED":
            evidence = profile.setdefault("content_attempts", {}).setdefault(content, {"attempts": 0, "refusals": 0})
            evidence["attempts"] += 1
            evidence["refusals"] += int(refused)
        if refused:
            profile["observed_tokens"] += tokens.get(row["id"], 0)
            profile["refusal_tokens"] = profile.get("refusal_tokens", 0) + tokens.get(row["id"], 0)
            continue  # refusal is willingness evidence, never capability failure
        if any(code in classification for code in ("protocol", "malformed_tool", "tool_call")):
            profile["tool_errors"] = profile.get("tool_errors", 0) + 1
        if row["id"] in traits and (status in OK_STATUSES or status == "FAILED"):
            trait_key = traits[row["id"]]
            is_review_trait = trait_key.startswith("review:")
            bucket = profile.setdefault("task_buckets", {}).setdefault(trait_key, {
                "attempts": 0, "ok": 0, "timeouts": 0, "_recent_attempts": 0.0, "_recent_ok": 0.0,
                "_seconds": [], "_tokens": [],
                **({"quality": _empty_quality()} if is_review_trait else {}),
            })
            bucket["attempts"] += 1
            bucket["ok"] += int(status in OK_STATUSES)
            bucket["_recent_attempts"] += weight
            if status in OK_STATUSES:
                bucket["_recent_ok"] += weight
            bucket["timeouts"] += int("timeout" in classification)
            if seconds is not None and status in OK_STATUSES:
                bucket["_seconds"].append(seconds)
            if row["id"] in tokens and status in OK_STATUSES:
                bucket["_tokens"].append(tokens[row["id"]])
            if is_review_trait:
                profile["review_reliability"]["attempts"] += 1
                profile["review_reliability"]["ok"] += int(status in OK_STATUSES)
                adj_outcome = review_adjudications.get(row["id"])
                if adj_outcome in REVIEW_OUTCOMES:
                    for target in (bucket["quality"], profile["review_quality"]):
                        target["adjudicated"] += 1
                        target[adj_outcome] += 1
                        if adj_outcome in ("true_accept", "true_reject"):
                            target["agreed"] += 1
        if status in OK_STATUSES or status == "FAILED":
            profile["observed_tokens"] += tokens.get(row["id"], 0)
        if status in OK_STATUSES:
            profile["attempts"] += 1
            profile["ok"] += 1
            profile["_recent_attempts"] += weight
            profile["_recent_ok"] += weight
            if seconds is not None:
                profile["_ok_seconds"].append(seconds)
            if row["id"] in tokens:
                profile["_ok_tokens"].append(tokens[row["id"]])
        elif status == "FAILED":
            profile["attempts"] += 1
            profile["failed"] += 1
            profile["_recent_attempts"] += weight
            attribution["capability"] += 1
            kind = classification.split(":")[0] or "unknown"
            profile["failure_kinds"][kind] = profile["failure_kinds"].get(kind, 0) + 1
            if "timeout" in classification:
                profile["timeouts"] += 1
                if seconds is not None:
                    profile["_timeout_seconds"].append(seconds)
            if "rate" in classification or "429" in classification or "quota" in classification:
                profile["rate_limited"] += 1
    for profile in grouped.values():
        profile["refusal_rates"] = {content: evidence["refusals"] / evidence["attempts"]
                                     for content, evidence in profile.get("content_attempts", {}).items()}
        profile["tool_reliability"] = 1 - profile.get("tool_errors", 0) / max(1, profile["attempts"])
        for key, bucket in profile.get("task_buckets", {}).items():
            values = bucket.pop("_seconds")
            bucket["success_rate"] = bucket["ok"] / bucket["attempts"]
            ra = bucket.pop("_recent_attempts")
            ro = bucket.pop("_recent_ok")
            bucket["recent_attempts"] = round(ra, 4)
            bucket["recent_ok"] = round(ro, 4)
            bucket["recent_success_rate"] = round(ro / ra, 4) if ra > 0 else None
            bucket["median_ok_seconds"] = median(values) if values else None
            bucket_tokens = bucket.pop("_tokens")
            bucket["median_ok_tokens"] = median(bucket_tokens) if bucket_tokens else None
            if key.startswith("review:"):
                bucket["reliability"] = {
                    "attempts": bucket["attempts"],
                    "ok": bucket["ok"],
                    "rate": round(bucket["ok"] / bucket["attempts"], 4) if bucket["attempts"] else None,
                }
                bucket["quality"] = _finalize_quality(bucket.get("quality") or {})
        rel = profile["review_reliability"]
        rel["rate"] = round(rel["ok"] / rel["attempts"], 4) if rel["attempts"] else None
        profile["review_quality"] = _finalize_quality(profile["review_quality"])
        ok_seconds, ok_tokens = profile.pop("_ok_seconds"), profile.pop("_ok_tokens")
        timeout_seconds = profile.pop("_timeout_seconds")
        ra = profile.pop("_recent_attempts")
        ro = profile.pop("_recent_ok")
        profile["recent_attempts"] = round(ra, 4)
        profile["recent_ok"] = round(ro, 4)
        profile["recent_success_rate"] = round(ro / ra, 4) if ra > 0 else None
        profile["failure_kinds"] = dict(sorted(profile["failure_kinds"].items(), key=lambda kv: -kv[1])[:4])
        profile["success_rate"] = round(profile["ok"] / profile["attempts"], 2) if profile["attempts"] else None
        profile["median_ok_seconds"] = round(median(ok_seconds)) if ok_seconds else None
        profile["p90_ok_seconds"] = round(_p90(ok_seconds)) if ok_seconds else None
        profile["median_ok_tokens"] = round(median(ok_tokens)) if ok_tokens else None
        profile["recommended_timeout_seconds"] = _recommend_timeout(ok_seconds, timeout_seconds)
        _finalize_reliability(profile)
    return grouped


def tier_report(store: Any, kinds: tuple[str, ...] = ("code", "review")) -> dict[str, Any]:
    """Read-only before/after evidence for the latest 500 model-backed tasks.

    Each binding maps to kind:difficulty buckets (levels 1..5), with attempts,
    ok and the tier resolved by the routing capability resolver on each side.
    Tiers use measured evidence and the resolver's default fallback, without
    Owner overrides or benchmark priors. No cached profiles or stored rows change.
    """
    from .routing_capabilities import tier_detail

    now = time.time()
    before = _compute_agent_profiles(store, limit=500, now=now, reclassify=False)
    after = compute_agent_profiles(store, now=now)
    report = {}
    for binding in sorted(before.keys() | after.keys()):
        buckets = {}
        for kind in kinds:
            for difficulty in range(1, 6):
                key = f"{kind}:{difficulty}"
                sides = {}
                for name, profiles in (("before", before), ("after", after)):
                    profile = profiles.get(binding, {})
                    bucket = profile.get("task_buckets", {}).get(key, {})
                    resolved = tier_detail(binding, profile, kind, difficulty)
                    entry = {"attempts": bucket.get("attempts", 0), "ok": bucket.get("ok", 0),
                             "tier": resolved["tier"]}
                    if kind == "review":
                        entry["reliability"] = bucket.get("reliability", {
                            "attempts": bucket.get("attempts", 0),
                            "ok": bucket.get("ok", 0),
                            "rate": round(bucket["ok"] / bucket["attempts"], 4) if bucket.get("attempts") else None,
                        })
                        entry["quality"] = bucket.get("quality", _empty_quality())
                    sides[name] = entry
                buckets[key] = sides
        report[binding] = buckets
    return report


def _recommend_timeout(ok_seconds: list[float], timeout_seconds: list[float]) -> int | None:
    """A turn limit that fits how long this agent actually needs, within the host bounds."""
    if len(ok_seconds) >= MIN_SAMPLES:
        wanted = math.ceil(_p90(ok_seconds) * 1.4)
    elif timeout_seconds:
        # Only ever cut off: give it the longest turn the host allows.
        wanted = MAX_EXECUTOR_TIMEOUT_SECONDS
    else:
        return None
    return max(DEFAULT_EXECUTOR_TIMEOUT_SECONDS, min(wanted, MAX_EXECUTOR_TIMEOUT_SECONDS))


MIN_ROUTING_ATTEMPTS = 3


def best_pairing(profiles: dict[str, dict[str, Any]], chosen: str, siblings: list[str]) -> str:
    """Among bindings of the same model on different executors, the one real runs favour.

    A sibling replaces the chosen binding only with enough evidence: at least
    MIN_ROUTING_ATTEMPTS finished attempts and a higher success rate, or the same rate
    and a faster typical successful turn than the chosen binding's own record. Until the
    chosen binding has that much evidence too, the configured choice stands.
    """
    def score(binding: str) -> tuple[float, float] | None:
        profile = profiles.get(binding)
        if not profile or profile.get("attempts", 0) < MIN_ROUTING_ATTEMPTS or profile.get("success_rate") is None:
            return None
        return (profile["success_rate"], -(profile.get("median_ok_seconds") or float("inf")))
    best, best_score = chosen, score(chosen)
    if best_score is None:
        return chosen
    for sibling in siblings:
        candidate = score(sibling)
        if candidate is not None and candidate > best_score:
            best, best_score = sibling, candidate
    return best


_CACHE_SECONDS = 60.0
_cache_lock = threading.Lock()


def cached_agent_profiles(store: Any) -> dict[str, dict[str, Any]]:
    """Profiles recomputed at most once a minute per store."""
    now = time.monotonic()
    with _cache_lock:
        cached = getattr(store, "_agent_profile_cache", None)
    if cached is None or now - cached[0] > _CACHE_SECONDS:
        cached = (now, compute_agent_profiles(store, limit=500))
        with _cache_lock:
            store._agent_profile_cache = cached
    return cached[1]


def recommended_timeout_seconds(store: Any, binding_ref: str) -> int | None:
    """Learned turn limit for one binding (from the cached profiles)."""
    if not binding_ref:
        return None
    return cached_agent_profiles(store).get(binding_ref, {}).get("recommended_timeout_seconds")
