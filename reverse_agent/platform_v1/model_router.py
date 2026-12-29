"""Pure per-task routing. Priors are bootstrap estimates, never measured claims.

Three completed attempts in a kind/difficulty bucket establish evidence. A bucket
with >=80% success and <=20% timeouts demonstrates that difficulty; otherwise
its tier is one lower. Exploration uses an injected draw (no hidden randomness).
"""
from __future__ import annotations

from typing import Any, Collection, Mapping, Sequence
import math
from types import SimpleNamespace

from ..model_access.contracts import NATIVE_CODEX_CATALOG_BLOCKED
from . import model_review_transport
from .run_store import TaskStoreError

from .quota_guard import CONFIRMED_EXHAUSTION_REASONS, STALL_RATE_MIN_ATTEMPTS, STALL_RATE_THRESHOLD, stall_rate_stats
from .routing_inputs import effective_pool_limit_for, requirements, reset_decision, routing_group_id, upstream_namespace
from .resource_allowances import urgency
import re
import time

KINDS = frozenset({"code", "analysis", "writing", "research_design", "review"})
LEGACY_DIFFICULTY = {"simple": 2, "coder": 3, "complex": 4, "planner": 4, "reviewer": 4}
MIN_SAMPLES = 3
RELIABILITY_PRIOR_WEIGHT = 4.0
# Highest exploration rate an expiring, unmeasured allowance can reach: half of the
# eligible first attempts still go to the best measured route.
EXPIRING_EXPLORATION_CAP = .5
# Exploration of an unreliable unproven route (#1890) backs off with its consecutive
# non-completions: one share of the exploration budget per streak length, up to
# ``EXPLORATION_BACKOFF_MAX_SLOTS``; then it waits until it completes once.
EXPLORATION_BACKOFF_MAX_SLOTS = 8


def exploration_backoff(consecutive_non_completions: Any, max_slots: int = EXPLORATION_BACKOFF_MAX_SLOTS) -> float:
    """The divisor a growing non-completion streak applies to the exploration budget.

    The first exploration retry is unthrottled; each further consecutive
    non-completion halves its draw threshold, bounded at ``max_slots``.
    """
    streak = int(consecutive_non_completions) if type(consecutive_non_completions) is int else 0
    return float(2 ** min(max(streak - 1, 0), max_slots))


def execution_reliability(profile: Mapping[str, Any], kind: str) -> Mapping[str, Any]:
    """A binding's execution reliability for one kind (#1890), from its profile.

    Capability stays neutral on no-reply/transport rows, but a binding whose
    recent executions of this kind are mostly non-completions is not a clean
    unproven route: it may only be explored, with a backoff growing with the
    consecutive non-completion streak. An empty profile is a new route with no
    evidence either way: clean, with a zero streak.
    """
    row = (profile.get("execution_reliability") or {}).get(kind)
    if not isinstance(row, Mapping):
        return {"completed": 0, "non_completions": 0, "consecutive_non_completions": 0,
                "recent_completed": 0.0, "recent_non_completions": 0.0,
                "recent_non_completion_ratio": None, "reliable": True}
    reliable = row.get("reliable", True) is not False
    return {**row, "reliable": reliable}


def measured_reliability_penalty(bucket: Mapping[str, Any]) -> float:
    """Bayesian-shrunk reliability penalty prioritizing recency-weighted outcomes."""
    if not isinstance(bucket, Mapping):
        return 0.0
    ra = bucket.get("recent_attempts")
    ro = bucket.get("recent_ok")
    if type(ra) in (int, float) and math.isfinite(ra) and ra >= 0:
        eff_attempts = float(ra)
        if type(ro) in (int, float) and math.isfinite(ro):
            eff_ok = float(ro)
        else:
            sr = bucket.get("recent_success_rate", bucket.get("success_rate"))
            eff_ok = eff_attempts * float(sr) if type(sr) in (int, float) and math.isfinite(sr) else eff_attempts
    else:
        att = bucket.get("attempts")
        if type(att) is not int or att <= 0:
            return 0.0
        eff_attempts = float(att)
        ok = bucket.get("ok")
        if type(ok) in (int, float) and math.isfinite(ok):
            eff_ok = float(ok)
        else:
            sr = bucket.get("success_rate")
            if type(sr) not in (int, float) or not math.isfinite(sr):
                return 0.0
            eff_ok = eff_attempts * float(sr)
    if eff_attempts < MIN_SAMPLES:
        return 0.0
    eff_ok = max(0.0, min(eff_attempts, eff_ok))
    eff_failed = max(0.0, eff_attempts - eff_ok)
    shrunk_failure = eff_failed / (eff_attempts + RELIABILITY_PRIOR_WEIGHT)
    return round(2.5 * shrunk_failure, 4)


def task_traits(raw: Mapping[str, Any]) -> tuple[int, str]:
    role = raw.get("agent_role") or ""
    if isinstance(role, str):
        role = role.strip()
    if not isinstance(role, str) or (role and role not in LEGACY_DIFFICULTY):
        raise ValueError(f"unsupported_agent_role:{role}" if isinstance(role, str) else "unsupported_agent_role")
    difficulty = raw.get("difficulty", LEGACY_DIFFICULTY.get(role, 3))
    kind = raw.get("kind", "review" if role == "reviewer" else "code")
    if type(difficulty) is not int or not 1 <= difficulty <= 5:
        raise ValueError("invalid_task_difficulty")
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError("invalid_task_kind")
    return difficulty, kind


def prior_tier(model: str) -> tuple[int, bool]:
    """Exact-id fallback carries no measured capability claim."""
    return 2, True


def capability(model: str, profile: Mapping[str, Any], kind: str, difficulty: int) -> tuple[int, bool]:
    from .routing_capabilities import tier_evidence
    tier, unproven, _ = tier_evidence(model, profile, kind, difficulty)
    return tier, unproven


# A dot between two digits is a version separator: "glm-5.3" and "glm-5-3" are one model.
_VERSION_DOT = re.compile(r"(?<=\d)\.(?=\d)")
_CLAUDE_ALIASES = frozenset({"sonnet", "opus", "haiku"})
_CLAUDE_ALIAS_RE = re.compile(r"^claude-(sonnet|opus|haiku)(?:-[0-9a-z.-]+)?$")


def _base_identity(model: str) -> str:
    identity = model.strip().lower().rsplit("/", 1)[-1]
    while identity.endswith((":free", "-free")):
        identity = identity.removesuffix(":free").removesuffix("-free")
    return _VERSION_DOT.sub("-", identity)


def same_model_identity(left: str, right: str, groups: Mapping[str, Any] | None = None) -> bool:
    """Whether ``left`` and ``right`` name the same model identity, or bare/pinned Claude aliases."""
    a, b = model_identity(left, groups), model_identity(right, groups)
    if not a or not b:
        return False
    if a == b:
        return True
    for bare, concrete in ((a, b), (b, a)):
        if bare in _CLAUDE_ALIASES:
            match = _CLAUDE_ALIAS_RE.fullmatch(concrete)
            if match and match.group(1) == bare:
                return True
    return False


def model_identity(model: str, groups: Mapping[str, Any] | None = None) -> str:
    """Provider namespaces and free gateway suffixes do not make a new author.

    A Magpie routing group (``group/<id>``, Owner decision 2026-11-17) is the model
    its members serve, as the Owner declares it in the overrides ``groups`` section.
    An undeclared ``group/`` id has no identity (""), so it can never be proven
    independent of anything; an undeclared ``auto/<model>`` falls back to ``<model>``.
    """
    group = routing_group_id(model)
    if not group:
        return _base_identity(model)
    entry = (groups or {}).get(group)
    if entry is None:
        entry = next((value for key, value in (groups or {}).items()
                      if isinstance(key, str) and key.strip().lower() == group), None)
    declared = entry.get("identity") if isinstance(entry, Mapping) else None
    if isinstance(declared, str) and declared.strip() and not routing_group_id(declared):
        return _base_identity(declared)
    head, _, rest = group.partition("/")
    return _base_identity(rest) if head == "auto" and not routing_group_id(rest) else ""


def served_model(model: str, groups: Mapping[str, Any] | None = None) -> str:
    """The model id capability lookups use: a declared group's served model, else ``model``.

    Only an Owner-declared ``group/``/``auto/`` id resolves; an undeclared one keeps
    its own id, so its tier stays what it was before.
    """
    group = routing_group_id(model)
    if not group:
        return model
    entry = (groups or {}).get(group)
    if entry is None:
        entry = next((value for key, value in (groups or {}).items()
                      if isinstance(key, str) and key.strip().lower() == group), None)
    declared = entry.get("identity") if isinstance(entry, Mapping) else None
    if isinstance(declared, str) and declared.strip() and not routing_group_id(declared):
        return declared.strip()
    return model


def store_groups(store: Any) -> Mapping[str, Any]:
    """The Owner's declared routing groups the host attached to a task store, or {}."""
    provider = getattr(store, "routing_groups", None)
    try:
        groups = provider() if callable(provider) else {}
    except Exception:  # noqa: BLE001 - unreadable declarations leave every group undeclared
        return {}
    return groups if isinstance(groups, Mapping) else {}


WEEK_SECONDS = 7 * 86400
# Weekly need assumed for a task whose account has no calibrated units-per-percent
# yet: the uncalibrated median in quota_reservation (3 percentage points).
UNKNOWN_WEEKLY_NEED = .03


# With ``require_fresh``, an account with no fresh weekly reading is re-checked this often.
UNKNOWN_PACE_RETRY_SECONDS = 900


def upstream_key(candidate: Mapping[str, Any]) -> str:
    """The upstream account a candidate spends: its account plus a gateway namespace (#1596).

    ``magpie/minimax/m3`` and ``magpie/minimax/m3-fast`` on one gateway account share the
    ``minimax`` upstream; a model id without a namespace is its account alone. A Magpie
    routing group without account evidence falls back to its own route id.
    """
    namespace = upstream_namespace(candidate.get("model_id"))
    return f"{candidate.get('account_ref') or candidate.get('connection_id') or ''}|{namespace}"


def upstream_keys(candidate: Mapping[str, Any]) -> frozenset[str]:
    """All identified member accounts, or the legacy key when identity is unknown."""
    return frozenset("account:" + ref for ref in candidate.get("account_refs", ())) or frozenset({upstream_key(candidate)})


# Liveness preference (#1596), best first: another upstream, the same upstream, a
# binding cooling down after a stall elsewhere, the binding this step just stalled on.
LIVENESS_CLEAN, LIVENESS_SAME_UPSTREAM, LIVENESS_COOLING, LIVENESS_AVOIDED = range(4)


def weekly_pace_hold(candidate: Mapping[str, Any], *, now: float,
                     pace: Mapping[str, Any] | None) -> float | None:
    """When a paced subscription account may take this task again, or None if it may now.

    A weekly allowance spent ahead of the calendar leaves nothing for the rest of
    the week. Use may run ahead of elapsed time by ``slack`` and never past
    ``1 - reserve``. Unknown usage or reset time makes no claim, so the existing
    quota rules alone decide, unless ``require_fresh`` is set: then the account
    is held until a fresh reading shows where it stands. In the last
    ``reserve_release_hours`` before the reset the reserve is released: what is
    still unused then would only expire.
    """
    return weekly_pace_decision(candidate, now=now, pace=pace)[0]


def _executor_paced(candidate: Mapping[str, Any], pace: Mapping[str, Any]) -> bool:
    """A paced executor spends the Owner's account only on its own login.

    The same CLI on a keyless gateway (Magpie) spends the gateway's sources, which are
    paced by their own provider namespace, never by the executor's subscription week.
    A candidate without the flag is treated as a native login, as before.
    """
    return (candidate.get("executor_id") in pace.get("executors", ())
            and candidate.get("native_account", True) is not False)


def active_reserve(pace: Mapping[str, Any], *, resets: float, now: float) -> float:
    """The weekly share kept for the Owner now; 0 in the release hours before the reset."""
    release = float(pace.get("reserve_release_hours", 0)) * 3600
    return 0. if 0 < resets - now <= release else float(pace.get("reserve", .10))


def reserve_released(candidate: Mapping[str, Any], *, now: float, pace: Mapping[str, Any] | None) -> bool:
    """Whether this paced account is in its release hours, so nothing of its week is held back."""
    resets = candidate.get("weekly_resets_at")
    return bool(pace and pace.get("enabled", False) and candidate.get("cost_class") == "subscription"
                and (_executor_paced(candidate, pace)
                     or candidate.get("paced_provider") in pace.get("providers", ()))
                and type(resets) in (int, float) and math.isfinite(resets)
                and active_reserve({**pace, "reserve": 1}, resets=resets, now=now) == 0)


def weekly_pace_decision(candidate: Mapping[str, Any], *, now: float,
                         pace: Mapping[str, Any] | None) -> tuple[float | None, str]:
    """``weekly_pace_hold`` plus the cause of a hold, so an exclusion can name it.

    Causes: ``no_fresh_gateway_quota`` / ``no_fresh_account_quota`` (``require_fresh``
    with no usable reading; the host may name a narrower input cause such as
    ``no_gateway_account`` or ``gateway_account_ambiguous``), ``weekly_reserve``
    (only the reset frees it) and ``ahead_of_pace`` (free again at ``retry_at``).
    """
    if not pace or not pace.get("enabled", False):
        return None, ""
    paced = (_executor_paced(candidate, pace)
             or candidate.get("paced_provider") in pace.get("providers", ()))
    if not paced or candidate.get("cost_class") != "subscription":
        return None, ""
    headroom, resets = candidate.get("weekly_headroom"), candidate.get("weekly_resets_at")
    if not all(type(v) in (int, float) and math.isfinite(v) for v in (headroom, resets)):
        if pace.get("require_fresh") is not True:
            return None, ""
        named = candidate.get("weekly_pace_input")
        cause = (named if isinstance(named, str) and named.startswith(("no_", "gateway_account_", "gateway_quota_"))
                 else "no_fresh_gateway_quota" if candidate.get("paced_provider") else "no_fresh_account_quota")
        return float(now + UNKNOWN_PACE_RETRY_SECONDS), cause
    need = candidate.get("task_weekly_fraction")
    need = need if type(need) in (int, float) and math.isfinite(need) and need >= 0 else UNKNOWN_WEEKLY_NEED
    slack, reserve = float(pace.get("slack", .10)), active_reserve(pace, resets=resets, now=now)
    start = resets - WEEK_SECONDS
    elapsed = min(1., max(0., (now - start) / WEEK_SECONDS))
    demand = (1 - headroom) + need
    if demand <= min(1 - reserve, elapsed + slack):
        return None, ""
    if demand > 1 - reserve:
        # The reset frees it, or the release hours if the task fits the whole allowance.
        release = float(pace.get("reserve_release_hours", 0)) * 3600
        return float(max(now, resets - release) if reserve and demand <= 1 else resets), "weekly_reserve"
    return float(max(now, min(resets, start + WEEK_SECONDS * (demand - slack)))), "ahead_of_pace"


def weekly_pace_penalty(candidate: Mapping[str, Any], *, now: float,
                        pace: Mapping[str, Any] | None) -> float:
    """Soft scoring penalty when a paced account is ahead of elapsed week without hitting reserve."""
    _, cause = weekly_pace_decision(candidate, now=now, pace=pace)
    if cause != "ahead_of_pace":
        return 0.0
    headroom = candidate.get("weekly_headroom")
    resets = candidate.get("weekly_resets_at")
    need = candidate.get("task_weekly_fraction")
    need = need if type(need) in (int, float) and math.isfinite(need) and need >= 0 else UNKNOWN_WEEKLY_NEED
    slack = float((pace or {}).get("slack", .10))
    elapsed = min(1., max(0., (now - (resets - WEEK_SECONDS)) / WEEK_SECONDS))
    demand = (1 - headroom) + need
    overshoot = max(0., min(1., demand - (elapsed + slack)))
    return round(min(1.5, overshoot * 3.0), 4)


# Most mirror reset events confirm a reset that already landed ("the reset has been
# processed"), posted minutes to hours after it. A week that began this long before
# the announcement is that reset, not an older one (#1400 review at 241f19e9).
RENEWAL_MARGIN_SECONDS = 24 * 3600
# For an explicitly stated future reset (assumed=False, e.g. "tomorrow by EOD"),
# a prior consecutive reset finishing propagation shortly after the announcement
# must not cancel the drain for the upcoming reset. Ignore renewals within the
# initial propagation tail (up to 3h, capped at 25% of lead time), and treat any
# renewal after that tail as the new reset having landed early.
PROPAGATION_TAIL_SECONDS = 3 * 3600


def _parse_reset_ts(value: Any) -> float | None:
    if type(value) in (int, float) and math.isfinite(value):
        return float(value)
    if not isinstance(value, str):
        return None
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return None
        parsed = dt.timestamp()
        return parsed if math.isfinite(parsed) else None
    except (ValueError, OSError, OverflowError):
        return None


def _window_renewed_since(
    candidate: Mapping[str, Any],
    announced_at: Any,
    expected_reset_at: Any = None,
    *,
    assumed: bool = True,
    consecutive: bool = False,
) -> bool:
    """Whether this account's weekly window already reflects the announced reset.

    Then the reset has already happened for this account: draining further would
    spend the new week, so pacing applies again whatever the announcement said.
    For un-timed confirmations (``assumed=True``), "shortly before" covers
    confirmations posted after the reset landed. For an explicitly timed future
    announcement (``assumed=False`` with ``expected_reset_at > announced_at``):
    - ordinary single reset (``consecutive=False``): any renewal after ``announced_at``
      ends the drain immediately;
    - identified consecutive reset (``consecutive=True``): a prior reset finishing
      propagation within the initial tail (``min(3h, 25% of lead time)``) does not
      cancel the drain, while any later renewal stops the drain to preserve the new week.
    """
    resets = candidate.get("weekly_resets_at")
    announced = _parse_reset_ts(announced_at)
    if announced is None or type(resets) not in (int, float) or not math.isfinite(resets):
        return False
    week_start = resets - WEEK_SECONDS
    if not assumed:
        expected = _parse_reset_ts(expected_reset_at)
        if expected is not None and expected > announced:
            if consecutive:
                tail = min(PROPAGATION_TAIL_SECONDS, (expected - announced) * 0.25)
                return week_start >= announced + tail
            return week_start > announced
    return week_start > announced - RENEWAL_MARGIN_SECONDS


def _review_availability(ranked: Sequence[Mapping[str, Any]], excluded: Sequence[Mapping[str, Any]],
                         difficulty: int) -> dict[str, Any]:
    waits = []
    for row in ranked:
        if row["tier"] < difficulty or row["availability_rank"] or row["liveness_rank"]:
            continue
        admission = row.get("quota_admission") or {}
        if admission.get("decision") != "quota_wait":
            return {"state": "ready"}
        waits.append(admission.get("until"))
    waits.extend(
        row["retry_at"] if row.get("retry_at") is not None else (row.get("quota_admission") or {}).get("until")
        for row in excluded if row.get("review_quota_wait")
    )
    known = [ts for ts in (_parse_reset_ts(value) for value in waits) if ts is not None]
    return {"state": "held", **({"until": min(known)} if known else {})} if waits else {"state": "none"}


class ModelSelectionError(ValueError):
    def __init__(self, reason: str, *, excluded: list[dict[str, Any]], refusals: Sequence[str] = (),
                 pin: str = "", reliability_recheck: bool = False):
        super().__init__(reason)
        # The pinned binding's own refusal leads the list so the 10-row cap cannot hide it (#1521).
        shown = [row for row in excluded if pin and row.get("binding_id") == pin] + [
            row for row in excluded if not pin or row.get("binding_id") != pin]
        self.decision = {"reason": reason, "excluded_candidates": shown[:10], "refusals": list(refusals)}
        if any(row.get("review_quota_wait") for row in excluded):
            self.decision["review_availability"] = _review_availability((), [row for row in excluded
                if not pin or row.get("binding_id") == pin], 0)
        summary: dict[str, int] = {}
        for row in excluded:
            summary[str(row.get("filter"))] = summary.get(str(row.get("filter")), 0) + 1
        if summary:
            self.decision["excluded_summary"] = summary
        if pin:
            pin_row = next((row for row in excluded if row.get("binding_id") == pin), None)
            self.decision["pin"] = pin
            self.decision["pin_filter"] = pin_row.get("filter") if pin_row else "pin_not_candidate"
        temporary = {
            "account_quarantined", "quota_exhausted", "weekly_pace",
            "pool_concurrency_limit", "pool_rpm_limit", "pool_tpm_limit"}
        if reliability_recheck:
            temporary.add("execution_reliability_backoff")
        resources = [row for row in excluded if row.get("filter") in temporary
                     and (not pin or row.get("binding_id") == pin)]
        if resources:
            due = [row["retry_at"] for row in resources if type(row.get("retry_at")) in (int, float)
                   and math.isfinite(row["retry_at"])]
            self.decision.update(temporary_resource_blocked=True, retry_at=min(due) if due else None)


def select_model(candidates: Sequence[Mapping[str, Any]], *, difficulty: int, kind: str,
                 profiles: Mapping[str, Any] | None = None, role: str = "",
                 author_model: str = "", author_models: Sequence[str] = (), author_executors: Sequence[str] = (), pin: str = "", failed_model: str = "",
                 failed_tier: int = 0, exploration_draw: float = 1.0,
                 exploration_budget: float = .1, context_need: int = 0,
                 needs: Sequence[str] = (), overrides: Mapping[str, Any] | None = None,
                 reset_signal: Mapping[str, Any] | None = None, now: float | None = None,
                 reset_buffer: float = .03, refused_models: Sequence[str] = (),
                 refusal_tier: int = 0, capability_table: Mapping[str, Any] | None = None,
                 allow_paid: bool = False, quota_buffer: float = .10,
                 account_feedback: Mapping[str, Any] | None = None,
                 weekly_pace: Mapping[str, Any] | None = None,
                 avoid_bindings: Sequence[str] = (), avoid_upstreams: Sequence[str] = (),
                 stall_tier: int = 0, groups: Mapping[str, Any] | None = None,
                 window_pool: Collection[str] | None = None,
                 in_flight_by_upstream: Mapping[str, int] | None = None,
                 pool_limits: Mapping[str, Mapping[str, Any]] | None = None,
                 rpm_by_pool: Mapping[str, int] | None = None,
                 tpm_by_pool: Mapping[str, int] | None = None,
                 executor_timeouts: Mapping[str, float] | None = None,
                 quota_held_binding: str = "", quota_preferred_tier: int = 0, review_outlook: Any = None,
                 verifiability: str = "", change_risk: str = "") -> dict[str, Any]:
    """Pick from public binding metadata and precomputed quota observations.

    Scores prefer known availability/readiness, then quota, cost, success and speed.
    Subscription cost ranges from 1 to 2 as headroom falls; paid API cost is 3.
    Pins override price/tier, while readiness, quota and review fitness still apply.
    The injected uniform draw gives easy tasks a default 10% exploration rate.
    An unmeasured route whose Magpie allowance, credits or plan lapses soon
    (``resource_urgency`` > 0) also explores, first by urgency, at a rate that grows
    with that urgency up to ``EXPIRING_EXPLORATION_CAP``: unused, the resource is
    lost, and a few measured attempts then decide its tier like any other route.
    Liveness (#1596) is a preference, not a filter: a binding in a stall cool-down, or
    one this step stalled on (``avoid_bindings``), is chosen only when no qualifying
    alternative exists, and then the decision says so. ``stall_tier`` is the stalled
    attempt's tier: a stall retry never goes below it.
    ``groups`` are the Owner's declared Magpie routing groups: every author, reviewer,
    refusal and escalation comparison uses the model a group serves, and a declared
    group's capability tier and priors are its served model's; the measured
    profile stays keyed by binding.
    ``window_pool``, when given, is the set of bindings the Goal's Owner window lets
    it run on (#1667); any other candidate is excluded as ``outside_window_pool``.
    """
    def identity(model: str) -> str:
        return model_identity(model, groups)

    if type(quota_buffer) not in (int, float) or not 0 <= quota_buffer <= 1:
        raise ValueError("invalid_quota_buffer")
    norm_verifiability = str(verifiability or "").strip().lower()
    norm_change_risk = str(change_risk or "").strip().upper()
    strict_quality_floor = (norm_verifiability == "low") or (norm_change_risk in {"R2", "R3"})
    task_traits({"difficulty": difficulty, "kind": kind})
    context_need, needs = requirements({"context_need": context_need, "needs": needs})
    content = "security_simulation" if "security_simulation" in needs else kind
    now = time.time() if now is None else now
    ranked, excluded, reset_observations = [], [], []
    # A binding this step stalled on also marks its upstream: siblings there likely hang too.
    avoid_upstreams = {*avoid_upstreams, *(key for c in candidates if c["binding_id"] in avoid_bindings for key in upstream_keys(c))}
    def _review_error(reason: str, *, refusals: Sequence[str] = (), error_pin: str = "",
                      reliability_recheck: bool = False) -> ModelSelectionError:
        err = ModelSelectionError(reason, excluded=excluded, refusals=refusals,
                                  pin=error_pin, reliability_recheck=reliability_recheck)
        if artifact_review or reviewing:
            err.decision["review_availability"] = _review_availability(
                (),
                [row for row in excluded if not pin or row.get("binding_id") == pin],
                difficulty,
            )
        return err

    artifact_review = (kind == "review" or role == "reviewer") and bool(author_models)
    if artifact_review and any(not isinstance(m, str) or not identity(m) for m in author_models):
        raise _review_error("review_not_independent")
    authors = {identity(m) for m in (*author_models, author_model) if m}
    reviewing = kind == "review" or role == "reviewer"
    if reviewing and "" in authors:
        # An undeclared routing group authored: nothing can be proven independent of it.
        raise _review_error("review_not_independent")
    codex_authored = artifact_review and ("codex" in author_executors or any(
        c.get("executor_id") == "codex" and isinstance(c.get("model_id"), str)
        and identity(c["model_id"]) in authors for c in candidates))
    excluded_tiers: dict[str, int] = {}
    held_identity = next((identity(c["model_id"]) for c in candidates
                          if c["binding_id"] == quota_held_binding), "")
    for candidate in candidates:
        throughput = {**(candidate.get("throughput") or {}),
                      "eta_seconds": candidate.get("eta_seconds"),
                      "executor_timeout_seconds": (executor_timeouts or {}).get(candidate["executor_id"])}
        eta, timeout = throughput["eta_seconds"], throughput["executor_timeout_seconds"]
        if block := candidate.get("dispatch_block"):
            # Dispatch vetoes precede every pin and preference.
            veto = NATIVE_CODEX_CATALOG_BLOCKED if block == NATIVE_CODEX_CATALOG_BLOCKED else "paid_subscription_gateway"
            excluded.append({"binding_id": candidate["binding_id"], "model_id": candidate.get("model_id"),
                             "filter": veto, "cause": block})
            continue
        if window_pool is not None and candidate["binding_id"] not in window_pool:
            excluded.append({"binding_id": candidate["binding_id"], "model_id": candidate.get("model_id"),
                             "filter": "outside_window_pool"})
            continue
        if artifact_review and (not isinstance(candidate.get("model_id"), str)
                                or not identity(candidate["model_id"])):
            excluded.append({"binding_id": candidate["binding_id"], "model_id": candidate.get("model_id"),
                             "filter": "review_identity_unknown"})
            continue
        profile = (profiles or {}).get(candidate["binding_id"], {})
        override = (overrides or {}).get(candidate["binding_id"], {})
        # Public metadata < measured evidence < explicit Owner values.
        # A declared routing group is judged as the model its members serve.
        capability_model = served_model(candidate["model_id"], groups)
        metadata = {**prior_characteristics(capability_model),
                    **{k: v for k, v in (candidate.get("metadata") or {}).items() if v is not None},
                    **{k: v for k, v in profile.items() if v is not None}, **override}
        window = metadata["context_window"]
        if type(window) not in (int, float) or isinstance(window, float) and not math.isfinite(window) or window <= 0:
            window = prior_characteristics(capability_model)["context_window"]
        refusal = metadata.get("refusal_rates", {}).get(content)
        refusal_risk = .25 if refusal is None else max(0., min(1., refusal))
        quota = candidate.get("quota") or {}
        admission = candidate.get("quota_admission") or {}
        from .routing_capabilities import tier_detail
        detail = tier_detail(capability_model, profile, kind, difficulty, capability_table, override)
        tier, unproven, tier_source = detail["tier"], detail["unproven"], detail["source"]
        # A route whose recent executions of this kind mostly ended without a usable
        # answer is not a clean unproven route (#1890); the figures go to the evidence.
        reliability = execution_reliability(profile, kind) if unproven else None
        # The decision record cites benchmark sources and confidence (issue 1264).
        tier_basis = {
            key: detail[key]
            for key in ("benchmark", "prior_gap", "review_reliability", "review_quality", "review_evidence_basis")
            if key in detail
        }
        reset = reset_decision(reset_signal, now=now, buffer=reset_buffer,
                               weekly_remaining=candidate.get("weekly_headroom"), short_resets_at=candidate.get("short_resets_at"))
        if reset["drain"] and _window_renewed_since(
            candidate,
            reset.get("announced_at"),
            reset.get("expected_reset_at"),
            assumed=reset.get("assumed") is not False,
            consecutive=bool(reset.get("consecutive", False)),
        ):
            # This account's week began after the announcement: its reset has
            # happened. Every drain effect ends here (pacing, the reserve bypass,
            # the quota penalty and the cost discount), so the new week is kept.
            reset = {**reset, "drain": False, "drain_target": None, "drain_ended": "window_renewed"}
        if candidate["executor_id"] == "codex" and candidate.get("cost_class") == "subscription":
            reset_observations.append({"binding_id": candidate["binding_id"], **reset})
        # A validated announced Codex reset already drains to reset_buffer (Owner rule,
        # #1248/#1281): allowance that the reset will void is not saved for later.
        pace_hold, pace_cause = (None, "") if candidate["executor_id"] == "codex" and reset["drain"] else (
            weekly_pace_decision(candidate, now=now, pace=weekly_pace))
        soft_pace = bool((weekly_pace or {}).get("soft_pacing", True))
        pace_penalty = 0.0
        if pace_cause == "ahead_of_pace" and soft_pace:
            pace_penalty = weekly_pace_penalty(candidate, now=now, pace=weekly_pace)
            pace_hold = None
        reason = ""
        review_transport = ""
        if artifact_review:
            if candidate["executor_id"] == "codex":
                review_transport = "codex"
            elif candidate["executor_id"] == "claude_code" and not (
                    candidate.get("review_connection") or {}).get("relay_required"):
                review_transport = "claude_code"
            else:
                try:
                    connection = candidate.get("review_connection") or {}
                    model_review_transport.validate_connection(SimpleNamespace(executor_id=candidate["executor_id"],
                        auth_method=connection.get("auth_method"),
                        relay_required=connection.get("relay_required"),
                        native_endpoint=connection.get("native_endpoint"),
                        base_url=connection.get("base_url")), candidate.get("review_lease_provider"))
                    review_transport = "toolless"
                except TaskStoreError:
                    reason = "review_transport_unsupported"
        endpoints = metadata.get("native_endpoints", ())
        responses_only = endpoints and all(endpoint in {"/responses", "/v1/responses", "responses"} for endpoint in endpoints)
        if candidate.get("executor_available") is False:
            reason = "executor_unavailable"
        elif reason:
            pass
        elif (not candidate.get("enabled", True) or not candidate.get("runnable", True)
                or role == "planner" and candidate["executor_id"] not in {"codex", "claude_code", "opencode"}
                or responses_only and candidate["executor_id"] == "claude_code"):
            reason = "executor_fitness"
        elif role == "planner" and candidate.get("planner_transport_supported") is False:
            reason = "planner_transport_unsupported"
        elif (override.get("exclude") or difficulty > override.get("max_difficulty", 5)
              or content in override.get("denied_content", ())
              or ("allowed_content" in override and content not in override["allowed_content"])):
            reason = "owner_override"
        elif quota_held_binding and (candidate["binding_id"] == quota_held_binding
                                     or held_identity and held_identity == identity(candidate["model_id"])):
            reason = "quota_held_model"
        elif quota_held_binding and tier < difficulty:
            reason = "below_task_capability"
        elif window * .7 < context_need:
            reason = "context_window"
        elif ("vision" in needs and "image" not in metadata.get("input_modalities", ())
              or "tool_use" in needs and metadata.get("tool_use") is False
              or "chinese" in needs and metadata.get("chinese") is False):
            reason = "modality"
        elif artifact_review and tier < difficulty:
            reason = "below_task_capability"
        elif reviewing and not identity(candidate["model_id"]):
            reason = "review_identity_unknown"
        elif reviewing and any(same_model_identity(candidate["model_id"], author, groups) for author in authors):
            reason = "reviewer_is_author"
        elif artifact_review and candidate.get("cost_class", "paid_api") == "paid_api" and not allow_paid:
            reason = "paid_spend_disabled"
        elif artifact_review and candidate.get("availability", {}).get("state") == "UNAVAILABLE":
            reason = "availability:" + candidate.get("availability", {}).get("reason", "unverified")
        elif candidate.get("availability", {}).get("reason") == "no_credits":
            # A billing hold is not a quota window: it lasts until credits are
            # bought, so it is reported as itself rather than as the generic
            # quota exhaustion that the same failure also triggers (#1525).
            reason = "availability:no_credits"
        elif quota.get("reason") == "account_quarantined":
            reason = "account_quarantined"
        elif quota.get("reason") in CONFIRMED_EXHAUSTION_REASONS | {"predicted_insufficient", "quota_capacity"}:
            reason = "quota_exhausted"
        elif quota_held_binding and admission.get("decision") == "quota_wait":
            reason = "quota_capacity"
        elif (not admission and candidate.get("cost_class") == "subscription"
              # An announced Codex reset drains to reset_buffer instead (Owner rule, #1248/#1281).
              and not (candidate["executor_id"] == "codex" and reset["drain"]) and any(
                candidate.get(need) is not None and candidate.get(headroom) is not None
                and candidate[need] > candidate[headroom] - (
                    0 if headroom == "weekly_headroom" and reserve_released(candidate, now=now, pace=weekly_pace)
                    else quota_buffer)
                for need, headroom in (("task_weekly_fraction", "weekly_headroom"),
                                       ("task_short_fraction", "short_headroom")))):
            reason = "quota_capacity"
        elif pace_hold is not None:
            reason = "weekly_pace"
        elif (candidate["executor_id"] == "codex" and candidate.get("cost_class") == "subscription"
              and reset["drain_target"] is not None and candidate.get("weekly_headroom") is not None
              and candidate["weekly_headroom"] <= reset_buffer):
            reason = "reset_buffer"
        elif (candidate["executor_id"] == "codex" and reset["drain"]
              and candidate.get("task_weekly_fraction") is not None
              and candidate["weekly_headroom"] - candidate["task_weekly_fraction"] < reset_buffer):
            reason = "reset_buffer"
        elif (candidate["executor_id"] == "codex" and reset["drain"]
              and candidate.get("task_short_fraction") is not None and candidate.get("short_headroom") is not None
              and candidate["task_short_fraction"] > candidate["short_headroom"] - reset_buffer):
            reason = "short_window_capacity"
        elif "security_simulation" in needs and refusal is not None and refusal >= .5:
            reason = "refusal_rate"
        elif reviewing and not identity(candidate["model_id"]):
            reason = "review_identity_unknown"  # an undeclared routing group is never independent
        elif reviewing and any(same_model_identity(candidate["model_id"], author, groups) for author in authors):
            reason = "reviewer_is_author"
        elif candidate.get("cost_class", "paid_api") == "paid_api" and not allow_paid:
            reason = "paid_spend_disabled"
        elif candidate.get("availability", {}).get("state") == "UNAVAILABLE":
            reason = "availability:" + candidate.get("availability", {}).get("reason", "unverified")
        elif identity(candidate["model_id"]) in {identity(m) for m in refused_models}:
            reason = "model_refused"
        elif refused_models and tier < refusal_tier:
            reason = "refusal_retry_tier"
        elif pool_limits and (in_flight_by_upstream or rpm_by_pool or tpm_by_pool):
            raw_key = upstream_namespace(candidate.get("model_id")) or str(
                candidate.get("account_ref") or candidate.get("connection_id") or ""
            ).lower()
            counter_key, pool_cfg = effective_pool_limit_for(raw_key, pool_limits) if raw_key else ("", {})
            cap = pool_cfg.get("max_in_flight")
            rpm_cap = pool_cfg.get("rpm_limit")
            tpm_cap = pool_cfg.get("tpm_limit")
            in_flight = int((in_flight_by_upstream or {}).get(counter_key) or 0) if counter_key else 0
            rpm_used = int((rpm_by_pool or {}).get(counter_key) or 0) if counter_key else 0
            tpm_used = int((tpm_by_pool or {}).get(counter_key) or 0) if counter_key else 0
            account_busy = any(type(cfg.get("max_in_flight")) is int and cfg["max_in_flight"] > 0
                               and (in_flight_by_upstream or {}).get(key, 0) >= cfg["max_in_flight"]
                               for key, cfg in candidate.get("account_pools", ()))
            if account_busy:
                reason = "pool_concurrency_limit"
            elif type(cap) is int and cap > 0 and in_flight >= cap:
                reason = "pool_concurrency_limit"
            elif type(rpm_cap) is int and rpm_cap > 0 and rpm_used >= rpm_cap:
                reason = "pool_rpm_limit"
            elif type(tpm_cap) is int and tpm_cap > 0 and tpm_used >= tpm_cap:
                reason = "pool_tpm_limit"
        if reason:
            exclusion = {"binding_id": candidate["binding_id"], "model_id": candidate["model_id"], "filter": reason}
            if reason == "executor_unavailable":
                exclusion["executor_id"] = candidate["executor_id"]  # name the missing CLI
            elif reason == "account_quarantined":
                exclusion["retry_at"] = quota.get("retry_at")
            elif reason == "weekly_pace":
                exclusion["retry_at"] = pace_hold
                exclusion["cause"] = pace_cause
                if candidate.get("weekly_pace_input") == "gateway_reading_aged":
                    exclusion["weekly_pace_input"] = "gateway_reading_aged"
            elif reason == "quota_exhausted":
                from .quota_guard import parse_time
                exclusion["retry_at"] = parse_time(quota.get("until"))
            elif reason == "quota_capacity" and admission:
                exclusion["quota_admission"] = admission
            elif reason in {"pool_concurrency_limit", "pool_rpm_limit", "pool_tpm_limit"}:
                exclusion["retry_at"] = float(now + 30.0)
            unreliable_unproven = bool(unproven and reliability is not None and not reliability.get("reliable", True))
            if artifact_review and not unreliable_unproven and reason in {"quota_capacity", "quota_exhausted", "weekly_pace"}:
                exclusion["review_quota_wait"] = True
            excluded.append(exclusion)
            excluded_tiers[candidate["binding_id"]] = tier
            continue
        quota_penalty = (int(admission["decision"] == "quota_wait") if admission
                         else int(quota.get("decision") in {"switch", "warn"}))
        if (candidate["executor_id"] == "codex" and reset["drain"]
                and quota.get("window") in {"weekly", "7d", "week"}):
            quota_penalty = 0  # announced draining replaces the weekly pacing reserve
        bucket = profile.get("task_buckets", {}).get(f"{kind}:{difficulty}", profile)
        cost_class = candidate.get("cost_class", "paid_api")
        observed_headroom = candidate.get("quota_headroom")
        headroom = max(.01, min(1., observed_headroom)) if observed_headroom is not None else 1.
        cost = {"free": 0., "subscription": 1. + (1. - headroom), "paid_api": 3.}[cost_class]
        base_cost = cost
        if candidate["executor_id"] == "codex" and cost_class == "subscription" and reset["drain"]:
            cost = 1.
        reset["cost_adjustment"] = cost - base_cost
        for entry in reset_observations:
            if entry["binding_id"] == candidate["binding_id"]:
                entry["cost_adjustment"] = reset["cost_adjustment"]
        tool_penalty = 2 * (1 - metadata.get("tool_reliability", 1.)) if "tool_use" in needs else 0.
        refusal_penalty = 2 * refusal_risk
        context_bonus = min(.5, window / 2_000_000) if "long_context" in needs else 0.
        latency_penalty = min(2., (override.get("median_ok_seconds", bucket.get("median_ok_seconds")) or 0) / 60) if "low_latency" in needs else 0.
        # Historical demand is uncertain: ETA only orders eligible candidates,
        # never excludes a route that can deliver or continue work on retry.
        throughput_penalty = (min(2., eta / timeout)
                              if all(type(v) in (int, float) and math.isfinite(v) and v > 0
                                     for v in (eta, timeout)) else 0.)
        availability_penalty = candidate.get("availability", {}).get("penalty", 0.)
        # Use a time-limited allowance or expiring credits before they lapse (#1471).
        resource_urgency = urgency(candidate.get("resources"), now=now)
        mult_info = candidate.get("credit_multiplier_info") if isinstance(candidate.get("credit_multiplier_info"), Mapping) else None
        if mult_info is not None:
            mult_source = str(mult_info.get("source") or "unknown")
            raw_mult = mult_info.get("effective")
        else:
            raw_mult = candidate.get("credit_multiplier", override.get("credit_multiplier", 1.0))
            mult_source = "configured" if ("credit_multiplier" in candidate or "credit_multiplier" in override) else "default"
        # The published ratio compares this model with its own usual rate.
        # Its tariff may already be reflected in measured credit usage.
        offer = (candidate.get("resources") or {}).get("credit_rate_offer")
        offer_ratio = None
        if cost_class in {"subscription", "paid_api"} and isinstance(offer, Mapping):
            rate, normal_rate, valid_until = (offer.get(key) for key in
                                            ("current_rate", "normal_rate", "evidence_valid_until"))
            if (all(type(value) in (int, float) and math.isfinite(value)
                    for value in (rate, normal_rate, valid_until))
                    and 0 < rate < normal_rate and now < valid_until):
                offer_ratio = rate / normal_rate
        credit_cost_penalty = (
            round(min(1.5, max(0.0, math.log2(float(raw_mult)) * 0.4)), 4)
            if type(raw_mult) in (int, float) and math.isfinite(raw_mult) and float(raw_mult) > 1.0
            else 0.0
        )
        credit_cost_uncertainty_penalty = (
            0.15
            if (mult_source == "unknown" and cost_class == "subscription" and not candidate.get("paced_provider"))
            else 0.0
        )
        # Losing a high observed rate to contradictory evidence must never
        # improve the route's score. Keep the price itself unknown.
        conflicting_rate = bool(mult_info and mult_source == "unknown"
                                and (mult_info.get("usage_conflict") or mult_info.get("token_conflict")))
        if conflicting_rate and cost_class in {"subscription", "paid_api"}:
            credit_cost_uncertainty_penalty = 1.5  # Same ceiling as credit_cost_penalty.
        lightweight_task = (
            not artifact_review
            and not failed_model
            and not refused_models
            and (difficulty <= 2 or (kind in {"writing", "analysis"} and context_need <= 64_000))
        )
        avail_rank_val = int(candidate.get("availability", {}).get("state") not in {"AVAILABLE", "READY"})
        free_channel_fit_bonus = (
            0.25
            if (lightweight_task and (cost_class == "free" or resource_urgency > 0)
                and avail_rank_val == 0 and quota_penalty == 0
                and quota.get("reason") != "liveness_cooldown"
                and candidate["binding_id"] not in avoid_bindings)
            else 0.0
        )
        catalog_rate_preference = 0.0
        if offer_ratio is not None and mult_source in {"unknown", "default"} and not conflicting_rate:
            cost_after_existing_bonuses = max(0.0, cost - resource_urgency - free_channel_fit_bonus)
            catalog_rate_preference = min(cost_after_existing_bonuses / 2,
                                          -0.4 * math.log2(max(0.5, offer_ratio)))
        success = bucket.get("success_rate")
        reliability_penalty = measured_reliability_penalty(bucket)
        raw_stall = None
        stall_kind = "review" if reviewing else kind
        if stall_kind in {"code", "review"}:
            if isinstance(candidate.get("stall_stats"), Mapping):
                raw_stall = candidate["stall_stats"]
            elif candidate.get("liveness_attempts") is not None:
                raw_stall = stall_rate_stats(candidate["liveness_attempts"], now=now, kind=stall_kind)
        stall_attempts = int(raw_stall.get("attempts") or 0) if raw_stall else 0
        stall_count = int(raw_stall.get("stalls") or 0) if raw_stall else 0
        stall_rate = round(float(raw_stall.get("rate") or 0.0), 4) if raw_stall else 0.0
        high_stall = (
            bool(raw_stall.get("high_stall"))
            if raw_stall and "high_stall" in raw_stall
            else (stall_attempts >= STALL_RATE_MIN_ATTEMPTS and stall_rate >= STALL_RATE_THRESHOLD)
        )
        stall_rate_rank = 1 if (stall_kind in {"code", "review"} and high_stall) else 0
        stall_rate_penalty = 0.0
        if stall_rate_rank:
            expected_cost = cost / max(0.05, 1.0 - min(0.95, stall_rate))
            wall_seconds = raw_stall.get("median_stall_seconds") if raw_stall else None
            wall_penalty = (
                stall_rate * (float(wall_seconds) / 600.0)
                if type(wall_seconds) in (int, float) and math.isfinite(wall_seconds) and wall_seconds > 0
                else stall_rate * 0.5
            )
            stall_rate_penalty = round((expected_cost - cost) + wall_penalty, 4)
        adjusted = (cost + tool_penalty + refusal_penalty + latency_penalty + throughput_penalty + availability_penalty
                    + pace_penalty + reliability_penalty + credit_cost_penalty + credit_cost_uncertainty_penalty
                    + stall_rate_penalty
                    - context_bonus - resource_urgency - free_channel_fit_bonus - catalog_rate_preference)
        breakdown = {"availability_rank": avail_rank_val,
                     "base_cost": base_cost, "tool_penalty": tool_penalty, "availability_penalty": availability_penalty,
                     "resource_urgency": resource_urgency, "credit_cost_penalty": credit_cost_penalty,
                     "credit_cost_uncertainty_penalty": credit_cost_uncertainty_penalty,
                     "credit_multiplier_source": mult_source,
                     "free_channel_fit_bonus": free_channel_fit_bonus,
                     "pace_penalty": pace_penalty, "reliability_penalty": reliability_penalty,
                     "refusal_penalty": refusal_penalty, "context_bonus": context_bonus,
                     "latency_penalty": latency_penalty, "reset_adjustment": cost - base_cost,
                     "throughput_penalty": throughput_penalty, "throughput": throughput,
                     "quota_pressure": 1. - headroom if observed_headroom is not None else None, "quota_penalty": quota_penalty}
        if stall_attempts > 0:
            breakdown["stall_rate"] = stall_rate
            breakdown["stall_attempts"] = stall_attempts
            breakdown["stall_count"] = stall_count
            breakdown["stall_rate_penalty"] = stall_rate_penalty
        if offer_ratio is not None:
            breakdown["catalog_credit_rate_ratio"] = offer_ratio
            breakdown["catalog_rate_preference"] = catalog_rate_preference
        if pace_penalty > 0:
            breakdown["pace_cause"] = "ahead_of_pace"
            pace_retry, _ = weekly_pace_decision(candidate, now=now, pace=weekly_pace)
            if pace_retry is not None:
                breakdown["pace_retry_at"] = pace_retry
        speed = override.get("median_ok_seconds", bucket.get("median_ok_seconds"))
        characteristics = {key: metadata.get(key) for key in
                           ("context_window", "max_output_tokens", "input_modalities", "reasoning", "tool_reliability", "chinese")}
        characteristics["context_window"] = window
        ranked.append(dict(candidate, throughput=throughput, eta_seconds=eta, review_transport=review_transport, availability=dict(candidate.get("availability") or {"state": "UNKNOWN"}), context_window=window, tier=tier, tier_source=tier_source, tier_basis=tier_basis, unproven=unproven, cost_class=cost_class,
                           cost=cost, quota_penalty=quota_penalty, success_rate=success, speed=speed,
                           reset=reset, characteristics=characteristics, quota_headroom=observed_headroom,
                           score_breakdown=breakdown, refusal_risk=refusal_risk,
                           stall_rate_rank=stall_rate_rank, stall_rate=stall_rate,
                           stall_attempts=stall_attempts, stall_count=stall_count,
                           stall_rate_penalty=stall_rate_penalty,
                           liveness_rank=(LIVENESS_AVOIDED if candidate["binding_id"] in avoid_bindings
                                          else LIVENESS_COOLING if quota.get("reason") == "liveness_cooldown"
                                          else LIVENESS_SAME_UPSTREAM if upstream_keys(candidate).intersection(avoid_upstreams)
                                          else LIVENESS_CLEAN),
                           availability_rank=int(candidate.get("availability", {}).get("state") not in {"AVAILABLE", "READY"}),
                           quota_wait_rank=int((candidate.get("quota_admission") or {}).get("decision") == "quota_wait"),
                           score=[quota_penalty, adjusted, -(success if success is not None else -1),
                                  speed if speed is not None else float("inf")],
                           **({"execution_reliability": reliability} if reliability is not None else {})))
    if account_feedback is not None:
        try:
            from .multi_account.feedback_policy import apply_routing_feedback
            apply_routing_feedback(ranked, account_feedback, now=now)
        except Exception:  # noqa: BLE001 - measured advice cannot replace hard admission
            pass
    ranked.sort(key=lambda c: (c["availability_rank"], c["quota_wait_rank"], c["stall_rate_rank"], *c["score"], c["binding_id"]))
    if not ranked:
        error = _review_error(
            "review_not_independent" if artifact_review else "no_willing_model" if refused_models or "security_simulation" in needs else "no_runnable_model",
            refusals=refused_models,
            error_pin=pin,
        )
        error.decision["reset"] = reset_decision(reset_signal, now=now, buffer=reset_buffer, demand=False)
        raise error
    # Unreliable unproven routes (#1890) may only enter via bounded exploration,
    # never by crowding out a healthy alternative during liveness/retry/quota/review narrowing.
    def _is_unreliable_unproven(c: Mapping[str, Any]) -> bool:
        return bool(c["unproven"] and not c.get("execution_reliability", {}).get("reliable", True))
    has_held_qualifying = any(c["tier"] >= difficulty and (c.get("quota_admission") or {}).get("decision") == "quota_wait"
                             for c in ranked)
    if has_held_qualifying and not failed_model and not stall_tier and not refused_models and any(
            c["tier"] >= difficulty and c["liveness_rank"] == LIVENESS_CLEAN
            and not _is_unreliable_unproven(c)
            and (c.get("quota_admission") or {}).get("decision") != "quota_wait" for c in ranked):
        # Keep an explicit pin. An unpinned task can queue on its qualified held
        # binding when every qualifying option is held, and dispatch checks again.
        for candidate in tuple(ranked):
            admission = candidate.get("quota_admission") or {}
            if candidate["binding_id"] != pin and admission.get("decision") == "quota_wait":
                ranked.remove(candidate)
                excluded.append({"binding_id": candidate["binding_id"], "model_id": candidate["model_id"],
                                 "filter": "quota_capacity", "quota_admission": admission})
                excluded_tiers[candidate["binding_id"]] = candidate["tier"]
    liveness_fallback = False
    if stall_tier or any(c["liveness_rank"] for c in ranked):
        # Tier rules first: liveness only orders candidates at or above the floor (the
        # task's difficulty and, for a stall retry, the stalled attempt's tier). When none
        # reaches it, only the strongest tier present competes, so a stall never moves a
        # step to a weaker model than the one that stalled.
        floor = max(difficulty, stall_tier)
        reliable_ranked = [c for c in ranked if not _is_unreliable_unproven(c)]
        tier_source = reliable_ranked or ranked
        top = max(c["tier"] for c in tier_source)
        eligible = set()
        if failed_model and not refused_models:
            # A capability retry must still reach the models escalation needs: a higher
            # tier first, then a distinct model at the failed tier. A cooling one among
            # them is ranked lower, never removed in favour of the model that just failed.
            eligible = {c["binding_id"] for c in tier_source if c["tier"] > failed_tier} or {
                c["binding_id"] for c in tier_source if c["tier"] == failed_tier
                and identity(c["model_id"]) != identity(failed_model)}
            floor = max(floor, failed_tier)
        eligible = eligible or {c["binding_id"] for c in tier_source if c["tier"] >= floor} or {
            c["binding_id"] for c in tier_source if c["tier"] == top}
        ranked_top = max(c["tier"] for c in ranked)
        stall_eligible = {c["binding_id"] for c in ranked if c["tier"] >= floor} or {
            c["binding_id"] for c in ranked if c["tier"] == ranked_top}
        eligible_items = [c for c in ranked if c["binding_id"] in eligible]
        dispatchable_eligible = [c for c in eligible_items if c["quota_wait_rank"] == 0]
        liveness_pool = dispatchable_eligible or eligible_items
        best = min(c["liveness_rank"] for c in liveness_pool)
        kept = []
        for item in ranked:
            below_floor = bool(stall_tier) and item["binding_id"] not in stall_eligible
            if item["binding_id"] == pin or (item["liveness_rank"] <= best and not below_floor):
                kept.append(item)
                continue
            exclusion = {"binding_id": item["binding_id"], "model_id": item["model_id"],
                         "filter": "stall_tier_floor" if below_floor else
                         ("liveness_step_avoided", "liveness_cooldown", "liveness_same_upstream")[
                             (LIVENESS_AVOIDED, LIVENESS_COOLING, LIVENESS_SAME_UPSTREAM).index(item["liveness_rank"])]}
            if exclusion["filter"] == "liveness_cooldown":
                from .quota_guard import parse_time
                exclusion["retry_at"] = parse_time((item.get("quota") or {}).get("until"))
            excluded.append(exclusion)
            excluded_tiers[item["binding_id"]] = item["tier"]
        ranked = kept
        liveness_fallback = best >= LIVENESS_COOLING
    pinned = next((c for c in ranked if c["binding_id"] == pin), None)
    if pin and pinned is None and not refused_models:
        raise _review_error("review_not_independent" if artifact_review else "pinned_model_unavailable", error_pin=pin)
    # Review fitness is a hard boundary before retry preferences. A weaker
    # different model must not displace the only qualifying independent model,
    # nor can an unproven model below difficulty gate landing (#1890).
    strict_floor = artifact_review or (has_held_qualifying and not pinned and not failed_model and not refused_models)
    pool = [c for c in ranked if c["tier"] >= difficulty] if strict_floor else ranked
    if not pool:
        raise _review_error("review_not_independent")
    if quota_held_binding and quota_preferred_tier and not pinned:
        # #1313 D: prefer an equal or stronger route when it can dispatch. The
        # task floor still admits a lower-tier route when no such route is ready.
        preferred = [c for c in pool if c["tier"] >= quota_preferred_tier
                     and not _is_unreliable_unproven(c)
                     and c["availability_rank"] == 0 and c["liveness_rank"] == LIVENESS_CLEAN]
        pool = preferred or pool
    if refused_models:
        pool = sorted(pool, key=lambda c: (c["availability_rank"], c["quota_wait_rank"], c["stall_rate_rank"], c["refusal_risk"], *c["score"], c["binding_id"]))
        pinned = None  # a refusal never sends the task back to its pinned author
    downgrade_fallback = False
    if failed_model and not pinned and not refused_models:
        # Compare tiers before preferring a different model: a weaker distinct
        # model must never displace an eligible equal-or-higher one (#1280).
        retry_pool = [c for c in pool if not _is_unreliable_unproven(c)]
        candidate_pool = retry_pool or pool
        def distinct(items):
            return [c for c in items if identity(c["model_id"]) != identity(failed_model)]
        higher = [c for c in candidate_pool if c["tier"] > failed_tier]
        same = [c for c in candidate_pool if c["tier"] == failed_tier]
        if higher:
            pool = distinct(higher) or higher
        elif same:
            pool = distinct(same) or same
        else:
            downgrade_fallback = True  # nothing eligible at or above the failed tier
            pool = [c for c in candidate_pool if c["tier"] == max(item["tier"] for item in candidate_pool)]
    if artifact_review and codex_authored and not pinned:
        review_pool = [c for c in pool if not _is_unreliable_unproven(c)] or pool
        if strict_quality_floor:
            review_pool = [c for c in review_pool if not c["unproven"] and c["tier"] >= difficulty] or review_pool
        best_review_rank = min(
            (c["availability_rank"], c["quota_wait_rank"], c["stall_rate_rank"])
            for c in review_pool
        )
        independent_toolless = [c for c in review_pool if c["review_transport"] in {"toolless", "claude_code"}
                                and (c["availability_rank"], c["quota_wait_rank"], c["stall_rate_rank"]) == best_review_rank]
        pool = independent_toolless or pool
    def expiring(c: Mapping[str, Any]) -> float:
        # Only a clean, admitted route may spend an expiring allowance on exploration.
        if c["quota_penalty"] or c["liveness_rank"] or c["availability_rank"]:
            return 0.
        return float((c.get("score_breakdown") or {}).get("resource_urgency") or 0.)
    exploratory = sorted((c for c in pool if c["unproven"] and (c["cost_class"] == "free" or expiring(c) > 0)),
                         key=lambda c: -expiring(c))
    # An unreliable unproven route (#1890) keeps only a bounded exploration path:
    # its draw threshold shrinks as its consecutive non-completions grow, until it
    # completes once. A completed execution clears the streak in the profile, so
    # one success restores normal eligibility.
    backoff_slots = {c["binding_id"]: min(max(c.get("execution_reliability", {}).get("consecutive_non_completions", 0) - 1, 0),
                                          EXPLORATION_BACKOFF_MAX_SLOTS)
                     for c in pool if c["unproven"]}
    if exploration_budget > 0:  # an explicit 0 still turns exploration off
        exploration_budget = max(exploration_budget,
                                 min(EXPIRING_EXPLORATION_CAP, max((expiring(c) for c in exploratory), default=0.)))
    # Evidence always outranks an unmeasured fallback outside bounded exploration,
    # unless every proven qualifying candidate is degraded (cooling/shortfall/unready)
    # while a clean, ready unmeasured candidate exists.
    proven_pool = [c for c in pool if not c["unproven"] and c["tier"] >= difficulty]
    qualifying_reliable = [
        c for c in pool if c["tier"] >= difficulty and not _is_unreliable_unproven(c)
    ]
    best_avail = min((c["availability_rank"] for c in qualifying_reliable), default=0)
    has_dispatchable_qualifying = any(c["quota_wait_rank"] == 0 for c in qualifying_reliable)
    has_dispatchable_proven = any(c["quota_wait_rank"] == 0 for c in proven_pool)
    has_low_stall_qualifying = any(
        c["quota_wait_rank"] == 0 and c["stall_rate_rank"] == 0 and c["availability_rank"] == best_avail
        for c in qualifying_reliable
    )
    has_low_stall_proven = any(
        c["quota_wait_rank"] == 0 and c["stall_rate_rank"] == 0 and c["availability_rank"] == best_avail
        for c in proven_pool
    )
    has_healthy_proven = any(
        c["availability_rank"] == 0 and c["liveness_rank"] == 0 and c["quota_penalty"] == 0
        and c["stall_rate_rank"] == 0
        for c in proven_pool
    )
    proven_preserves_best_eligibility = (
        (not has_dispatchable_qualifying or has_dispatchable_proven)
        and (not has_low_stall_qualifying or has_low_stall_proven)
    )
    clean_unproven = [
        c for c in pool
        if c["unproven"] and c["availability_rank"] == 0 and c["liveness_rank"] == 0 and c["quota_penalty"] == 0
           and c.get("execution_reliability", {}).get("reliable", True)
    ]
    if proven_pool and (
        strict_quality_floor
        or (proven_preserves_best_eligibility and (has_healthy_proven or not clean_unproven or bool(failed_model)))
    ):
        pool = proven_pool
    qualifying = [c for c in pool if c["tier"] >= difficulty]
    reliable_qualifying = [c for c in qualifying if c.get("execution_reliability", {}).get("reliable", True)]
    if reliable_qualifying:
        qualifying = reliable_qualifying
    has_healthy_qualifying = any(
        c["availability_rank"] == 0 and c["liveness_rank"] == 0 and c["quota_penalty"] == 0
        for c in qualifying
    )
    # Exploration must not turn unknown availability into a prerequisite probe
    # or displace an otherwise qualifying ready/available connection.
    if any(c["availability_rank"] == 0 for c in qualifying):
        exploratory = [c for c in exploratory if c["availability_rank"] == 0]
    if clean_unproven:
        exploratory = [c for c in exploratory if c["liveness_rank"] == 0] or exploratory
    # The unreliable unproven route's exploration is gated by its backoff slot.
    # Exploration never applies to an artifact review (the branch below excludes
    # it), so such a route can never become the only reviewer of a review step.
    if any(not c.get("execution_reliability", {}).get("reliable", True) for c in exploratory):
        exploratory = [c for c in exploratory
                       if c.get("execution_reliability", {}).get("reliable", True)
                       or exploration_draw * exploration_backoff(
                           c.get("execution_reliability", {}).get("consecutive_non_completions", 0),
                           EXPLORATION_BACKOFF_MAX_SLOTS) < exploration_budget]
    # Unreliable unproven routes (#1890) may only enter via the backed-off
    # exploratory branch above, never via ordinary qualifying/prior/underpowered fallback.
    reliable_pool = [c for c in pool if not _is_unreliable_unproven(c)]
    reliable_qualifying = [c for c in qualifying if not _is_unreliable_unproven(c)]
    reason = "cheapest_qualifying"
    if pinned:
        if _is_unreliable_unproven(pinned):
            allow_pinned_probe = (
                not failed_model and not artifact_review and difficulty <= 4
                and not strict_quality_floor
                and exploration_budget > 0
                and exploration_draw * exploration_backoff(
                    pinned.get("execution_reliability", {}).get("consecutive_non_completions", 0),
                    EXPLORATION_BACKOFF_MAX_SLOTS,
                ) < exploration_budget
            )
            if not allow_pinned_probe:
                excluded.append({"binding_id": pinned["binding_id"], "model_id": pinned["model_id"],
                                 "filter": "execution_reliability_backoff"})
                excluded_tiers[pinned["binding_id"]] = pinned["tier"]
                raise _review_error(
                    "review_not_independent" if artifact_review else "no_runnable_model",
                    error_pin=pin,
                    reliability_recheck=(not failed_model and not artifact_review
                                         and difficulty <= 4 and not strict_quality_floor
                                         and exploration_budget > 0),
                )
            chosen, reason = pinned, "exploration"
        else:
            chosen, reason = pinned, "pin"
    elif (not failed_model and not artifact_review and difficulty <= 4
          and not strict_quality_floor
          and exploration_draw < exploration_budget and exploratory):
        chosen, reason = exploratory[0], "exploration"
    elif not reliable_pool:
        for item in pool:
            if _is_unreliable_unproven(item):
                excluded.append({"binding_id": item["binding_id"], "model_id": item["model_id"],
                                 "filter": "execution_reliability_backoff"})
                excluded_tiers[item["binding_id"]] = item["tier"]
        raise _review_error(
            "review_not_independent" if artifact_review else "no_runnable_model",
            reliability_recheck=(not failed_model and not artifact_review
                                 and difficulty <= 4 and not strict_quality_floor
                                 and exploration_budget > 0),
        )
    elif reliable_qualifying and (has_healthy_qualifying or not clean_unproven or bool(failed_model) or difficulty > 4 or strict_quality_floor):
        chosen = reliable_qualifying[0]
    elif clean_unproven and not failed_model and difficulty <= 4 and not strict_quality_floor:
        chosen, reason = clean_unproven[0], "prior_only_unproven"
    elif reliable_qualifying:
        chosen = reliable_qualifying[0]
    elif strict_quality_floor and not pinned:
        raise _review_error(
            "review_not_independent" if artifact_review else "no_runnable_model",
            reliability_recheck=False,
        )
    else:
        chosen, reason = max(reliable_pool, key=lambda c: c["tier"]), "underpowered"
    # Pairwise preference after hard filters; scores and admission stay unchanged.
    if (kind == "code" and not reviewing and not pin and not refused_models
            and reason == "cheapest_qualifying" and chosen in reliable_qualifying):
        for alternative in reliable_qualifying:
            basis = _native_subscription_tie(chosen, alternative, overrides or {}, profiles or {}, now=now)
            if basis:
                chosen = alternative
                chosen["score_breakdown"]["native_subscription_tie_break"] = basis
                break
    review_availability = (_review_availability([pinned] if pinned else reliable_pool,
        [row for row in excluded if not pin or row.get("binding_id") == pin], difficulty)
        if artifact_review else None)
    selected_outlook = None
    if review_outlook is not None:
        selected_outlook = review_outlook(chosen)
        if not pinned and reason != "exploration":
            outlook_rank = {"ready": 2, "held": 1, "none": 0}
            best_rank = outlook_rank.get(selected_outlook.get("state"), 0)
            if best_rank < outlook_rank["ready"]:
                original = chosen
                # Respect the original implementation constraints and the pool's tie order.
                # The first ready alternative ends the search: no later outlook can beat it.
                for item in reliable_pool:
                    if (item["binding_id"] == original["binding_id"]
                            or item["tier"] < max(difficulty, stall_tier)
                            or item["availability_rank"] > original["availability_rank"]
                            or item["liveness_rank"] > original["liveness_rank"]
                            or (item.get("quota_admission") or {}).get("decision") == "quota_wait"):
                        continue
                    outlook = review_outlook(item)
                    rank = outlook_rank.get(outlook.get("state"), 0)
                    if rank > best_rank:
                        chosen, selected_outlook, best_rank = item, outlook, rank
                        if best_rank == outlook_rank["ready"]:
                            break
    if refused_models:
        reason = "refusal_redispatch"
    if failed_model and not pinned and reason != "underpowered" and not refused_models:
        reason = ("retry_lower_tier_fallback" if downgrade_fallback else
                  "escalation_higher_tier" if chosen["tier"] > failed_tier else
                  "retry_different_model" if identity(chosen["model_id"]) != identity(failed_model) else "retry_only_model")
    if artifact_review and chosen["tier"] < difficulty:
        raise _review_error("review_not_independent")
    if liveness_fallback and not pinned and not (failed_model and not refused_models):
        # A capability retry keeps its escalation reason; the liveness block records the fallback.
        reason = ("liveness_same_binding_fallback" if chosen["liveness_rank"] == LIVENESS_AVOIDED
                  else "liveness_cooling_fallback")
    if chosen["unproven"] and difficulty >= 3 and reason != "exploration":
        reason = "prior_only_unproven"
    # JSON-safe evidence: unknown speed is null, never Infinity.
    for item in ranked:
        if item["score"][3] == float("inf"):
            item["score"][3] = None
    top = ranked[:5]
    if chosen not in top:
        top = [*top[:4], chosen]
    shown = {item["binding_id"] for item in top}
    hidden_tiers: dict[str, int] = {}
    for item in ranked:
        if item["binding_id"] not in shown:
            hidden_tiers[str(item["tier"])] = hidden_tiers.get(str(item["tier"]), 0) + 1
    excluded_summary: dict[str, int] = {}
    for row in excluded:
        excluded_summary[str(row.get("filter"))] = excluded_summary.get(str(row.get("filter")), 0) + 1
    # Stronger excluded bindings first, so the 10-row cap keeps the ones worth explaining.
    excluded = sorted(excluded, key=lambda row: -excluded_tiers.get(row.get("binding_id"), 0))
    evidence = [{key: item[key] for key in ("binding_id", "model_id", "executor_id", "availability", "tier", "tier_source", "tier_basis", "unproven",
                                            "cost_class", "cost", "quota_penalty", "success_rate", "speed", "score", "score_breakdown", "refusal_risk", "characteristics", "quota_headroom", "reset", "eta_seconds", "throughput")}
                | ({"resources": item["resources"]} if item.get("resources") else {})
                # Execution reliability of an unproven route decides whether it was a
                # clean unproven pick or a bounded exploration retry (#1890); audit it.
                | ({"execution_reliability": item["execution_reliability"]} if "execution_reliability" in item else {})
                | ({"stall_rate": item["stall_rate"], "stall_attempts": item["stall_attempts"],
                    "stall_count": item["stall_count"]} if item.get("stall_attempts", 0) > 0 else {})
                for item in top]
    demoted_stalled = [
        {"binding_id": item["binding_id"], "stall_rate": item["stall_rate"], "stall_attempts": item["stall_attempts"]}
        for item in ranked
        if item["tier"] >= difficulty and item["stall_rate_rank"] > 0
    ]
    stall_affected = chosen["stall_rate_rank"] > 0 or bool(demoted_stalled)
    return {"difficulty": difficulty, "kind": kind, "binding_ref": chosen["binding_id"],
            "model_id": chosen["model_id"], "executor_kind": chosen["executor_id"], "tier": chosen["tier"], "reason": reason,
            "underpowered": chosen["tier"] < difficulty, "candidates": evidence,
            **({"review_availability": review_availability} if review_availability else {}),
            **({"review_outlook": selected_outlook} if review_outlook is not None else {}),
            "context_need": context_need, "needs": list(needs), "content_class": content,
            "excluded_candidates": excluded[:10], "excluded_summary": excluded_summary,
            "ranked_summary": {"count": len(ranked), "shown": len(top),
                               "hidden_tiers": dict(sorted(hidden_tiers.items(), reverse=True))},
            "reset": chosen["reset"],
            "score_breakdown": chosen["score_breakdown"], "context_window": chosen["context_window"],
            "tier_source": chosen["tier_source"], "tier_basis": chosen["tier_basis"], "reset_observations": reset_observations,
            **({"review_evidence_basis": chosen["tier_basis"]["review_evidence_basis"]}
               if "review_evidence_basis" in chosen["tier_basis"] else {}),
            "characteristics": chosen["characteristics"],
            "eta_seconds": chosen["eta_seconds"], "throughput": chosen["throughput"],
            **({"quota_admission": chosen["quota_admission"]} if chosen.get("quota_admission") else {}),
            **({"downgrade_fallback": True} if downgrade_fallback else {}),
            **({"verifiability": norm_verifiability} if norm_verifiability else {}),
            **({"change_risk": norm_change_risk} if norm_change_risk else {}),
            **({"strict_quality_floor": True} if strict_quality_floor else {}),
            **({"stall_rate": chosen["stall_rate"], "stall_attempts": chosen["stall_attempts"]}
               if stall_affected else {}),
            **({"stall_rate_demoted": demoted_stalled} if demoted_stalled else {}),
            **({"liveness": {"avoided_bindings": list(avoid_bindings), "avoided_upstreams": sorted(avoid_upstreams),
                             "rank": chosen["liveness_rank"], "fallback": liveness_fallback,
                             "stall_tier": stall_tier}}
               if avoid_bindings or avoid_upstreams or liveness_fallback or stall_tier else {})}


def prior_characteristics(model: str) -> dict[str, Any]:
    """Conservative bootstrap windows, replaced by metadata/evidence/Owner values.

    Unknown ids use 128k. The versioned exact-id table supplies other
    conservative estimates, not guarantees. Vision is unknown by default.
    """
    from .routing_capabilities import PRIOR_MODELS
    return {"context_window": 128_000, "input_modalities": ["text"],
            **PRIOR_MODELS.get(model.lower().rsplit("/", 1)[-1], {})}


def _native_subscription_tie(current, alternative, overrides, profiles, *, now):
    if current["model_id"] not in {"gpt-6.2-astra", "gpt-6-astra"} or alternative["model_id"] != "gpt-6.3-astra":
        return None
    for row in (current, alternative):
        evidence = row.get("native_subscription_evidence") or {}
        available = row["availability"]
        # A managed login is weaker evidence than a recent successful call.
        # The timestamps can differ across models on the same account.
        if (available.get("state") != "AVAILABLE" or available.get("penalty", 0) != 0
                or not all(type(available.get(k)) in (int, float) and math.isfinite(available[k])
                           for k in ("observed_at", "expires_at"))
                or not available["observed_at"] <= now < available["expires_at"]
                or not execution_reliability(profiles.get(row["binding_id"], {}), "code")["reliable"]):
            return None
        if (row.get("executor_id") != "codex" or row.get("native_account") is not True
                or (row.get("review_connection") or {}).get("auth_method") != "external_cli_session"
                or row.get("cost_class") != "subscription" or row.get("unproven")
                or row.get("tier_source") in {"owner_table", "owner_override"}
                or row.get("availability_rank") != 0 or row.get("liveness_rank") != LIVENESS_CLEAN
                or row.get("quota_penalty") or (row.get("quota_admission") or {}).get("decision") not in (None, "ok")
                or (row.get("quota") or {}).get("decision") not in {None, "ok"}
                or not row.get("account_ref") or not row.get("connection_id")
                or not isinstance(evidence, Mapping) or evidence.get("account_ref") != row.get("account_ref")
                or evidence.get("basis") != "native_subscription_included_usage"
                or not all(type(evidence.get(k)) in (int, float) and math.isfinite(evidence[k])
                           for k in ("observed_at", "valid_until"))
                or not evidence["observed_at"] <= now < evidence["valid_until"]
                or overrides.get(row["binding_id"])
                or row["score_breakdown"].get("credit_multiplier_source") not in {"default", "unknown"}):
            return None
    if any(current.get(k) != alternative.get(k) for k in
           ("account_ref", "connection_id", "score", "tier", "refusal_risk", "stall_rate_rank")):
        return None
    if current["model_id"] == "gpt-6.2-astra":
        return {"reason": "included_usage_vs_gpt_6_2_astra", "included_usage_ratio": 3,
                "source": "https://help.openai.com/en/articles/20001354-choosing-a-model-in-chatgpt"}
    old = current.get("tier_basis", {}).get("benchmark", {})
    new = alternative.get("tier_basis", {}).get("benchmark", {})
    if (old.get("confidence") == new.get("confidence") == "high"
            and old.get("snapshot_id") and old.get("snapshot_id") == new.get("snapshot_id")
            and all(type(b.get("percentile")) in (int, float) and 0 <= b["percentile"] <= 1 for b in (old, new))
            and new["percentile"] > old["percentile"]):
        return {"reason": "stronger_code_benchmark_same_snapshot", "snapshot_id": new["snapshot_id"]}
    return None
