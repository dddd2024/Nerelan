"""Check subscription quota before dispatch, not after a run fails (P0-3).

For a binding on a subscription account (Codex / Claude Code login), the host compares
what the account's windows have left with what this binding's tasks typically use:

* ``switch`` - the limit is reached, or even the optimistic estimate cannot fit the next
  task: an agent-team role moves to an alternative binding on another account, when one
  exists; otherwise *confirmed* account exhaustion is refused, while an
  uncertain task-size estimate is only recorded as a warning.
* ``warn`` - the pessimistic estimate does not fit, or the account is near its limit:
  the run goes ahead and the warning is recorded.
* ``ok`` - nothing indicates a shortfall.

API-key bindings have no subscription window and are never checked here.
"""

from __future__ import annotations

import re
from statistics import median
from typing import Any, Iterable, Mapping, Sequence

from ..model_access.contracts import NATIVE_CLI_PROVIDERS
from ..model_access.pricing import equivalent_cost
from ..model_access.quota_forecast import guard, parse_time, worst
from .model_availability import (
    ACCOUNT_RESTRICTED_PATTERN,
    PERIODIC_QUOTA_PATTERN,
    SHORT_WINDOW_LIMIT_PATTERN,
)


def typical_task_units(records: Iterable[Mapping[str, Any]], binding_id: str, model_id: str) -> float | None:
    """Median list-price units of this binding's successful tasks that reported tokens."""
    values = []
    for record in records:
        tokens = record.get("tokens")
        if record.get("binding_ref") != binding_id or not record.get("ok") or not tokens:
            continue
        if record.get("cache_read_partial") or ("cache_read" in tokens and tokens["cache_read"] is None):
            continue
        model = record["models"][0] if len(record.get("models") or ()) == 1 else model_id
        usd = equivalent_cost(model, tokens).get("usd")
        if usd:
            values.append(usd)
    return round(median(values), 4) if values else None


def typical_need(records: Sequence[Mapping[str, Any]], binding: Mapping[str, Any],
                 bindings: Sequence[Mapping[str, Any]],
                 memo: dict[tuple[str, str], float | None] | None = None) -> tuple[float | None, str]:
    """The binding's own typical task, else its connection's, else any task's, with the source.

    ``memo`` (valid for one ``records`` snapshot) keeps each binding's value, so checking
    every binding against the same records scans them once per binding, not per pair.
    """
    def units(binding_id: str, model_id: str) -> float | None:
        if memo is None:
            return typical_task_units(records, binding_id, model_id)
        key = (binding_id, model_id)
        if key not in memo:
            memo[key] = typical_task_units(records, binding_id, model_id)
        return memo[key]

    own = units(binding["binding_id"], binding["model_id"])
    if own is not None:
        return own, "binding"
    for scope, members in (("connection", [b for b in bindings if b["connection_id"] == binding["connection_id"]]),
                           ("all_tasks", list(bindings))):
        values = [value for member in members
                  if (value := units(member["binding_id"], member["model_id"])) is not None]
        if values:
            return round(median(values), 4), scope
    return None, "none"


def check(connection: Mapping[str, Any], quotas: Mapping[str, Any], need_units: float | None) -> dict[str, Any] | None:
    """Worst decision over the account's windows, or None for a binding without one."""
    provider = connection.get("executor_provider_id")
    if provider not in NATIVE_CLI_PROVIDERS or connection.get("auth_method") == "api_key":
        return None
    quota = quotas.get(provider)
    windows = quota.get("windows") if isinstance(quota, Mapping) else None
    if not windows:
        return {"decision": "ok", "reason": "quota_unknown", "provider": provider}
    # Provider-confirmed exhaustion must not be reduced to an estimate, and a
    # near-exhaustion threshold (98%) is NOT equivalent to 100% observed use.
    exhausted = next((
        window for window in windows
        if isinstance(window, Mapping)
        and not window.get("reset_passed")
        and (
            window.get("availability") == "limit_reached"
            or window.get("status") == "rejected"
            or (
                window.get("basis") == "official_percent"
                and type(window.get("used_percent")) in (int, float)
                and window["used_percent"] >= 100
            )
        )
    ), None)
    if exhausted is not None:
        return {"decision": "switch", "reason": "observed_exhausted",
                "provider": provider, "window": exhausted.get("window")}
    decision = worst(guard(window, need_units) | {"window": window.get("window")} for window in windows)
    return decision | {"provider": provider, "need_units": need_units}


# Coding roles from weakest to strongest; a stand-in may only be as strong or stronger.
CODING_LADDER = ("simple", "coder", "complex")


def alternatives(role: str, current: Mapping[str, Any], *, bindings: Sequence[Mapping[str, Any]],
                 roster: Mapping[str, Mapping[str, Any]], usable_executors: set[str],
                 standins: Sequence[str] = ()) -> list[Mapping[str, Any]]:
    """Candidate bindings on other connections: the same model first, then stronger coding roles,
    then the stand-ins the Owner declared for this coding role.

    Quality must not drop to save quota, so a weaker role's agent is never a stand-in unless the
    Owner named it, and the planner and reviewer are only replaced by the same model on another account.
    """
    def eligible(binding: Mapping[str, Any] | None) -> bool:
        return bool(binding and binding.get("enabled") and binding["connection_id"] != current["connection_id"]
                    and binding["executor_id"] in usable_executors)

    by_id = {binding["binding_id"]: binding for binding in bindings}
    ordered = [b for b in bindings if eligible(b) and b["model_id"] == current["model_id"]]
    if role in CODING_LADDER:
        for stronger in CODING_LADDER[CODING_LADDER.index(role) + 1:]:
            binding = by_id.get((roster.get(stronger) or {}).get("binding_id", ""))
            if eligible(binding) and binding not in ordered:
                ordered.append(binding)
        for binding_id in standins:
            binding = by_id.get(binding_id)
            if eligible(binding) and binding not in ordered:
                ordered.append(binding)
    return ordered


# Hard refusal is restricted to verified provider evidence, not an uncertain
# task-size forecast or a stale/unknown quota projection.
CONFIRMED_EXHAUSTION_REASONS = frozenset({"limit_hit", "limit_reached", "observed_exhausted"})


# Answers in which the account itself said it is out of quota; only these start or extend a hold.
ACCOUNT_LIMIT = re.compile(r"api_error_429|rate_limit|usage_limit")
# Failures that mean quota, not agent skill: the account's answer, or the host refusing dispatch for it.
LIMIT_HIT = re.compile(ACCOUNT_LIMIT.pattern + r"|quota_exhausted")
LIMIT_HIT_HOLD_SECONDS = 3600  # fallback when limit kind and reset time are both unknown
# An executor read "quota/plan/entitlement exhausted" in the account's answer. Coding plans
# refill in multi-hour windows, so an hour-long hold re-picks a still-empty plan (#1497).
PLAN_EXHAUSTED_HOLD_SECONDS = 5 * 3600
SHORT_WINDOW_HOLD_SECONDS = 120
SHORT_WINDOW_HOLD_MAX_SECONDS = 30 * 60
QUOTA_EXHAUSTED_HOLD_SECONDS = PLAN_EXHAUSTED_HOLD_SECONDS
QUOTA_EXHAUSTED_HOLD_MAX_SECONDS = 24 * 3600
ACCOUNT_RESTRICTED_HOLD_SECONDS = 24 * 3600
_EXECUTOR_REPORTED_EXHAUSTION = re.compile(r"\A\w+_nonzero:(?:exit=-?\d+:)?quota_exhausted\b")
_ACCOUNT_RESTRICTED_RE = re.compile(
    ACCOUNT_RESTRICTED_PATTERN
    + r"|account\s+(?:is\s+)?(?:temporarily\s+)?restricted|account\s+(?:is\s+)?suspended",
    re.IGNORECASE,
)
_SHORT_WINDOW_LIMIT_RE = re.compile(
    SHORT_WINDOW_LIMIT_PATTERN
    + r"|too\s+many\s+requests\b.*\b(?:per\s+(?:minute|second)|rpm|tpm)\b",
    re.IGNORECASE,
)
_PERIODIC_QUOTA_RE = re.compile(
    PERIODIC_QUOTA_PATTERN
    + r"|\bquota\s+exceeded\b|\bplan\s+exhausted\b",
    re.IGNORECASE,
)


def classify_account_refusal(classification: str, detail: str = "") -> str | None:
    """Classify an account rate-limit/quota answer into ``short_window``, ``quota``,
    ``account_restricted``, or ``unknown`` (#1944). Returns None for host refusals.
    """
    cls = classification or ""
    if not (ACCOUNT_LIMIT.search(cls)
            or (cls == "quota_exhausted" and _EXECUTOR_REPORTED_EXHAUSTION.match(detail or ""))):
        return None
    text = f"{cls} {detail or ''}"
    if _ACCOUNT_RESTRICTED_RE.search(text):
        return "account_restricted"
    if _SHORT_WINDOW_LIMIT_RE.search(text):
        return "short_window"
    if _PERIODIC_QUOTA_RE.search(text) or cls == "quota_exhausted":
        return "quota"
    return "unknown"


def account_refusal_hold(classification: str, detail: str = "", *, consecutive_hits: int = 1) -> int | None:
    """The fallback hold for a failure in which the account itself said it is out of quota.

    None for anything else, including the host's own ``quota_exhausted:...`` dispatch
    refusals: those repeat an existing hold, they are not fresh account evidence.
    """
    kind = classify_account_refusal(classification, detail)
    if kind is None:
        return None
    hits = max(1, int(consecutive_hits))
    if kind == "short_window":
        return min(SHORT_WINDOW_HOLD_SECONDS * (2 ** min(hits - 1, 16)), SHORT_WINDOW_HOLD_MAX_SECONDS)
    if kind == "quota":
        return min(QUOTA_EXHAUSTED_HOLD_SECONDS * (2 ** min(hits - 1, 16)), QUOTA_EXHAUSTED_HOLD_MAX_SECONDS)
    if kind == "account_restricted":
        return ACCOUNT_RESTRICTED_HOLD_SECONDS
    return LIMIT_HIT_HOLD_SECONDS


def refusal_hold_from_history(rows: Iterable[Mapping[str, Any]], *, now: float,
                              quota: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """Compute active hold (with kind and consecutive doubling) from attempt history."""
    timed: list[tuple[float, int, Mapping[str, Any]]] = []
    for idx, row in enumerate(rows):
        at = row.get("at")
        if type(at) not in (int, float) or at > now:
            continue
        timed.append((float(at), idx, row))
    timed.sort(key=lambda item: (-item[0], item[1]))
    eligible: list[tuple[Mapping[str, Any], str, float, float | None]] = []
    for hit_at, _, row in timed:
        status = row.get("status")
        if status in LIVENESS_SUCCESS_STATUSES:
            break  # a later success clears earlier fallback holds and consecutive streaks
        if status not in {"FAILED", "BLOCKED"}:
            continue
        cls = str(row.get("failure_classification") or "")
        detail = str(row.get("failure_detail") or "")
        kind = classify_account_refusal(cls, detail)
        if kind is None:
            continue
        if row.get("released") and kind != "account_restricted":
            continue
        raw_stated = row.get("stated_reset_at")
        stated = float(raw_stated) if type(raw_stated) in (int, float) and raw_stated > hit_at else None
        if stated is not None and stated <= now:
            continue
        if stated is None and hit_at < now - 86400:
            continue
        eligible.append((row, kind, hit_at, stated))
    if not eligible:
        return None
    streaks: dict[str, int] = {}
    best: dict[str, Any] | None = None
    # Assign each row its cumulative consecutive count oldest-to-newest so an
    # older fallback hit never retroactively borrows a newer hit's streak.
    for row, kind, hit_at, stated in reversed(eligible):
        streaks[kind] = streaks.get(kind, 0) + 1
        streak = streaks[kind]
        cls = str(row.get("failure_classification") or "")
        detail = str(row.get("failure_detail") or "")
        hold_seconds = account_refusal_hold(cls, detail, consecutive_hits=streak)
        assert hold_seconds is not None
        if stated is not None:
            until = stated
        else:
            until = limit_hit_until(hit_at, quota, hold_seconds, limit_kind=kind)
        if until > now and (best is None or until > best["until"]):
            best = {
                "kind": kind,
                "until": until,
                "hold_seconds": hold_seconds,
                "consecutive_hits": streak,
                "hit_at": hit_at,
                **({"owner_notice": "account_restricted"} if kind == "account_restricted" else {}),
            }
    return best


def limit_hit_until(hit_at: float, quota: Mapping[str, Any] | None,
                    hold_seconds: float = LIMIT_HIT_HOLD_SECONDS, *,
                    limit_kind: str = "unknown") -> float:
    """Until when an account that just refused a run counts as exhausted.

    The earliest known window reset after the hit; otherwise a fixed hold. An estimate that
    the window has room again never overrides what the account actually answered.
    Short-window tpm/rpm holds and account restrictions are not governed by periodic
    account quota windows, so they always use ``hit_at + hold_seconds`` unless the
    refusal itself carried a stated reset time.
    """
    if limit_kind in {"short_window", "account_restricted"}:
        return hit_at + hold_seconds
    resets = []
    for window in (quota or {}).get("windows", ()) if isinstance(quota, Mapping) else ():
        value = window.get("resets_at") if isinstance(window, Mapping) else None
        reset = float(value) if type(value) in (int, float) else parse_time(value)
        if reset is not None and reset > hit_at:
            resets.append(reset)
    return min(resets) if resets else hit_at + hold_seconds


# Liveness cool-down (#1596). A binding whose attempt stalled (no output for the stall
# interval: in live runs mostly a silent upstream refusal or hang) is avoided pool-wide
# for a short, bounded time. It is derived from the binding's own attempt rows like the
# limit-hit hold above: no separate ledger. Repeated stalls double it up to the cap; a
# successful attempt on the binding clears it. Stalls older than the look-back are history.
LIVENESS_STALL_CLASSES = frozenset({"executor_stalled", "server_stream_stalled"})
# Route faults: the upstream pool did not serve the attempt (no reply, rate limit, broken
# session or connection), whatever the model could have done. They cool that pool down
# like a stall. Routing scored free pools at cost 0 and their reliability only as a
# 0.1 tie-breaker, so pools failing most attempts kept winning (#1533, 2026-11-26:
# 59 of 89 failures since 11-20 were these). MODEL_UNAVAILABLE (and its durable
# "MODEL_UNAVAILABLE:<marker>" form, #1871) is the upstream refusing the attempt itself.
# Stall-specific retry rules still use LIVENESS_STALL_CLASSES alone.
ROUTE_FAULT_CLASSES = LIVENESS_STALL_CLASSES | frozenset({
    "model_review_abandoned_no_reply", "api_error_429", "server_session_error", "network_provider_failure"})
LIVENESS_COOLDOWN_SECONDS = 15 * 60
LIVENESS_COOLDOWN_MAX_SECONDS = 2 * 3600
LIVENESS_LOOKBACK_SECONDS = 24 * 3600
# A persistent route fault (#1533, 2026-12-04): trae-cn/glm-5.3-max failed 46 of 46
# attempts over three weeks, every one a route fault, yet a 2 h cap and a 24 h look-back
# returned it as a clean "unproven" route every few hours. When the faults since the
# path's last success (within a week) reach the streak, the cool-down may grow to a day.
# It stays a cool-down, never a ban: one success clears it, and when it lapses the path
# gets one more attempt before the next fault extends it again.
PERSISTENT_FAULT_LOOKBACK_SECONDS = 7 * 24 * 3600
PERSISTENT_FAULT_STREAK = 6
PERSISTENT_FAULT_MAX_SECONDS = 24 * 3600
LIVENESS_SUCCESS_STATUSES = frozenset({"READY_FOR_REVIEW"})


def is_route_fault(classification: str | None) -> bool:
    """The path did not serve the attempt: a route fault, or the provider refusing the model."""
    value = classification or ""
    return value in ROUTE_FAULT_CLASSES or value.split(":", 1)[0] == "MODEL_UNAVAILABLE"


def liveness_cooldown(attempts: Iterable[Mapping[str, Any]], *, now: float) -> dict[str, Any] | None:
    """The active liveness cool-down of one binding, or None.

    ``attempts`` are that binding's attempts, newest first, each with ``status``,
    ``failure_classification`` and ``at`` (epoch seconds of the outcome). Stalls since
    the newest success count; other failures neither count nor clear. Faults older than
    the day look-back only count toward a persistent-fault streak (one that outlasts a day).
    """
    stalls, streak, last, first = 0, 0, None, None
    for row in attempts:
        at = row.get("at")
        if type(at) not in (int, float) or at > now or at < now - PERSISTENT_FAULT_LOOKBACK_SECONDS:
            continue
        if row.get("status") in LIVENESS_SUCCESS_STATUSES:
            break  # a later success on this binding cleared every earlier stall
        if row.get("status") == "FAILED" and is_route_fault(row.get("failure_classification")):
            streak += 1
            last = at if last is None else max(last, at)
            first = at if first is None else min(first, at)
            if at >= now - LIVENESS_LOOKBACK_SECONDS:
                stalls += 1
    # Persistent only when the faults themselves span more than a day: a burst within
    # one day keeps the ordinary cap however old it grows, so an expired hold is never
    # revived by time alone.
    persistent = (streak >= PERSISTENT_FAULT_STREAK and first is not None
                  and last - first >= LIVENESS_LOOKBACK_SECONDS)
    if not stalls and not persistent:
        return None
    count = streak if persistent else stalls
    cap = PERSISTENT_FAULT_MAX_SECONDS if persistent else LIVENESS_COOLDOWN_MAX_SECONDS
    seconds = min(LIVENESS_COOLDOWN_SECONDS * 2 ** min(count - 1, 16), cap)
    until = last + seconds
    if until <= now:
        return None
    if persistent:
        return {"reason": "liveness_cooldown", "stalls": stalls, "since": last, "seconds": seconds, "until": until,
                "persistent_faults": streak}
    return {"reason": "liveness_cooldown", "stalls": stalls, "since": last, "seconds": seconds, "until": until}


STALL_RATE_LOOKBACK_SECONDS = 7 * 24 * 3600
STALL_RATE_MIN_ATTEMPTS = 4
STALL_RATE_THRESHOLD = 0.3
REVIEW_STALL_CLASSES = LIVENESS_STALL_CLASSES | frozenset({
    "model_review_abandoned_no_reply",
    "model_review_invalid_output",
    "invalid_output",
})
_PRE_EXECUTION_REFUSAL_PREFIXES = frozenset({
    "quota_exhausted",
    "QUOTA_WAIT",
    "MODEL_UNAVAILABLE",
    "model_unavailable",
    "weekly_pace",
    "account_quarantined",
    "pool_concurrency_limit",
    "pool_rpm_limit",
    "pool_tpm_limit",
    "orphaned_preparation",
    "pre_validation_failed",
    "no_runnable_model",
    "pinned_model_unavailable",
    "no_willing_model",
    "policy_denied",
    "executor_unavailable",
    "executor_identity_mismatch",
    "executor_not_operational",
    "executor_not_found",
    "executor_fetch_failed",
    "executor_response_not_object",
    "review_transport_unsupported",
    "owner_window_binding_outside_confirmed_pool",
    "blocked",
    "binding_resolution_failed",
    "binding_requires_opencode_executor",
    "binding_identity_mismatch",
    "binding_not_found",
    "binding_fetch_failed",
    "binding_response_not_object",
    "binding_connection_id_invalid",
    "binding_executor_id_invalid",
    "binding_ref_invalid",
    "connection_disabled",
    "connection_identity_mismatch",
    "connection_auth_method_invalid",
    "connection_base_url_invalid",
    "connection_provider_invalid",
    "connection_not_found",
    "connection_fetch_failed",
    "connection_response_not_object",
    "external_session_unavailable",
    "external_session_status_invalid",
    "auth_method_unsupported",
    "magpie_unreachable",
    "native_codex_catalog_authority_unconfirmed",
    "model_control_unavailable",
    "model_control_timeout_invalid",
    "model_control_response_limit_invalid",
    "model_control_url_invalid",
    "model_control_not_loopback",
    "model_control_response_too_large",
    "model_control_invalid_json",
    "secret_material_rejected",
    "repository_workspace_identity_unavailable",
    "repository_workspace_invalid",
    "repository_workspace_mismatch",
    "repository_workspace_unconfigured",
    "invalid_project_validation_commands",
    "invalid_project_workspace_mode",
    "project_registry_corrupt",
    "project_workspace_mode_downgrade_refused",
    "stream_budget_usage_unknown_before_dispatch",
    "stream_budget_exhausted_before_dispatch",
    "model_review_connection_unsupported",
    "model_review_sandbox_unsupported",
    "review_diff_too_large",
    "worktree_preparation_failed",
    "executor_dispatch_failed",
    "ambiguous_external_operation",
    "paid_subscription_behind_gateway_blocked",
    "native_owner_execution_binding_changed_or_missing",
    "cli_unavailable",
    "model_review_runtime_inside_product",
    "model_review_input_changed",
    "model_review_prepared_identity_mismatch",
    "model_review_diff_unavailable",
    "model_review_workspace_unavailable",
    "model_review_workspace_unverifiable",
    "model_review_artifact_input_required",
    "model_review_terminal_task_requires_new_execution",
    "model_review_evidence_invalid",
    "artifact_approved_base_invalid",
    "artifact_approved_base_mismatch",
    "artifact_approved_plan_changed",
    "artifact_binding_conflict",
    "artifact_contract_invalid",
    "artifact_evidence_invalid",
    "artifact_functional_contract_mismatch",
    "artifact_functional_evidence_invalid",
    "artifact_functional_proof_required",
    "artifact_goal_binding_changed",
    "artifact_goal_link_changed",
    "artifact_input_ancestry_changed",
    "artifact_input_binding_conflict",
    "artifact_input_binding_invalid",
    "artifact_input_invalid",
    "artifact_input_lease_changed",
    "artifact_input_not_bound",
    "artifact_input_requires_real_executor",
    "artifact_input_requires_run_lease",
    "artifact_prepared_input_mismatch",
    "artifact_preview_requires_original_input",
    "artifact_producer_binding_changed",
    "artifact_producer_checkpoint_changed",
    "artifact_producer_missing",
    "artifact_producer_not_accepted",
    "artifact_producer_not_verified",
    "artifact_producer_retention_missing",
    "artifact_producer_worktree_ambiguous",
    "artifact_producer_worktree_reclaimed",
    "artifact_proof_lease_mismatch",
    "artifact_ref_identity_invalid",
    "artifact_repair_source_changed",
    "artifact_repair_source_unverified",
    "artifact_retained_object_changed",
    "artifact_retention_ref_conflict",
    "artifact_retention_tree_mismatch",
    "artifact_review_not_accepted",
    "artifact_source_object_store_mismatch",
    "artifact_terminal_task_requires_new_execution",
    "artifact_worktree_root_required",
    "binding_disabled",
    "codex_managed_login_unavailable",
    "claude_code_managed_login_unavailable",
    "codex_requires_openai_managed_connection",
    "claude_code_requires_managed_connection",
    "server_process_start_failed",
    "server_process_exited_before_health",
    "server_health_timeout",
    "server_health_invalid",
    "server_version_invalid",
    "server_endpoint_not_loopback",
    "invalid_server_url",
    "server_basic_auth_required",
    "server_redirect_forbidden",
    "server_event_connect_failed",
    "server_event_content_type_invalid",
    "server_connected_event_missing",
    "server_model_provider_required",
    "server_budget_snapshot_unavailable",
    "server_budget_snapshot_invalid",
    "server_request_path_invalid",
    "server_request_too_large",
    "session_create_invalid",
    "session_directory_missing",
    "session_directory_mismatch",
    "session_fork_invalid",
    "provider_auth_method_missing",
    "opencode_cli_not_found",
    "lease_provider_required",
    "binding_executor_mismatch",
    "binding_model_id_invalid",
    "model_id_must_be_provider_model_form",
    "model_id_must_be_string",
    "model_id_must_not_have_leading_trailing_whitespace",
    "codex_cli_missing",
    "codex_cli_unavailable",
    "codex_cli_requires_native_executable",
    "codex_gateway_invalid",
    "codex_home_unavailable",
    "codex_model_id_invalid",
    "codex_prepared_identity_mismatch",
    "codex_process_start_failed",
    "codex_project_configuration_unapproved",
    "codex_requires_exact_base_sha",
    "codex_requires_managed_session_binding",
    "codex_resume_session_invalid",
    "codex_sandbox_invalid",
    "codex_session_unavailable",
    "codex_single_mode_only",
    "codex_task_identity_mismatch",
    "codex_task_instruction_invalid",
    "codex_timeout_invalid",
    "claude_code_cli_missing",
    "claude_code_cli_requires_native_executable",
    "claude_code_cli_unavailable",
    "claude_code_gateway_invalid",
    "claude_code_home_unavailable",
    "claude_code_model_id_invalid",
    "claude_code_prepared_identity_mismatch",
    "claude_code_process_start_failed",
    "claude_code_project_configuration_unapproved",
    "claude_code_relay_lease_unavailable",
    "claude_code_relay_requires_lease_provider",
    "claude_code_requires_exact_base_sha",
    "claude_code_requires_managed_session_binding",
    "claude_code_resume_session_invalid",
    "claude_code_sandbox_invalid",
    "claude_code_sandbox_root_invalid",
    "claude_code_session_unavailable",
    "claude_code_single_mode_only",
    "claude_code_task_identity_mismatch",
    "claude_code_task_instruction_invalid",
    "claude_code_timeout_invalid",
    "native_task_temp_unavailable",
    "workspace_root_required",
})
_POST_EXECUTION_CLASSIFICATIONS = frozenset({
    "model_review_rejected",
    "model_review_invalid_output",
    "model_review_input_mutation",
    "model_review_completion_unknown",
    "invalid_output",
    "codex_turn_failed",
    "claude_code_turn_failed",
    "codex_process_failed",
    "claude_code_process_failed",
    "codex_no_product_changes",
    "claude_code_no_product_changes",
    "codex_tool_launch_failed",
    "claude_code_tool_launch_failed",
    "codex_timeout",
    "claude_code_timeout",
    "codex_stream_read_failed",
    "claude_code_stream_read_failed",
    "codex_stdin_write_failed",
    "claude_code_stdin_write_failed",
    "codex_stderr_limit_exceeded",
    "claude_code_stderr_limit_exceeded",
    "patch_hygiene_failed",
    "deterministic_validation_failure",
})
_QUOTA_OR_UNAVAILABLE_PREFIXES = frozenset({
    "quota_exhausted",
    "QUOTA_WAIT",
    "MODEL_UNAVAILABLE",
    "model_unavailable",
    "model_provider_unavailable",
    "provider_quota_limit",
    "provider_no_credits",
    "provider_overloaded",
    "account_rate_limit",
    "api_error_429",
    "codex_usage_limit",
    "claude_code_usage_limit",
    "rate_limit",
    "weekly_pace",
    "account_quarantined",
    "pool_concurrency_limit",
    "pool_rpm_limit",
    "pool_tpm_limit",
})
_HOST_PRE_PROMPT_SUFFIX = " [dispatch_phase=pre_prompt]"
_HOST_OPENCODE_PRE_PROMPT_RE = re.compile(
    r"^opencode_server:[A-Za-z0-9_.:-]+ \[dispatch_phase=pre_prompt\]$"
)
_HOST_REVIEW_PRE_PROMPT_PREFIXES = frozenset({
    "model_review_abandoned_no_reply",
    "review_not_independent",
    "transport_error",
    "timeout",
    "benchmark_arm_deadline_expired",
    "api_error_429",
})


def _is_host_pre_prompt(row: Mapping[str, Any], prefix: str) -> bool:
    """Only recognize structured phase metadata or trusted host-generated pre-prompt formats."""
    if prefix in _POST_EXECUTION_CLASSIFICATIONS:
        return False
    phase = row.get("dispatch_phase")
    if phase == "pre_prompt":
        return True
    if phase == "post_prompt":
        return False
    detail = str(row.get("failure_detail") or "").rstrip()
    if not detail.endswith(_HOST_PRE_PROMPT_SUFFIX):
        return False
    if _HOST_OPENCODE_PRE_PROMPT_RE.fullmatch(detail):
        return True
    return prefix in _HOST_REVIEW_PRE_PROMPT_PREFIXES or prefix.startswith("model_review_")


def is_stall_outcome(classification: str | None, *, kind: str = "code") -> bool:
    """Whether a failed attempt classification counts toward the route's stall rate."""
    value = str(classification or "")
    if value in LIVENESS_STALL_CLASSES:
        return True
    if kind == "review":
        return (
            value in REVIEW_STALL_CLASSES
            or value.startswith(("invalid_output:", "model_review_invalid_output:", "model_review_abandoned_no_reply"))
        )
    return False


def is_executed_attempt(row: Mapping[str, Any]) -> bool:
    """Whether an attempt row reached execution (excludes pre-dispatch quota/unavailable refusals)."""
    status = row.get("status")
    if status in LIVENESS_SUCCESS_STATUSES:
        return True
    if status != "FAILED":
        return False
    classification = str(row.get("failure_classification") or "")
    if not classification:
        return False
    prefix = classification.split(":", 1)[0]
    if prefix in _QUOTA_OR_UNAVAILABLE_PREFIXES or ACCOUNT_LIMIT.search(classification):
        return False
    phase = row.get("dispatch_phase")
    if phase == "post_prompt":
        return True
    if phase == "pre_prompt" and prefix not in _POST_EXECUTION_CLASSIFICATIONS:
        return False
    if prefix in _PRE_EXECUTION_REFUSAL_PREFIXES:
        return False
    if _is_host_pre_prompt(row, prefix):
        return False
    return True


def stall_rate_stats(attempts: Iterable[Mapping[str, Any]], *, now: float, kind: str = "code") -> dict[str, Any]:
    """Compute 7-day executed stall rate for one binding; successes never erase earlier stalls."""
    stalls = 0
    total = 0
    stall_durations: list[float] = []
    cutoff = now - STALL_RATE_LOOKBACK_SECONDS
    for row in attempts:
        at = row.get("at")
        if type(at) not in (int, float) or at > now or at < cutoff:
            continue
        if not is_executed_attempt(row):
            continue
        total += 1
        if row.get("status") == "FAILED" and is_stall_outcome(row.get("failure_classification"), kind=kind):
            stalls += 1
            duration = row.get("duration_seconds")
            if type(duration) in (int, float) and duration > 0:
                stall_durations.append(float(duration))
    rate = round(stalls / total, 4) if total else 0.0
    high_stall = total >= STALL_RATE_MIN_ATTEMPTS and (stalls / total) >= STALL_RATE_THRESHOLD
    return {
        "stalls": stalls,
        "attempts": total,
        "rate": rate,
        "high_stall": high_stall,
        "median_stall_seconds": round(median(stall_durations), 2) if stall_durations else None,
    }
