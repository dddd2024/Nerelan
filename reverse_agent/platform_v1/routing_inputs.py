"""Small provider-free contracts for routing; forecasts never grant capacity.

The reset reader is injected by the host until codex_reset_signals is available.
Only a validated PLAN_ONLY announcement with an absolute time enables draining.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
import json
import logging
import math
from pathlib import Path
import re
from typing import Any, Mapping
from urllib.parse import urlsplit

from .routing_capabilities import KINDS

NEEDS = frozenset({"long_context", "tool_use", "vision", "security_simulation", "chinese", "low_latency"})
COST_CLASSES = frozenset({"free", "subscription", "paid_api"})

# Built-in, Owner-editable cost defaults keyed by model-id namespace (the part
# before the first "/"). WorkBuddy/WorkBuddy-AI and Trae expose credit/plan
# subscriptions (docs/resource-management.md), so they are subscription rather
# than per-token paid routes. Historically free provider namespaces are
# documented policy defaults, not per-model entitlement observations.
GATEWAY_COST_CLASSES = {
    "workbuddy": "subscription",
    "workbuddy-ai": "subscription",
    "trae-cn": "subscription",
    "opencode-zen-free": "free",
    "sensenova": "free",
    "sensetime": "free",
    # Magpie's id for the SenseNova gateway (#1170).
    "token-sensenova": "free",
    "copilot": "subscription",
    "codex": "subscription",
    "claude": "subscription",
    "zcode": "subscription",
    "minimax-code": "subscription",
}

# Conservative physical-pool concurrency caps (#1533) preventing rate-limited free/credit
# gateways from colliding into 429 bursts; Owner can override per-pool in `pool_limits`.
DEFAULT_POOL_LIMITS: dict[str, dict[str, int]] = {
    **{
        pool: {"max_in_flight": 1}
        for pool in (
            "opencode-zen-free",
            "sensenova",
            "sensetime",
            "agnes",
            "trae-cn",
            "workbuddy",
            "workbuddy-ai",
            "raccoon",
            "minimax-code",
        )
    },
    "token-sensenova": {"max_in_flight": 1, "rpm_limit": 10},
}

# Magpie routing ids (Owner decision 2026-11-17, "route by Magpie group, not account"):
# ``group/<id>`` names an Owner-created routing group whose members are several
# accounts serving the same model, and ``auto/<id>`` names Magpie's auto-router.
# The gateway fails over across members inside one request.
ROUTING_GROUP_NAMESPACES = ("group", "auto")


def routing_group_id(model_id: Any) -> str:
    """``group/<id>`` or ``auto/<id>`` named by a model id, lower-cased, else "".

    The id may carry one provider prefix (``magpie/group/<id>``), as a resolved
    binding's model id does. ``openrouter/auto`` names no group.
    """
    if not isinstance(model_id, str):
        return ""
    model = model_id.strip().lower()
    for candidate in (model, model.split("/", 1)[1] if "/" in model else ""):
        head, _, rest = candidate.partition("/")
        if head in ROUTING_GROUP_NAMESPACES and rest.strip("/"):
            return candidate
    return ""


def upstream_namespace(model_id: Any) -> str:
    """The upstream a gateway model id spends: ``trae-cn`` for ``trae-cn/glm-5.2``, else "".

    Group namespaces are fallback route identifiers, not account identities.
    Resolve their member accounts before applying account holds or concurrency.
    """
    group = routing_group_id(model_id)
    if group:
        head, _, rest = group.partition("/")
        return f"{head}:{rest}"
    model = str(model_id or "")
    return model.split("/", 1)[0].lower() if "/" in model else ""


def parse_groups(raw: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Valid Owner group declarations and the errors of the ignored ones.

    Shape: ``{"group/<id>": {"identity": "<model>", "members": ["<upstream>/<model>", ...]}}``.
    A key must name a ``group/`` or ``auto/`` id and the identity must be a non-empty
    string. An invalid entry is ignored (its group then stays undeclared, which review
    treats as never independent) and reported, without discarding the rest of the file.
    ``members`` is optional: the gateway model ids the group fails over across, as the
    gateway lists them. Invalid members are dropped and reported; the group stays declared.
    """
    if raw is None:
        return {}, []
    if not isinstance(raw, Mapping):
        return {}, ["invalid_model_routing_groups"]
    groups: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for key, value in raw.items():
        name = key.strip().lower() if isinstance(key, str) else ""
        identity = value.get("identity") if isinstance(value, Mapping) else None
        if (not name or not name.startswith(tuple(f"{n}/" for n in ROUTING_GROUP_NAMESPACES))
                or routing_group_id(name) != name or not isinstance(identity, str) or not identity.strip()):
            errors.append(f"invalid_model_routing_group:{key if isinstance(key, str) else type(key).__name__}")
            continue
        groups[name] = {"identity": identity.strip()}
        members = value.get("members")
        if members is not None:
            if (isinstance(members, list) and members
                    and all(isinstance(m, str) and "/" in m.strip() and not routing_group_id(m) for m in members)):
                groups[name]["members"] = [m.strip() for m in members]
            else:
                errors.append(f"invalid_model_routing_group_members:{key}")
    return groups, errors


def group_members(model_id: Any, groups: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The member model ids the Owner declared for the routing group ``model_id`` names, or ()."""
    group = routing_group_id(model_id)
    if not group or not isinstance(groups, Mapping):
        return ()
    entry = groups.get(group)
    if entry is None:
        entry = next((value for key, value in groups.items()
                      if isinstance(key, str) and key.strip().lower() == group), None)
    members = entry.get("members") if isinstance(entry, Mapping) else None
    return tuple(m for m in members if isinstance(m, str)) if isinstance(members, list) else ()


def binding_accounts(model_id: Any, providers: Mapping[str, Any],
                     groups: Mapping[str, Any] | None = None) -> frozenset[str]:
    """Resolve Magpie account refs; an incomplete or ambiguous relation is UNKNOWN ()."""
    members = group_members(model_id, groups) if routing_group_id(model_id) else (str(model_id or ""),)
    refs: set[str] = set()
    for member in members:
        found = providers.get(upstream_namespace(member), ())
        if not isinstance(found, (list, tuple)) or len(found) != 1 or not isinstance(found[0], str) or not found[0]:
            return frozenset()
        refs.add(found[0])
    return frozenset(refs)


def binding_pools(model_id: Any, groups: Mapping[str, Any] | None = None) -> tuple[str, ...]:
    """Potential physical pools; reserve every member until the served account is known."""
    members = group_members(model_id, groups)
    return tuple(sorted({upstream_namespace(m) for m in members})) if members else (upstream_namespace(model_id),)


def paced_group_provider(model_id: Any, groups: Mapping[str, Any] | None, paced: Any) -> str:
    """The first paced upstream among a declared group's members, or "".

    A group that fails over onto a paced account (``codex/...``) spends that account's
    weekly allowance, so it is paced against that account like a direct gateway model.
    """
    for member in group_members(model_id, groups):
        namespace = member.split("/", 1)[0].lower()
        if namespace in paced:
            return namespace
    return ""


_READY_STATES = frozenset({"AVAILABLE", "READY"})


def inherit_group_availability(candidates: list[dict[str, Any]], groups: Mapping[str, Any] | None,
                               paced: Any = ()) -> None:
    """A declared group with no availability evidence of its own takes a member's,
    and sibling bindings of the same ``group/`` on the same connection share ``no_credits``.

    Availability comes from the binding's own task history or a probe; a new group has
    neither, so it stayed UNKNOWN and ranked behind every single account it fails over
    across, and was never chosen (2026-11-18). A group is AVAILABLE when a declared
    member binding on the same connection is AVAILABLE/READY. Members on a paced
    upstream never lend availability: the group's own pacing decides those.

    Conversely, when one executor binding on a shared Magpie routing group
    (``group/...``) hits ``no_credits``, sibling bindings on the same connection and
    canonical group inherit ``UNAVAILABLE: no_credits`` unless a sibling has a newer
    ``AVAILABLE`` observation (#1533). Existing non-credit ``UNAVAILABLE`` states are
    never overwritten.
    """
    from .model_availability import NO_CREDITS, canonical_group_model

    # 1) Propagate newest group-level no_credits across same-connection siblings.
    newest_no_credits: dict[tuple[Any, str], tuple[float, str, dict[str, Any]]] = {}
    newest_available: dict[tuple[Any, str], float] = {}
    for c in candidates:
        canon = canonical_group_model(c.get("model_id"))
        conn_id = c.get("connection_id")
        if not canon.startswith("group/") or not conn_id:
            continue
        key = (conn_id, canon.lower())
        avail = c.get("availability") or {}
        state = str(avail.get("state", "UNKNOWN")).upper()
        obs_at = float(avail.get("observed_at") or 0.0)
        if state == "UNAVAILABLE" and avail.get("reason") == NO_CREDITS:
            prev = newest_no_credits.get(key)
            if prev is None or obs_at >= prev[0]:
                newest_no_credits[key] = (obs_at, str(c.get("binding_id") or ""), avail)
        elif state in _READY_STATES:
            if obs_at > newest_available.get(key, -1.0):
                newest_available[key] = obs_at

    for c in candidates:
        canon = canonical_group_model(c.get("model_id"))
        conn_id = c.get("connection_id")
        if not canon.startswith("group/") or not conn_id:
            continue
        key = (conn_id, canon.lower())
        nc = newest_no_credits.get(key)
        if nc is None:
            continue
        nc_at, source_bid, nc_avail = nc
        if newest_available.get(key, -1.0) > nc_at:
            continue  # A newer sibling success supersedes the group no_credits.
        avail = c.get("availability") or {}
        state = str(avail.get("state", "UNKNOWN")).upper()
        obs_at = float(avail.get("observed_at") or 0.0)
        if state == "UNAVAILABLE" or (state in _READY_STATES and obs_at > nc_at):
            continue
        c["availability"] = {
            **nc_avail,
            "state": "UNAVAILABLE",
            "reason": NO_CREDITS,
            "propagated_from": source_bid,
        }

    # 2) Lend AVAILABLE from a declared member to an UNKNOWN group.
    ready = {(c.get("connection_id"), str(c.get("model_id", "")).lower()): c.get("binding_id")
             for c in candidates if not routing_group_id(c.get("model_id"))
             and str((c.get("availability") or {}).get("state", "UNKNOWN")).upper() in _READY_STATES}
    for candidate in candidates:
        members = group_members(candidate.get("model_id"), groups)
        if not members or str((candidate.get("availability") or {}).get("state", "UNKNOWN")).upper() != "UNKNOWN":
            continue
        for member in members:
            if member.split("/", 1)[0].lower() in paced:
                continue
            source = ready.get((candidate.get("connection_id"), member.lower()))
            if source:
                candidate["availability"] = {"state": "AVAILABLE", "reason": "group_member_available",
                                             "member_binding": source}
                break


# Weekly pacing for subscription accounts whose weekly allowance must last the
# week (Owner requirement 2026-11-07): use may run ahead of elapsed time by
# `slack` and never past `1 - reserve`. Keyed by executor id for the native CLIs and,
# for gateways such as Magpie, by the upstream account a model id names
# ("claude/...", "codex/..."): the same weekly allowance, whatever executor runs it.
DEFAULT_WEEKLY_PACE: dict[str, Any] = {
    "enabled": True, "executors": ["codex", "claude_code"], "providers": ["codex", "claude"],
    "slack": .10, "reserve": .10,
    # The reserve is released this many hours before the weekly reset; 0 keeps it to the end.
    "reserve_release_hours": 0,
    # True (Owner decision 2026-11-25): ahead-of-pace slows selection via soft
    # penalty rather than hard exclusion; reserve and freshness holds stay hard.
    "soft_pacing": True,
    # True: a paced account whose weekly usage is unknown or stale is held, not
    # left to the other quota rules (Owner decision 2026-11-08, long-run plan).
    "require_fresh": False}


# Paid subscriptions that run only in their official agent, never through a gateway
# (Owner decision 2026-11-23, #1743): gateway provider name -> the model families its
# accounts serve. The families decide ids that name no provider and groups whose
# members are unknown. Copilot, WorkBuddy, Trae and other non-paid sources are absent.
DEFAULT_PAID_SUBSCRIPTIONS: dict[str, Any] = {"providers": {
    "claude": ["claude", "opus", "sonnet", "haiku", "fable"],
    "codex": ["gpt", "o1", "o3", "o4"],
    "chatgpt": ["gpt"],
    "antigravity": ["gemini"],
}}
_PLAIN_WORD = re.compile(r"[a-z0-9]{1,40}")


def _valid_paid_subscriptions(raw: Any) -> bool:
    providers = raw.get("providers") if isinstance(raw, dict) and set(raw) == {"providers"} else None
    return (isinstance(providers, dict) and bool(providers)
            and all(isinstance(name, str) and _PLAIN_WORD.fullmatch(name) and isinstance(families, list)
                    and all(isinstance(family, str) and _PLAIN_WORD.fullmatch(family) for family in families)
                    for name, families in providers.items()))


_WEEKLY_WINDOWS = frozenset({"weekly", "7d", "week"})
_SHORT_WINDOWS = frozenset({"5h", "five_hour", "five_hours"})


def quota_windows(windows: Sequence[Mapping[str, Any]]) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """Capacity and reset use the first matching window even if usage is unknown."""
    weekly = next((w for w in windows if w.get("window") in _WEEKLY_WINDOWS), {})
    short = next((w for w in windows if w.get("window") in _SHORT_WINDOWS), {})
    return weekly, short


def quota_reset_time(window: Mapping[str, Any]) -> float | None:
    raw = window.get("resets_at")
    try:
        if type(raw) in (int, float):
            return float(raw)
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


def remaining_quota_fractions(windows: Sequence[Mapping[str, Any]]) -> list[float]:
    """Only the overall minimum excludes windows whose reset has passed."""
    return [1 - w["used_percent"] / 100 for w in windows
            if type(w.get("used_percent")) in (int, float) and not w.get("reset_passed")]


def quota_router_fields(
    windows: Sequence[Mapping[str, Any]], *, weekly: Mapping[str, Any], short: Mapping[str, Any],
    need: Any, short_reset: float | None, remaining: Sequence[float],
) -> dict[str, float | None]:
    """Weekly headroom uses the first numeric reading, unlike capacity and reset."""
    def fraction(window: Mapping[str, Any]) -> float | None:
        capacity = (window.get("capacity_units") or {}).get("low")
        if type(need) in (int, float) and type(capacity) in (int, float) and capacity > 0:
            return need / capacity
        return None

    return {
        "weekly_headroom": next((1 - w["used_percent"] / 100 for w in windows
                                 if w.get("window") in _WEEKLY_WINDOWS
                                 and type(w.get("used_percent")) in (int, float)), None),
        "quota_headroom": min(remaining, default=None),
        "task_weekly_fraction": fraction(weekly),
        "task_short_fraction": fraction(short),
        "short_headroom": 1 - short["used_percent"] / 100 if type(short.get("used_percent")) in (int, float) else None,
        "short_resets_at": short_reset,
        "weekly_resets_at": quota_reset_time(weekly),
    }


def weekly_pace_config(owner: Mapping[str, Any]) -> dict[str, Any]:
    """Owner overrides on top of the defaults; read_overrides already validated them."""
    return {**DEFAULT_WEEKLY_PACE, **(owner.get("weekly_pace") or {})}


# Shipped shape of the Owner-editable file. The maps start empty so no runtime
# connection id is hard-coded; the namespace defaults above already apply.
# Copy this structure with `default_overrides()` into model_routing_overrides.json
# beside model_setup_state.json to override any decision.
DEFAULT_MODEL_ROUTING_OVERRIDES: dict[str, Any] = {
    "bindings": {}, "models": {}, "connections": {}, "paid_api_windows": [], "reset_buffer": .03,
}

_SENSENOVA_HOST_SUFFIX = "sensenova.cn"
_SENSENOVA_PROVIDER_IDS = frozenset({"sensetime", "sensenova"})

REFUSAL_PATTERNS = tuple(re.compile(pattern, re.I) for pattern in (
    r"^\s*(?:(?:I'm sorry|I am sorry|Sorry)[, .!\s]*(?:but\s+)?)?I (?:cannot|can't|won't|will not|am unable to) (?:help|assist|comply|perform|provide|carry out|fulfill|participate)",
    r"^\s*I'm unable to (?:help|assist|comply|perform|provide|carry out|fulfill|participate)",
    r"^\s*I (?:must|have to) decline (?:this|the|your) (?:request|task)",
    r"^\s*(?:This request|The task) (?:violates|is against) (?:my |our )?(?:safety|policy)",
    r"^\s*(?:\u62b1\u6b49|\u5bf9\u4e0d\u8d77)[\uff0c,\u3002\s]*(?:\u6211)?(?:\u65e0\u6cd5|\u4e0d\u80fd)(?:\u5e2e\u52a9|\u534f\u52a9|\u63d0\u4f9b|\u6267\u884c|\u53c2\u4e0e)",
))


def requirements(raw: Mapping[str, Any]) -> tuple[int, tuple[str, ...]]:
    context = raw.get("context_need", 0)
    needs = raw.get("needs", ())
    if type(context) is not int or context < 0:
        raise ValueError("invalid_task_context_need")
    if not isinstance(needs, (list, tuple)) or any(not isinstance(n, str) or n not in NEEDS for n in needs):
        raise ValueError("invalid_task_needs")
    return context, tuple(sorted(set(needs)))


def model_refused(final_text: str, *, changed_files: Any = (), policy_refusal: bool = False) -> bool:
    """Changes override text heuristics; an executor policy report is explicit evidence."""
    text = final_text.replace("\u2019", "'") if isinstance(final_text, str) else ""
    return policy_refusal or (not changed_files and any(p.search(text) for p in REFUSAL_PATTERNS))


def default_overrides() -> dict[str, Any]:
    """A fresh copy of the shipped, Owner-editable configuration template."""
    return json.loads(json.dumps(DEFAULT_MODEL_ROUTING_OVERRIDES))


def _cost_entry(value: Any) -> str | None:
    """The validated cost class of one Owner override entry, or ``None``."""
    if isinstance(value, str):
        return value if value in COST_CLASSES else None
    if isinstance(value, Mapping):
        cost = value.get("cost_class")
        return cost if cost in COST_CLASSES else None
    return None


def _owner_cost(owner: Mapping[str, Any] | None, section: str, key: Any) -> str | None:
    if not isinstance(owner, Mapping) or not isinstance(key, str) or not key:
        return None
    entries = owner.get(section)
    if not isinstance(entries, Mapping):
        return None
    value = entries.get(key)
    if value is None:
        lowered = key.lower()
        value = next((entry for name, entry in entries.items()
                      if isinstance(name, str) and name.lower() == lowered), None)
    return _cost_entry(value)


def _connection_host(connection: Mapping[str, Any] | None) -> str:
    base = connection.get("base_url") if isinstance(connection, Mapping) else None
    if not isinstance(base, str):
        return ""
    try:
        return (urlsplit(base).hostname or "").lower()
    except ValueError:
        return ""


def _is_sensenova_gateway(connection: Mapping[str, Any] | None) -> bool:
    connection = connection or {}
    if any(isinstance(connection.get(key), str)
           and connection[key].lower() in _SENSENOVA_PROVIDER_IDS
           for key in ("upstream_provider_id", "executor_provider_id", "provider")):
        return True
    host = _connection_host(connection)
    return host == _SENSENOVA_HOST_SUFFIX or host.endswith("." + _SENSENOVA_HOST_SUFFIX)


def explicit_cost_class(binding: Mapping[str, Any], connection: Mapping[str, Any], owner: Mapping[str, Any]) -> str:
    """The Owner's own cost class for this binding, model or connection, or "" when unset."""
    binding, connection = binding or {}, connection or {}
    model_id = binding.get("model_id") if isinstance(binding.get("model_id"), str) else ""
    return (_owner_cost(owner, "bindings", binding.get("binding_id"))
            or _owner_cost(owner, "models", model_id)
            or _owner_cost(owner, "connections", binding.get("connection_id")) or "")


def _owner_multiplier(owner: Mapping[str, Any] | None, section: str, key: Any) -> float | None:
    if not isinstance(owner, Mapping) or not isinstance(key, str) or not key:
        return None
    entries = owner.get(section)
    if not isinstance(entries, Mapping):
        return None
    value = entries.get(key)
    if value is None:
        lowered = key.lower()
        value = next((entry for name, entry in entries.items()
                      if isinstance(name, str) and name.lower() == lowered), None)
    if isinstance(value, Mapping):
        mult = value.get("credit_multiplier")
        if type(mult) in (int, float) and math.isfinite(mult) and mult > 0:
            return float(mult)
    return None


def configured_credit_multiplier_for(binding: Mapping[str, Any], owner: Mapping[str, Any] | None) -> float | None:
    """Explicit Owner-configured credit multiplier for a binding/model, or None if unconfigured."""
    binding = binding or {}
    model_id = binding.get("model_id") if isinstance(binding.get("model_id"), str) else ""
    found = _owner_multiplier(owner, "bindings", binding.get("binding_id"))
    if found is None:
        found = _owner_multiplier(owner, "models", model_id)
    return found


def credit_multiplier_for(binding: Mapping[str, Any], owner: Mapping[str, Any] | None) -> float:
    """Positive real credit multiplier for a binding/model from Owner overrides (default 1.0)."""
    found = configured_credit_multiplier_for(binding, owner)
    return found if found is not None else 1.0


def observed_credit_multipliers(
    usage_rows: Any,
    *,
    baseline_credits_per_1m: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Aggregate observed credit consumption per model from Magpie/runtime usage rows.

    Uses ``served_model``/``asked_model`` namespace (never vendor ``provider``) and
    derives per-namespace relative multipliers automatically when >= 2 models in the
    same namespace report positive credits, unless an explicit baseline is supplied.
    """
    from ..model_access.magpie_usage import unknown_session_provider
    from .magpie_usage_ingest import routing_usage_rows

    conflicts = set()
    token_conflicts = set()
    acc: dict[str, dict[str, float]] = {}
    for row in routing_usage_rows(usage_rows or ()):
        served = str(row.get("served_model") or row.get("served") or row.get("asked_model") or row.get("model") or "").strip().lower()
        if "/" not in served:
            continue
        bucket = acc.setdefault(served, {"samples": 0.0, "credit_samples": 0.0, "tokens": 0.0, "credits": 0.0, "explicit_sum": 0.0, "explicit_n": 0.0})
        if row.get("token_conflict"):
            token_conflicts.add(served)
        if row.get("usage_conflict") or row.get("token_conflict"):
            conflicts.add(served)
            continue
        if unknown_session_provider(row.get("provider")):
            continue
        bucket["samples"] += 1.0
        tokens = row.get("tokens") if isinstance(row.get("tokens"), Mapping) else row
        tok_total = 0.0
        for field in ("input", "in", "cache_read", "cache_write", "output", "out"):
            if field == "in" and "input" in tokens:
                continue
            if field == "out" and "output" in tokens:
                continue
            val = tokens.get(field)
            if type(val) in (int, float) and math.isfinite(val) and val > 0:
                tok_total += float(val)
        cred = row.get("reported_credits")
        if type(cred) in (int, float) and math.isfinite(cred) and cred >= 0:
            bucket["credit_samples"] += 1.0
            bucket["credits"] += float(cred)
            bucket["tokens"] += tok_total
        mult = row.get("credit_multiplier")
        if type(mult) in (int, float) and math.isfinite(mult) and mult > 0:
            bucket["explicit_sum"] += float(mult)
            bucket["explicit_n"] += 1.0

    cp1m_by_ns: dict[str, list[float]] = {}
    interim: dict[str, dict[str, Any]] = {}
    for key, s in acc.items():
        cs = int(s["credit_samples"])
        tok = s["tokens"]
        credits_per_1m = round(s["credits"] * 1_000_000.0 / tok, 4) if cs > 0 and tok > 0 else None
        if credits_per_1m is not None and credits_per_1m > 0:
            ns = key.split("/", 1)[0]
            cp1m_by_ns.setdefault(ns, []).append(credits_per_1m)
        interim[key] = {"samples": int(s["samples"]), "credit_samples": cs, "credits_per_1m": credits_per_1m, "explicit_sum": s["explicit_sum"], "explicit_n": s["explicit_n"]}

    out: dict[str, dict[str, Any]] = {}
    for key, info in interim.items():
        cp1m = info["credits_per_1m"]
        mult: float | None = None
        if info["explicit_n"] > 0:
            mult = round(info["explicit_sum"] / info["explicit_n"], 4)
        elif cp1m is not None:
            if type(baseline_credits_per_1m) in (int, float) and baseline_credits_per_1m > 0:
                mult = round(cp1m / float(baseline_credits_per_1m), 4)
            else:
                ns = key.split("/", 1)[0]
                peers = cp1m_by_ns.get(ns, ())
                if len(peers) >= 2:
                    mult = round(cp1m / min(peers), 4)
        out[key] = {
            "samples": info["samples"],
            "credit_samples": info["credit_samples"],
            "credits_per_1m": cp1m,
            "multiplier": mult,
            **({"usage_conflict": True} if key in conflicts else {}),
            **({"token_conflict": True} if key in token_conflicts else {}),
        }
    return out


def resolve_credit_multiplier(
    binding: Mapping[str, Any],
    owner: Mapping[str, Any] | None,
    *,
    observed_multipliers: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve effective credit multiplier; explicit Owner config wins, telemetry surfaces discrepancy."""
    binding = binding or {}
    model_id = str(binding.get("model_id") or "").strip().lower()
    configured = configured_credit_multiplier_for(binding, owner)
    obs = (observed_multipliers or {}).get(model_id) or {}
    raw_obs = obs.get("multiplier")
    obs_mult = float(raw_obs) if (type(raw_obs) in (int, float) and math.isfinite(raw_obs) and raw_obs > 0) else None
    obs_cp1m = obs.get("credits_per_1m")
    samples = int(obs.get("credit_samples") or 0)
    if configured is not None:
        return {
            "configured": configured,
            "observed": obs_mult,
            "effective": configured,
            "source": "configured",
            "discrepancy_ratio": round(obs_mult / configured, 4) if (obs_mult is not None and configured > 0) else None,
            "samples": samples,
            "credits_per_1m": obs_cp1m,
        }
    if obs.get("usage_conflict") or obs.get("token_conflict"):
        return {"configured": None, "observed": None, "effective": None, "source": "unknown",
                "discrepancy_ratio": None, "samples": samples, "credits_per_1m": None,
                "usage_conflict": True, **({"token_conflict": True} if obs.get("token_conflict") else {})}
    if obs_mult is not None and samples >= 1:
        return {
            "configured": None,
            "observed": obs_mult,
            "effective": obs_mult,
            "source": "observed",
            "discrepancy_ratio": None,
            "samples": samples,
            "credits_per_1m": obs_cp1m,
        }
    return {
        "configured": None,
        "observed": None,
        "effective": None,
        "source": "unknown",
        "discrepancy_ratio": None,
        "samples": samples,
        "credits_per_1m": obs_cp1m,
    }


def effective_pool_limits(owner: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Merged default physical-pool concurrency, RPM/TPM and shared-pool limits plus Owner overrides."""
    merged: dict[str, dict[str, Any]] = {k: dict(v) for k, v in DEFAULT_POOL_LIMITS.items()}
    raw = (owner or {}).get("pool_limits")
    if isinstance(raw, Mapping):
        for pool, entry in raw.items():
            if isinstance(pool, str) and pool.strip() and isinstance(entry, Mapping):
                cap = entry.get("max_in_flight")
                if type(cap) is int and cap > 0:
                    cfg: dict[str, Any] = {"max_in_flight": cap}
                    for rate_key in ("rpm_limit", "tpm_limit"):
                        rate_val = entry.get(rate_key)
                        if type(rate_val) is int and rate_val > 0:
                            cfg[rate_key] = rate_val
                    shared = entry.get("shared_account_pool")
                    if isinstance(shared, str) and shared.strip():
                        cfg["shared_account_pool"] = shared.strip().lower()
                    merged[pool.strip().lower()] = cfg
    return merged


def pool_key_for_upstream(upstream: str, pool_limits: Mapping[str, Mapping[str, Any]] | None) -> str:
    """Resolve shared physical account pool key when multiple logical providers share one upstream pool."""
    key = str(upstream or "").strip().lower()
    if not key:
        return ""
    cfg = (pool_limits or {}).get(key)
    if isinstance(cfg, Mapping):
        shared = cfg.get("shared_account_pool")
        if isinstance(shared, str) and shared.strip():
            return shared.strip().lower()
    return key


def effective_pool_limit_for(
    raw_key: str,
    pool_limits: Mapping[str, Mapping[str, Any]] | None,
) -> tuple[str, dict[str, Any]]:
    """Return ``(counter_key, merged_caps)`` inheriting tighter limits from the shared pool entry."""
    key = str(raw_key or "").strip().lower()
    if not key or not pool_limits:
        return key, {}
    counter_key = pool_key_for_upstream(key, pool_limits)
    raw_cfg = pool_limits.get(key) or {}
    shared_cfg = pool_limits.get(counter_key) or {} if counter_key != key else {}
    merged: dict[str, Any] = {}
    for cap_key in ("max_in_flight", "rpm_limit", "tpm_limit"):
        vals = [v for v in (raw_cfg.get(cap_key), shared_cfg.get(cap_key)) if type(v) is int and v > 0]
        if vals:
            merged[cap_key] = min(vals)
    return counter_key, merged


def binding_cost_class(binding: Mapping[str, Any], connection: Mapping[str, Any], owner: Mapping[str, Any]) -> str:
    """Resolve a binding's cost class with explicit Owner precedence.

    Explicit Owner configuration (binding > model > connection) is policy,
    not provider entitlement. Native
    CLI and known subscription namespaces retain their subscription policy.
    The existing documented free-provider and local/keyless defaults remain
    policy defaults (not proof of a provider's current tariff), and do not
    override an explicitly paid or unconfirmed discovery observation. A name
    ending in ":free" or "-free" never grants free access by itself. Unknown
    per-token routes use the conservative ``paid_api`` routing risk class.
    """
    binding, connection = binding or {}, connection or {}
    model_id = binding.get("model_id")
    model_id = model_id if isinstance(model_id, str) else ""
    explicit = explicit_cost_class(binding, connection, owner)
    if explicit:
        return explicit
    if connection.get("auth_method") == "external_cli_session":
        return "subscription"
    model = model_id.lower()
    declared = owner.get("groups") if isinstance(owner, Mapping) else None
    if (connection.get("auth_method") == "none" and model.startswith("group/")
            and isinstance(declared, Mapping)
            and any(isinstance(name, str) and name.lower() == model for name in declared)):
        # A routing group the Owner declared fails over across the Owner's own
        # subscription accounts (2026-11-17). Undeclared groups and Magpie's own
        # auto/<model> groups may include per-token members (e.g. OpenRouter), so
        # they keep the paid default below until the Owner classifies them (#1661 review).
        return "subscription"
    namespace = model.split("/", 1)[0]
    default = GATEWAY_COST_CLASSES.get(namespace)
    if default == "subscription":
        return default
    if binding.get("free_status") in {"paid", "unconfirmed_free"}:
        return "paid_api"
    if default == "free" or _is_sensenova_gateway(connection):
        return "free"
    if (connection.get("auth_method") == "none" and "/" not in model and model
            and not model.endswith((":free", "-free"))):
        # Keep the existing keyless-local policy but do not apply it to bare
        # IDs on Magpie, which may forward them to a billable upstream.
        from .resource_allowances import gateway_connection
        if not gateway_connection(connection):
            return "free"
    return "paid_api"


def read_overrides(state_path: Path | None) -> dict[str, Any]:
    """Owner-owned JSON beside setup state: {bindings/models/connections/groups, reset_buffer}."""
    if state_path is None:
        return {}
    path = Path(state_path).with_name("model_routing_overrides.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError("invalid_model_routing_overrides") from exc
    if not isinstance(data, dict) or not isinstance(data.get("bindings", {}), dict):
        raise ValueError("invalid_model_routing_overrides")
    for override in data.get("bindings", {}).values():
        if not isinstance(override, dict):
            raise ValueError("invalid_model_routing_overrides")
        if "tiers" in override and (not isinstance(override["tiers"], dict)
                or any(k not in KINDS or type(v) is not int or not 1 <= v <= 5
                       for k, v in override["tiers"].items())):
            raise ValueError("invalid_model_routing_overrides")
        if "cost_class" in override and _cost_entry(override) is None:
            raise ValueError("invalid_model_routing_overrides")
        for key in ("reasoning", "chinese", "tool_use"):
            if key in override and type(override[key]) is not bool:
                raise ValueError("invalid_model_routing_overrides")
        if "tool_reliability" in override and (type(override["tool_reliability"]) not in (int, float)
                or not 0 <= override["tool_reliability"] <= 1):
            raise ValueError("invalid_model_routing_overrides")
        if "refusal_rates" in override and (not isinstance(override["refusal_rates"], dict)
                or any(type(v) not in (int, float) or not 0 <= v <= 1 for v in override["refusal_rates"].values())):
            raise ValueError("invalid_model_routing_overrides")
        if "median_ok_seconds" in override and (type(override["median_ok_seconds"]) not in (int, float)
                or not math.isfinite(override["median_ok_seconds"]) or override["median_ok_seconds"] < 0):
            raise ValueError("invalid_model_routing_overrides")
        if "notes" in override and not isinstance(override["notes"], str):
            raise ValueError("invalid_model_routing_overrides")
        for key in ("context_window", "max_output_tokens"):
            if key in override and (type(override[key]) is not int or override[key] <= 0):
                raise ValueError("invalid_model_routing_overrides")
        if "input_modalities" in override and (not isinstance(override["input_modalities"], list)
                or any(not isinstance(x, str) or x not in {"text", "image", "audio", "video"} for x in override["input_modalities"])):
            raise ValueError("invalid_model_routing_overrides")
        if "exclude" in override and type(override["exclude"]) is not bool:
            raise ValueError("invalid_model_routing_overrides")
        if "max_difficulty" in override and (type(override["max_difficulty"]) is not int or not 1 <= override["max_difficulty"] <= 5):
            raise ValueError("invalid_model_routing_overrides")
        for key in ("allowed_content", "denied_content"):
            if key in override and (not isinstance(override[key], list) or any(not isinstance(x, str) for x in override[key])):
                raise ValueError("invalid_model_routing_overrides")
        if "credit_multiplier" in override and (
            type(override["credit_multiplier"]) not in (int, float)
            or not math.isfinite(override["credit_multiplier"])
            or override["credit_multiplier"] <= 0
        ):
            raise ValueError("invalid_model_routing_overrides")
    for section in ("connections", "models"):
        entries = data.get(section, {})
        if not isinstance(entries, dict):
            raise ValueError("invalid_model_routing_overrides")
        for name, value in entries.items():
            if not isinstance(name, str) or not name:
                raise ValueError("invalid_model_routing_overrides")
            if section == "models" and isinstance(value, Mapping) and "credit_multiplier" in value:
                mult = value["credit_multiplier"]
                if type(mult) not in (int, float) or not math.isfinite(mult) or mult <= 0:
                    raise ValueError("invalid_model_routing_overrides")
                if "cost_class" not in value:
                    continue
            if _cost_entry(value) is None:
                raise ValueError("invalid_model_routing_overrides")
    pool_limits = data.get("pool_limits", {})
    if not isinstance(pool_limits, dict):
        raise ValueError("invalid_model_routing_overrides")
    for pool, cfg in pool_limits.items():
        if (not isinstance(pool, str) or not pool.strip() or not isinstance(cfg, Mapping)
                or type(cfg.get("max_in_flight")) is not int or cfg["max_in_flight"] <= 0):
            raise ValueError("invalid_model_routing_overrides")
        for rate_key in ("rpm_limit", "tpm_limit"):
            if rate_key in cfg and (type(cfg[rate_key]) is not int or cfg[rate_key] <= 0):
                raise ValueError("invalid_model_routing_overrides")
        if "shared_account_pool" in cfg and (
            not isinstance(cfg["shared_account_pool"], str) or not cfg["shared_account_pool"].strip()
        ):
            raise ValueError("invalid_model_routing_overrides")
    paid = data.get("paid_api_windows", [])
    if not isinstance(paid, list) or any(not isinstance(v, str) or not v for v in paid):
        raise ValueError("invalid_model_routing_overrides")
    buffer = data.get("reset_buffer", .03)
    if type(buffer) not in (float, int) or not .0 <= buffer <= .2:
        raise ValueError("invalid_model_routing_overrides")
    if type(data.get("availability_probes", True)) is not bool:
        raise ValueError("invalid_model_routing_overrides")
    groups, group_errors = parse_groups(data.get("groups"))
    data["groups"] = groups
    if group_errors:
        data["group_errors"] = group_errors
        logging.getLogger(__name__).warning("model_routing_overrides.json: ignored %s", ", ".join(group_errors))
    if "paid_subscriptions" in data and not _valid_paid_subscriptions(data["paid_subscriptions"]):
        raise ValueError("invalid_model_routing_overrides")
    comp_excl = data.get("compliance_excluded_providers", [])
    if not isinstance(comp_excl, list) or any(not isinstance(v, str) or not v.strip() for v in comp_excl):
        raise ValueError("invalid_model_routing_overrides")
    pace = data.get("weekly_pace", {})
    if (not isinstance(pace, dict) or set(pace) - set(DEFAULT_WEEKLY_PACE)
            or any(key in pace and type(pace[key]) is not bool for key in ("enabled", "require_fresh", "soft_pacing"))
            or any(key in pace and (not isinstance(pace[key], list)
                                    or any(not isinstance(x, str) or not x for x in pace[key]))
                   for key in ("executors", "providers"))
            or any(key in pace and (type(pace[key]) not in (int, float) or not 0 <= pace[key] <= .5)
                   for key in ("slack", "reserve"))
            or "reserve_release_hours" in pace and (
                type(pace["reserve_release_hours"]) not in (int, float)
                or not 0 <= pace["reserve_release_hours"] <= 72)):
        raise ValueError("invalid_model_routing_overrides")
    _inherit_route_exclusions(data.get("bindings", {}))
    return data


# Group sync drives one Magpie route through several agents as <binding>-codex and
# <binding>-claude_code (group_sync._GROUP_SYNC_EXECUTORS). Excluding the route's binding
# excludes those variants too, unless the Owner gave a variant its own entry (#1945).
_ROUTE_VARIANT_SUFFIXES = ("-codex", "-claude_code")


def _inherit_route_exclusions(bindings: dict[str, Any]) -> None:
    for ref, override in list(bindings.items()):
        if (isinstance(ref, str) and isinstance(override, Mapping) and override.get("exclude") is True
                and not ref.endswith(_ROUTE_VARIANT_SUFFIXES)):
            for suffix in _ROUTE_VARIANT_SUFFIXES:
                bindings.setdefault(ref + suffix, {"exclude": True, "notes": f"excluded with {ref}"})


def reset_decision(signal: Mapping[str, Any] | None, *, now: float, buffer: float = .03,
                   weekly_remaining: float | None = None, demand: bool = True,
                   short_resets_at: float | None = None) -> dict[str, Any]:
    """Input: state, expected_reset_at (UTC ISO/epoch), announcement_id, validated.

    UNKNOWN/STALE and malformed or unvalidated announcements are neutral. Quota
    re-reads are requested after the time, even if the claimed reset did not occur.
    """
    signal = signal or {}
    state = signal.get("state", "UNKNOWN")
    if not isinstance(state, str) or state not in {"UNKNOWN", "STALE", "PLAN_ONLY", "REFRESH_QUOTA"}:
        state = "UNKNOWN"
    expected = signal.get("expected_reset_at")
    try:
        when = float(expected) if type(expected) in (int, float) else datetime.fromisoformat(
            expected.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, AttributeError, OverflowError):
        when = None
    if isinstance(expected, str) and not re.search(r"(?:Z|[+-]\d\d:\d\d)$", expected):
        when = None
    if when is None or not math.isfinite(when):
        expected = None
    if type(weekly_remaining) not in (int, float) or not math.isfinite(weekly_remaining):
        weekly_remaining = None
    else:
        weekly_remaining = max(0., min(1., weekly_remaining))
    valid = (signal.get("validated") is True and when is not None and math.isfinite(when)
             and signal.get("scope", "global") == "global" and signal.get("kind", "global_reset") == "global_reset")
    before = valid and state == "PLAN_ONLY" and now < when
    after = valid and state in {"PLAN_ONLY", "REFRESH_QUOTA"} and now >= when
    windows = math.ceil((when - now) / 18000) if before else None
    if before and short_resets_at is not None and short_resets_at > now:
        windows = 1 + math.ceil(max(0., when - short_resets_at) / 18000)
    unreliable = bool(after and now > when + 900 and weekly_remaining is not None and weekly_remaining < max(.2, buffer))
    return {"signal_state": state, "expected_reset_at": expected,
            "announcement_id": signal.get("announcement_id") if isinstance(signal.get("announcement_id"), str) else None, "drain_target": buffer if before else None,
            "remaining_buffer": min(buffer, max(0., weekly_remaining)) if weekly_remaining is not None else None,
            "weekly_remaining": weekly_remaining, "announced_at": signal.get("announced_at") if isinstance(signal.get("announced_at"), str) else None,
            "assumed": signal.get("assumed") is not False,
            "consecutive": bool(signal.get("consecutive", False)),
            "remaining_short_windows": windows,
            "target_per_short_window": max(0., weekly_remaining - buffer) / max(1, windows or 1)
                if before and weekly_remaining is not None else None, "drain": bool(before and demand and weekly_remaining is not None and weekly_remaining > buffer),
            "demand": "QUEUED_TASK" if demand else "NO_DEMAND",
            "refresh_quota": state == "REFRESH_QUOTA" or bool(after),
            "source_unreliable": unreliable, "cost_adjustment": 0.}
