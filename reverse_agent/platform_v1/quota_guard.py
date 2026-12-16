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
    r"调用功能已暂时受限|账号存在异常调用|account\s+(?:is\s+)?(?:temporarily\s+)?restricted|account\s+(?:is\s+)?suspended",
    re.IGNORECASE,
)
_SHORT_WINDOW_LIMIT_RE = re.compile(
    r"\b(?:rpm|tpm)(?:/(?:rpm|tpm))?\s*(?:exhausted|limit)"
    r"|inference\s+exceeds\s+(?:tpm|rpm)(?:/(?:tpm|rpm))?\s+limit"
    r"|请求频率超限|频率超限|超出频率限制|调用频率超限|并发(?:数)?超限"
    r"|too\s+many\s+requests\b.*\b(?:per\s+(?:minute|second)|rpm|tpm)\b",
    re.IGNORECASE,
)
_PERIODIC_QUOTA_RE = re.compile(
    r"\brequests?\s+(?:have\s+|has\s+)?exceeded\s+(?:the\s+|your\s+)?quota\b"
    r"|\b(?:free\s+)?usage\s+limit\s+reached\b|\bout\s+of\s+its\s+allowance\b"
    r"|\bquota\s+exceeded\b|\bplan\s+exhausted\b",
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
    """Compute active hold (with kind and consecutive doubling) from newest-first attempts."""
    candidates: list[tuple[Mapping[str, Any], str, float]] = []
    for row in rows:
        status = row.get("status")
        if status in LIVENESS_SUCCESS_STATUSES:
            break  # a later success clears the consecutive refusal streak
        if status not in {"FAILED", "BLOCKED"}:
            continue
        cls = str(row.get("failure_classification") or "")
        detail = str(row.get("failure_detail") or "")
        kind = classify_account_refusal(cls, detail)
        if kind is None:
            continue
        at = row.get("at")
        if type(at) not in (int, float) or at > now:
            continue
        candidates.append((row, kind, float(at)))
    if not candidates:
        return None
    streaks: dict[str, int] = {}
    for _, kind, _ in candidates:
        streaks[kind] = streaks.get(kind, 0) + 1
    best: dict[str, Any] | None = None
    for row, kind, hit_at in candidates:
        cls = str(row.get("failure_classification") or "")
        detail = str(row.get("failure_detail") or "")
        hold_seconds = account_refusal_hold(cls, detail, consecutive_hits=streaks[kind])
        assert hold_seconds is not None
        stated = row.get("stated_reset_at")
        if type(stated) in (int, float) and stated > hit_at:
            until = float(stated)
        elif hit_at >= now - 86400:
            until = limit_hit_until(hit_at, quota, hold_seconds)
        else:
            continue
        if until > now and (best is None or until > best["until"]):
            best = {
                "kind": kind,
                "until": until,
                "hold_seconds": hold_seconds,
                "consecutive_hits": streaks[kind],
                "hit_at": hit_at,
            }
    return best


def limit_hit_until(hit_at: float, quota: Mapping[str, Any] | None,
                    hold_seconds: float = LIMIT_HIT_HOLD_SECONDS) -> float:
    """Until when an account that just refused a run counts as exhausted.

    The earliest known window reset after the hit; otherwise a fixed hold. An estimate that
    the window has room again never overrides what the account actually answered.
    """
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
