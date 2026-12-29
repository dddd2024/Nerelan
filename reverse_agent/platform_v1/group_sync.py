"""Automated Magpie routing group planner & read-only sync foundation (#1664).

Builds ``group/<id>`` member recommendations from Magpie's live model catalog,
cached quota health, and observed prompt-cache / success / credit telemetry
without synthetic probe spam and while strictly excluding #1743 paid-subscription
gateway providers.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Iterable, Mapping, Sequence

from .model_router import _base_identity
from .resource_allowances import (account_windows, entitled_despite_account, own_window_spent, own_windows,
                                  read_allowances)
from .routing_inputs import DEFAULT_PAID_SUBSCRIPTIONS, GATEWAY_COST_CLASSES, read_overrides, routing_group_id

_SAFE_SLUG = re.compile(r"[^a-z0-9._-]+")
_IGNORED_NAMESPACES = frozenset({"group", "auto"})
_META_MODEL_LEAVES = frozenset({"auto", "default", "max-model"})
_DEFAULT_COMPLIANCE_EXCLUDED: frozenset[str] = frozenset()
_DIRECT_MODEL_WINDOW = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{1,80}$")
_GENERIC_WINDOW_NAMES = frozenset({
    "credits", "extra credits", "quota", "session", "requests", "usage", "balance",
    "plan", "subscription", "daily", "weekly", "monthly", "5h", "7d", "24h", "all",
    "default", "standard", "pro", "free", "total", "input", "output", "tokens",
})
_PLAN_EXPIRY_HORIZON_SECONDS = 7 * 86400.0
_GROUP_SYNC_EXECUTORS = ("opencode", "codex", "claude_code")
_UNKNOWN_QUOTA_REASONS = frozenset({
    "stale_reading",
    "read_deferred",
    "missing_windows",
    "no_read_time",
    "invalid_timestamp",
    "invalid_window",
    "invalid_schema",
    "duplicate_account",
})
_VERIFICATION_MAX_AGE_SECONDS = 86400.0


def _parse_utc_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _window_room(window: Any) -> float | None:
    """Remaining percent of one parsed quota window, else None."""
    if not isinstance(window, Mapping):
        return None
    if window.get("unlimited") is True:
        return 100.0
    remaining, used = window.get("remaining_percent"), window.get("used_percent")
    if type(remaining) in (int, float):
        return float(remaining)
    return 100.0 - float(used) if type(used) in (int, float) else None


def _price(value: Any) -> float | None:
    """A finite non-negative credit rate (never a bool), else None."""
    return float(value) if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def _is_unmetered_free_provider(provider: str) -> bool:
    p = str(provider or "").strip().lower()
    return GATEWAY_COST_CLASSES.get(p) == "free" or p.endswith("-free")


def _compliance_provider_names(extra: Iterable[str] | None) -> set[str]:
    names = set(_DEFAULT_COMPLIANCE_EXCLUDED)
    for item in extra or ():
        if isinstance(item, str) and item.strip():
            names.add(item.strip().lower())
    return names


def _paid_provider_names(paid_subscriptions: Mapping[str, Any] | None) -> set[str]:
    names: set[str] = {
        str(name).strip().lower()
        for name in (DEFAULT_PAID_SUBSCRIPTIONS.get("providers") or {})
        if isinstance(name, str) and name.strip()
    }
    if isinstance(paid_subscriptions, Mapping):
        extra = paid_subscriptions.get("providers")
        if isinstance(extra, Mapping):
            names.update(
                str(name).strip().lower()
                for name in extra
                if isinstance(name, str) and name.strip()
            )
    return names


def _is_direct_model_window_name(name: str) -> bool:
    clean = name.strip()
    lower = clean.lower()
    if not clean or lower in _GENERIC_WINDOW_NAMES:
        return False
    return bool(_DIRECT_MODEL_WINDOW.fullmatch(clean)) and any(ch.isdigit() for ch in clean)


def _provider_quota_scope(
    accounts: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
) -> tuple[set[str] | None, float | None]:
    """Return ``(covered_model_identities_or_None, earliest_non_renewing_plan_expiry_seconds_left)``.

    When every healthy FRESH account for a provider reports only explicit model-named
    windows (e.g. ZCode Start Plan's ``GLM-5.4`` and ``GLM-5.3-Flash``), return the set
    of covered base identities so uncovered models on that provider are not grouped.
    If any healthy FRESH account has a generic/provider-wide window, return ``None``
    (all models of that provider are covered).
    """
    covered: set[str] = set()
    has_generic = False
    earliest_expiry_left: float | None = None
    for account in accounts:
        state = str(account.get("state") or account.get("status") or "").upper()
        if state != "FRESH" or account.get("error") or account.get("reason"):
            continue
        windows = account.get("windows") or ()
        if not windows:
            continue
        account_has_usable = False
        account_models: set[str] = set()
        account_generic = False
        for w in windows:
            if not isinstance(w, Mapping) or w.get("reset_passed"):
                continue
            rem = w.get("remaining_percent")
            if w.get("unlimited") is True:
                remaining = 100.0
            elif isinstance(rem, (int, float)) and not isinstance(rem, bool):
                remaining = float(rem)
            else:
                used = w.get("used_percent")
                if not isinstance(used, (int, float)) or isinstance(used, bool):
                    continue
                remaining = 100.0 - float(used)
            if remaining <= 0.0:
                continue
            account_has_usable = True
            wname = str(w.get("name") or "").strip()
            if _is_direct_model_window_name(wname):
                ident = _base_identity(f"x/{wname}")
                if ident:
                    account_models.add(ident)
            else:
                account_generic = True
        if not account_has_usable:
            continue
        if account_generic:
            has_generic = True
        else:
            covered.update(account_models)
        if str(account.get("renew") or "").strip().lower() == "off":
            plan_dt = _parse_utc_timestamp(account.get("plan_until") or account.get("until"))
            if plan_dt is not None:
                left = (plan_dt - now).total_seconds()
                if left > 0 and (earliest_expiry_left is None or left < earliest_expiry_left):
                    earliest_expiry_left = left
    if has_generic or not covered:
        return None, earliest_expiry_left
    return covered, earliest_expiry_left


def _is_healthy_provider_accounts(
    accounts: Sequence[Mapping[str, Any]],
    *,
    provider: str = "",
    verified_providers: set[str] | frozenset[str] = frozenset(),
    provider_telemetry: Mapping[str, float] | None = None,
    entitlements: Mapping[str, Any] | None = None,
) -> tuple[bool, str, float | None, str]:
    """Fail-closed provider health separating unknown/unverified vs confirmed unavailable.

    Returns ``(healthy, reason, headroom, classification)`` where classification is one of
    ``"healthy"``, ``"unknown_unverified"``, or ``"confirmed_unavailable"``.
    """
    prov_key = str(provider or "").strip().lower()
    unmetered_free = _is_unmetered_free_provider(prov_key)
    tel = provider_telemetry or {}
    tel_verified = float(tel.get("requests") or 0) >= 2 and float(tel.get("success_rate") or 0) >= 0.8
    if not accounts:
        if unmetered_free:
            return True, "unmetered_free", None, "healthy"
        return False, "unknown_quota:no_quota_row", None, "unknown_unverified"
    any_usable = False
    best_headroom: float | None = None
    confirmed_reasons: list[str] = []
    unknown_reasons: list[str] = []
    for account in accounts:
        err = account.get("error")
        reason_val = str(account.get("reason") or "").strip().lower()
        state = str(account.get("state") or account.get("status") or "").upper()
        if unmetered_free and state == "UNKNOWN" and reason_val == "missing_windows" and not err:
            if prov_key in verified_providers or tel_verified:
                return True, "unmetered_free_verified", None, "healthy"
            unknown_reasons.append("unknown_quota:missing_windows_unverified")
            continue
        if err:
            confirmed_reasons.append(f"error:{err}")
            continue
        if reason_val in _UNKNOWN_QUOTA_REASONS:
            unknown_reasons.append(f"unknown_quota:{reason_val}")
            continue
        if reason_val:
            confirmed_reasons.append(f"error:{reason_val}")
            continue
        if state != "FRESH":
            unknown_reasons.append(f"unknown_quota:{state.lower() or 'missing_state'}")
            continue
        windows = account.get("windows") or ()
        if not windows and not unmetered_free:
            unknown_reasons.append("unknown_quota:empty_windows")
            continue
        ordinary_windows = account_windows(windows, entitlements, provider=str(account.get("provider") or prov_key),
                                           account_ref=account.get("account_ref"))
        if windows and not ordinary_windows:
            # Only informational ("aside") or single-model windows: none decides the
            # account; each model's own window is judged per model.
            any_usable = True
            continue
        exhausted_window = False
        numeric_windows = 0
        min_remaining: float | None = None
        # Only the account's own gating windows (not "aside", not one model's quota).
        for w in ordinary_windows:
            if not isinstance(w, Mapping) or w.get("reset_passed"):
                continue
            if w.get("unlimited") is True:
                numeric_windows += 1
                min_remaining = 100.0 if min_remaining is None else min(min_remaining, 100.0)
                continue
            rem = w.get("remaining_percent")
            if isinstance(rem, (int, float)) and not isinstance(rem, bool):
                remaining = float(rem)
            else:
                used = w.get("used_percent")
                if not isinstance(used, (int, float)) or isinstance(used, bool):
                    continue
                remaining = 100.0 - float(used)
            numeric_windows += 1
            min_remaining = remaining if min_remaining is None else min(min_remaining, remaining)
            if remaining <= 0.0:
                exhausted_window = True
                break
        if exhausted_window:
            confirmed_reasons.append("quota_exhausted")
            continue
        if numeric_windows == 0 and not unmetered_free:
            unknown_reasons.append("unknown_quota:no_numeric_window")
            continue
        any_usable = True
        if min_remaining is not None:
            best_headroom = min_remaining if best_headroom is None else max(best_headroom, min_remaining)
    if any_usable:
        return True, "healthy", best_headroom, "healthy"
    if confirmed_reasons:
        return False, confirmed_reasons[0], None, "confirmed_unavailable"
    if unknown_reasons:
        return False, unknown_reasons[0], None, "unknown_unverified"
    return False, "unhealthy", None, "confirmed_unavailable"


def _telemetry_by_member(
    usage_rows: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    verification_max_age_seconds: float = _VERIFICATION_MAX_AGE_SECONDS,
) -> dict[str, dict[str, Any]]:
    """Aggregate observed prompt-cache, success, and credit rate; missing stays None."""
    from ..model_access.magpie_usage import unknown_session_provider
    from .magpie_usage_ingest import routing_usage_rows

    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    acc: dict[str, dict[str, float]] = {}
    for row in routing_usage_rows(usage_rows):
        served = str(
            row.get("served_model") or row.get("served")
            or row.get("asked_model") or row.get("model") or ""
        ).strip().lower()
        if "/" not in served:
            continue
        key = served
        stats = acc.setdefault(key, {
            "requests": 0.0,
            "ok": 0.0,
            "recent_requests": 0.0,
            "recent_ok": 0.0,
            "input": 0.0,
            "cache_read": 0.0,
            "cache_write": 0.0,
            "credits": 0.0,
            "credit_tokens": 0.0,
            "credit_samples": 0.0,
        })
        if row.get("token_conflict"):
            stats["token_conflict"] = 1
        if row.get("usage_conflict") or row.get("token_conflict"):
            stats["usage_conflict"] = 1
            continue
        stats["requests"] += 1.0
        status = row.get("status")
        failed = bool(row.get("rejected")) or (isinstance(status, (int, float)) and status >= 400)
        if not failed:
            stats["ok"] += 1.0
        row_ts = _parse_utc_timestamp(row.get("time") or row.get("timestamp"))
        if row_ts is not None:
            age = (ref_now - row_ts).total_seconds()
            if -300.0 <= age <= verification_max_age_seconds:
                stats["recent_requests"] += 1.0
                if not failed:
                    stats["recent_ok"] += 1.0
        tokens = row.get("tokens") if isinstance(row.get("tokens"), Mapping) else row
        prompt_tok = 0.0
        for src_k, dst_k in (("input", "input"), ("cache_read", "cache_read"), ("cache_write", "cache_write")):
            val = tokens.get(src_k, row.get("in" if src_k == "input" else src_k))
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                stats[dst_k] += float(val)
                prompt_tok += float(val)
        out_val = tokens.get("output", row.get("out"))
        out_tok = float(out_val) if isinstance(out_val, (int, float)) and not isinstance(out_val, bool) and out_val >= 0 else 0.0
        cred = None if unknown_session_provider(row.get("provider")) else row.get("reported_credits")
        if isinstance(cred, (int, float)) and not isinstance(cred, bool) and math.isfinite(cred) and cred >= 0:
            stats["credit_samples"] += 1.0
            stats["credits"] += float(cred)
            stats["credit_tokens"] += (prompt_tok + out_tok)

    metrics: dict[str, dict[str, Any]] = {}
    for key, stats in acc.items():
        req = stats["requests"]
        recent_req = stats["recent_requests"]
        denom = stats["input"] + stats["cache_read"] + stats["cache_write"]
        c_tok = stats["credit_tokens"]
        credits_per_1m = (
            round(stats["credits"] * 1_000_000.0 / c_tok, 4)
            if stats["credit_samples"] > 0 and c_tok > 0
            else None
        )
        metrics[key] = {
            "requests": req,
            "cache_hit_rate": round(stats["cache_read"] / denom, 6) if denom > 0 else None,
            "success_rate": round(stats["ok"] / req, 6) if req > 0 else None,
            "recent_requests": recent_req,
            "recent_success_rate": round(stats["recent_ok"] / recent_req, 6) if recent_req > 0 else None,
            "credits_per_1m": credits_per_1m,
            "credit_samples": int(stats["credit_samples"]),
            **({"token_conflict": True} if stats.get("token_conflict") else {}),
            **({"usage_conflict": True} if stats.get("usage_conflict") else {}),
        }
    return metrics


def plan_group_sync(
    models_payload: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    quotas_snapshot: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    usage_rows: Iterable[Mapping[str, Any]] = (),
    *,
    paid_subscriptions: Mapping[str, Any] | None = None,
    compliance_excluded: Iterable[str] | None = None,
    verified_providers: Iterable[str] | None = None,
    existing_groups: Mapping[str, Any] | None = None,
    min_providers: int = 2,
    now: datetime | None = None,
    verification_max_age_seconds: float = _VERIFICATION_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Compute desired ``group/<id>`` declarations & diff without touching external services."""
    raw_models = (
        list(models_payload.get("data") or ())
        if isinstance(models_payload, Mapping)
        else list(models_payload)
    )
    raw_quotas = (
        list((quotas_snapshot or {}).get("data") or (quotas_snapshot or {}).get("accounts") or ())
        if isinstance(quotas_snapshot, Mapping)
        else list(quotas_snapshot or ())
    )
    paid_providers = _paid_provider_names(paid_subscriptions)
    compliance_providers = _compliance_provider_names(compliance_excluded)
    verified_iter = (
        ()
        if isinstance(verified_providers, (str, bytes)) or not isinstance(verified_providers, Iterable)
        else verified_providers
    )
    verified_set = frozenset(str(p).strip().lower() for p in verified_iter if isinstance(p, str) and p.strip())
    by_provider_quotas: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for item in raw_quotas:
        if isinstance(item, Mapping) and isinstance(item.get("provider"), str) and item["provider"].strip():
            by_provider_quotas[item["provider"].strip().lower()].append(item)
    # The same per-model entitlement every admission path uses (Owner 2026-12-08).
    entitlements = read_allowances({"status": "available", "accounts": raw_quotas, "models": [
        {"model_id": str(m.get("id") or m.get("model_id") or ""),
         "free": m.get("free") if isinstance(m.get("free"), bool) else None,
         "rate": _price(m.get("rate")), "rate_was": _price(m.get("rateWas", m.get("rate_was")))}
        for m in raw_models if isinstance(m, Mapping)]}, now=(now or datetime.now(timezone.utc)).timestamp())

    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    provider_health: dict[str, tuple[bool, str, float | None, str]] = {}
    provider_scope: dict[str, tuple[set[str] | None, float | None]] = {}
    telemetry = _telemetry_by_member(usage_rows, now=ref_now, verification_max_age_seconds=verification_max_age_seconds)
    provider_tel: dict[str, dict[str, float]] = {}
    for member_id, stats in telemetry.items():
        prov = member_id.split("/", 1)[0].lower()
        pstats = provider_tel.setdefault(prov, {"requests": 0.0, "ok": 0.0})
        req = float(stats.get("recent_requests") or 0.0)
        sr = stats.get("recent_success_rate")
        pstats["requests"] += req
        if isinstance(sr, (int, float)):
            pstats["ok"] += req * float(sr)
    for prov, pstats in provider_tel.items():
        pstats["success_rate"] = (pstats["ok"] / pstats["requests"]) if pstats["requests"] > 0 else 0.0

    grouped_candidates: dict[str, list[str]] = defaultdict(list)
    catalog_providers: dict[str, set[str]] = defaultdict(set)
    excluded_paid: list[str] = []
    excluded_compliance: list[str] = []
    excluded_meta: list[str] = []
    excluded_unknown: list[dict[str, str]] = []
    excluded_confirmed: list[dict[str, str]] = []
    excluded_unhealthy: list[dict[str, str]] = []

    seen_ids: set[str] = set()
    for item in raw_models:
        model_id = str((item.get("id") if isinstance(item, Mapping) else None)
                       or (item.get("model_id") if isinstance(item, Mapping) else "")).strip()
        if not model_id or "/" not in model_id or routing_group_id(model_id):
            continue
        lower = model_id.lower()
        if lower in seen_ids:
            continue
        seen_ids.add(lower)
        provider, _, leaf = lower.partition("/")
        if provider in _IGNORED_NAMESPACES:
            excluded_meta.append(model_id)
            continue
        identity = _base_identity(model_id)
        if leaf in _META_MODEL_LEAVES or identity in _META_MODEL_LEAVES:
            excluded_meta.append(model_id)
            continue
        if provider in paid_providers:
            excluded_paid.append(model_id)
            continue
        if provider in compliance_providers:
            excluded_compliance.append(model_id)
            continue
        if identity:
            catalog_providers[identity].add(provider)
        if provider not in provider_health:
            prov_accounts = by_provider_quotas.get(provider, ())
            provider_health[provider] = _is_healthy_provider_accounts(
                prov_accounts,
                provider=provider,
                verified_providers=verified_set,
                provider_telemetry=provider_tel.get(provider),
                entitlements=entitlements,
            )
            provider_scope[provider] = _provider_quota_scope(prov_accounts, now=ref_now)
        healthy, health_reason, _, health_class = provider_health[provider]
        provider_accounts = [a for a in by_provider_quotas.get(provider, ()) if isinstance(a, Mapping)]
        if (not healthy and health_reason == "quota_exhausted"
                and any(entitled_despite_account(model_id, acct.get("windows"), entitlements, now=ref_now.timestamp(),
                                                 account_ref=acct.get("account_ref"))
                        for acct in provider_accounts)):
            # The model does not spend the provider's spent credits (free / rate 0, its own
            # allowance or promotion) and its own quota has room (Owner 2026-12-08).
            healthy = True
        elif healthy and provider_accounts and all(own_window_spent(model_id, acct.get("windows"), entitlements,
                                                                    account_ref=acct.get("account_ref"))
                                                   for acct in provider_accounts):
            # The model's own quota is spent: it alone is held (review of b56a656d).
            healthy, health_reason, health_class = False, "quota_exhausted", "confirmed_unavailable"
        if not healthy:
            entry = {"member": model_id, "reason": health_reason}
            excluded_unhealthy.append(entry)
            if health_class == "unknown_unverified":
                excluded_unknown.append(entry)
            else:
                excluded_confirmed.append(entry)
            continue
        covered_models, _ = provider_scope.get(provider, (None, None))
        if covered_models is not None and identity and identity not in covered_models:
            entry = {"member": model_id, "reason": "quota_window_not_covered"}
            excluded_unhealthy.append(entry)
            excluded_confirmed.append(entry)
            continue
        if identity:
            grouped_candidates[identity].append(model_id)

    desired: dict[str, dict[str, Any]] = {}
    for identity, members in sorted(grouped_candidates.items()):
        distinct_providers = {m.split("/", 1)[0].lower() for m in members}
        slug = _SAFE_SLUG.sub("-", f"nerelan-{identity}").strip("-")
        group_id = f"group/{slug}"
        catalog_multi = len(catalog_providers.get(identity, ())) >= min_providers
        if len(distinct_providers) < min_providers and group_id not in (existing_groups or {}) and not catalog_multi:
            continue

        def sort_key(member_id: str) -> tuple[float, str]:
            t = telemetry.get(member_id.lower(), {})
            prov = member_id.split("/", 1)[0].lower()
            _, _, headroom, _ = provider_health.get(prov, (False, "", None, ""))
            # A member with its own quota window ranks by that window's room, not the account's.
            own_room = [_window_room(w) for acct in by_provider_quotas.get(prov, ()) if isinstance(acct, Mapping)
                        for w in own_windows(member_id, acct.get("windows"), entitlements, account_ref=acct.get("account_ref"))]
            own_room = [room for room in own_room if room is not None]
            if own_room:
                headroom = min(own_room)
            _, expiry_left = provider_scope.get(prov, (None, None))
            sr = t.get("success_rate")
            rel_penalty = (1.0 - float(sr)) * 2.5 if isinstance(sr, (int, float)) else 0.35
            cp1m = t.get("credits_per_1m")
            if _is_unmetered_free_provider(prov):
                cost_penalty = 0.0
            elif t.get("usage_conflict"):
                cost_penalty = 1.5  # Existing ceiling, not an inferred price.
            elif isinstance(cp1m, (int, float)):
                cost_penalty = min(1.5, math.log1p(float(cp1m) / 100.0) * 0.22)
            else:
                cost_penalty = 0.45  # unknown credit cost != 0 cost
            cache_rate = None if t.get("usage_conflict") else t.get("cache_hit_rate")
            cache_bonus = float(cache_rate) * 0.50 if isinstance(cache_rate, (int, float)) else 0.0
            headroom_bonus = (float(headroom) / 100.0) * 0.25 if isinstance(headroom, (int, float)) else 0.0
            expiry_bonus = 0.0
            if isinstance(expiry_left, (int, float)) and 0 < expiry_left <= _PLAN_EXPIRY_HORIZON_SECONDS:
                approach = max(0.0, min(1.0, 1.0 - float(expiry_left) / _PLAN_EXPIRY_HORIZON_SECONDS))
                expiry_bonus = 0.40 * approach
            score = rel_penalty + cost_penalty - cache_bonus - headroom_bonus - expiry_bonus
            return (round(score, 6), member_id.lower())

        ordered = sorted(members, key=sort_key)
        desired[group_id] = {"identity": identity, "members": ordered}

    existing = {str(k).strip().lower(): v for k, v in (existing_groups or {}).items()}
    added = sorted(g for g in desired if g not in existing)
    updated = sorted(
        g for g in desired
        if g in existing and (existing[g].get("members") != desired[g]["members"] or existing[g].get("identity") != desired[g]["identity"])
    )
    unchanged = sorted(g for g in desired if g not in added and g not in updated)
    return {
        "groups": desired,
        "diff": {
            "added": added,
            "updated": updated,
            "unchanged": unchanged,
            "excluded_paid_subscription": sorted(excluded_paid),
            "excluded_compliance": sorted(excluded_compliance),
            "excluded_meta_models": sorted(excluded_meta),
            "unknown_unverified": excluded_unknown,
            "confirmed_unavailable": excluded_confirmed,
            "removed_unhealthy": excluded_unhealthy,
        },
    }


def run_group_sync(
    *,
    magpie_url: str | None = None,
    cache_path: Path | None = None,
    state_path: Path | None = None,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Read local Magpie /v1/models, /v1/magpie/quotas?kept=1, and usage cache in read-only mode."""
    from urllib.request import Request
    from ..model_access import http_safe
    from ..model_access.magpie import MAGPIE_AUTH, _decode, parse_quotas, validate_loopback_origin
    from .magpie_usage_ingest import read_cache
    from datetime import datetime, timezone

    url = (magpie_url or os.environ.get("REVERSE_AGENT_MAGPIE_URL") or "http://127.0.0.1:3425").rstrip("/")
    if not validate_loopback_origin(url):
        raise ValueError("invalid_magpie_url")

    def _get(path: str) -> Any:
        req = Request(url + path, headers={"Authorization": MAGPIE_AUTH}, method="GET")
        with http_safe.urlopen(req, timeout=timeout) as resp:
            return _decode(resp.read())

    models_payload = _get("/v1/models") or {}
    quotas_raw = _get("/v1/magpie/quotas?kept=1") or {}
    parsed_accounts = parse_quotas(quotas_raw, datetime.now(timezone.utc)) if quotas_raw else []
    usage_rows = read_cache(cache_path)
    owner = read_overrides(state_path) if state_path else {}
    return plan_group_sync(
        models_payload,
        {"accounts": parsed_accounts},
        usage_rows,
        paid_subscriptions=owner.get("paid_subscriptions"),
        compliance_excluded=owner.get("compliance_excluded_providers"),
        verified_providers=owner.get("verified_providers"),
        existing_groups=owner.get("groups"),
    )


def _find_magpie_binary() -> str | None:
    import shutil

    from .magpie_usage_ingest import magpie_executable

    found = magpie_executable()
    if found:
        return str(found)
    return shutil.which("magpie") or shutil.which("magpie.exe")


DEFAULT_PERIODIC_SYNC_INTERVAL_SECONDS = 1800.0


def periodic_sync_interval_seconds(env: Mapping[str, str] | None = None) -> float:
    source = os.environ if env is None else env
    raw = str(source.get("REVERSE_AGENT_GROUP_SYNC_INTERVAL_SECONDS") or "").strip()
    try:
        val = float(raw) if raw else DEFAULT_PERIODIC_SYNC_INTERVAL_SECONDS
    except ValueError:
        val = DEFAULT_PERIODIC_SYNC_INTERVAL_SECONDS
    return max(300.0, min(val, 86400.0))


def maybe_periodic_group_sync(
    state_path: Path | None,
    *,
    cache_path: Path | None = None,
    last_run_monotonic: float | None = None,
    now_monotonic: float | None = None,
    env: Mapping[str, str] | None = None,
    magpie_runner: Any | None = None,
    planner: Any | None = None,
    store: Any | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Bounded periodic group sync for unattended hosts (#1664).

    Runs at most once per ``periodic_sync_interval_seconds`` when ``REVERSE_AGENT_MAGPIE=1``
    and ``REVERSE_AGENT_GROUP_SYNC_AUTO != '0'``. Makes zero model/inference calls.
    Returns ``(ran, receipt_or_None)``.
    """
    import time as _time

    source = os.environ if env is None else env
    if source.get("REVERSE_AGENT_MAGPIE") != "1" or source.get("REVERSE_AGENT_GROUP_SYNC_AUTO") == "0":
        return False, None
    if state_path is None or not Path(state_path).exists():
        return False, None
    now_m = _time.monotonic() if now_monotonic is None else float(now_monotonic)
    interval = periodic_sync_interval_seconds(source)
    if last_run_monotonic is not None and (now_m - last_run_monotonic) < interval:
        return False, None
    plan_fn = planner or run_group_sync
    plan = plan_fn(state_path=Path(state_path), cache_path=cache_path)
    diff = plan.get("diff") if isinstance(plan, Mapping) else {}
    if not (diff.get("added") or diff.get("updated")):
        return True, {"applied_magpie_groups": [], "magpie_errors": [], "overrides_updated": [], "bindings_created": {}}
    receipt = apply_group_sync(plan, state_path=Path(state_path), magpie_runner=magpie_runner, store=store)
    return True, receipt


def _default_magpie_group_runner(args: Sequence[str], *, timeout: float = 15.0) -> tuple[int, str, str]:
    import subprocess

    binary = _find_magpie_binary()
    if not binary:
        raise FileNotFoundError("magpie_binary_not_found")
    proc = subprocess.run(
        [binary, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def apply_group_sync(
    plan: Mapping[str, Any],
    *,
    state_path: Path,
    connection_id: str = "magpie",
    executors: Sequence[str] = _GROUP_SYNC_EXECUTORS,
    magpie_runner: Any | None = None,
    sync_magpie: bool = True,
    sync_bindings: bool = True,
    store: Any | None = None,
) -> dict[str, Any]:
    """Apply a planned group sync to Magpie, model_routing_overrides.json, and ModelAccessStore.

    Makes zero model/inference calls. Reuses Magpie's official ``magpie group add`` CLI,
    atomic JSON writes for ``model_routing_overrides.json``, and ``ModelAccessStore.bind_connection_models``
    for ``opencode`` / ``codex`` / ``claude_code`` bindings.
    """
    from ..model_access.profile_ownership import ProfileDirectoryWriter, ProfileWriterUnavailable

    state_path = Path(state_path).resolve()
    options = dict(connection_id=connection_id, executors=executors, magpie_runner=magpie_runner,
                   sync_magpie=sync_magpie, sync_bindings=sync_bindings)
    if store is None:
        # Claim before the first Magpie group mutation, even when no binding
        # file exists yet. Load the offline snapshot inside this ownership.
        with ProfileDirectoryWriter(state_path) as writer:
            return _apply_offline(plan, state_path, writer, **options)
    live_path = getattr(store, "_state_path", None)
    if live_path is None:
        # An explicitly in-memory binding store has no directory lease, but
        # this apply still writes the on-disk routing overrides.
        with ProfileDirectoryWriter(state_path):
            return _apply_group_sync(plan, state_path, store=store, **options)
    if Path(live_path).resolve() != state_path:
        raise ProfileWriterUnavailable("model_configuration_writer_scope_changed")
    with store.configuration_write():
        return _apply_group_sync(plan, state_path, store=store, **options)


def _apply_offline(plan, state_path, writer, *, connection_id="magpie", executors=_GROUP_SYNC_EXECUTORS,
                   magpie_runner=None, sync_magpie=True, sync_bindings=True):
    from ..model_access.store import ModelProfileStore

    profiles = (ModelProfileStore(state_path=state_path, profile_writer=writer)
                if sync_bindings and state_path.exists() else None)
    return _apply_group_sync(plan, state_path, connection_id=connection_id, executors=executors,
                             magpie_runner=magpie_runner, sync_magpie=sync_magpie,
                             sync_bindings=sync_bindings, store=profiles)


def _apply_group_sync(plan, state_path, *, connection_id, executors, magpie_runner,
                      sync_magpie, sync_bindings, store):
    groups = plan.get("groups") if isinstance(plan.get("groups"), Mapping) else {}
    diff = plan.get("diff") if isinstance(plan.get("diff"), Mapping) else {}
    to_sync = list(diff.get("added") or ()) + list(diff.get("updated") or ())
    runner = magpie_runner or _default_magpie_group_runner

    magpie_applied: list[str] = []
    magpie_errors: list[dict[str, str]] = []
    if sync_magpie:
        for group_id in to_sync:
            entry = groups.get(group_id)
            if not isinstance(entry, Mapping):
                continue
            members = [str(m).strip() for m in (entry.get("members") or ()) if isinstance(m, str) and m.strip()]
            if not members:
                continue
            slug = str(group_id).split("/", 1)[-1]
            rc, out, err = runner(
                ["group", "add", slug, f"models={','.join(members)}", "routing=order", "stays=session"]
            )
            if rc == 0:
                magpie_applied.append(group_id)
            else:
                magpie_errors.append({"group": group_id, "error": (err or out or f"rc={rc}").strip()[:200]})

    # Update model_routing_overrides.json atomically.
    overrides_path = Path(state_path).with_name("model_routing_overrides.json")
    raw_overrides: dict[str, Any] = {}
    if overrides_path.exists():
        loaded = json.loads(overrides_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw_overrides = loaded
    raw_overrides.setdefault("version", 1)
    ov_groups = dict(raw_overrides.get("groups") or {}) if isinstance(raw_overrides.get("groups"), Mapping) else {}
    ov_bindings = dict(raw_overrides.get("bindings") or {}) if isinstance(raw_overrides.get("bindings"), Mapping) else {}
    succeeded_groups = set(magpie_applied) if sync_magpie else set(to_sync)
    overrides_updated: list[str] = []
    for group_id in to_sync:
        if group_id not in succeeded_groups:
            continue
        entry = groups.get(group_id)
        if not isinstance(entry, Mapping):
            continue
        members = [str(m).strip() for m in (entry.get("members") or ()) if isinstance(m, str) and m.strip()]
        identity = str(entry.get("identity") or "").strip()
        if members and identity:
            ov_groups[group_id] = {"identity": identity, "members": members}
            overrides_updated.append(group_id)
    raw_overrides["groups"] = ov_groups
    raw_overrides["bindings"] = ov_bindings
    if overrides_updated or not overrides_path.exists():
        _write_json_atomic(overrides_path, raw_overrides)

    # Ensure active group/<id> bindings exist for opencode, codex, and claude_code.
    bindings_created: dict[str, list[str]] = {}
    if sync_bindings and store is not None:
        active_group_ids = sorted(g for g in ov_groups if routing_group_id(g))
        if active_group_ids:
            conn_ids = {c["connection_id"] for c in store.list_connections_public()}
            if connection_id in conn_ids:
                for executor in executors:
                    res = store.bind_connection_models(connection_id, active_group_ids, executor)
                    if res.get("created"):
                        bindings_created[executor] = list(res["created"])

    return {
        "applied_magpie_groups": magpie_applied,
        "magpie_errors": magpie_errors,
        "overrides_updated": overrides_updated,
        "bindings_created": bindings_created,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Magpie group/<id> routing planner and sync (#1664).")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Read-only dry-run mode (default; no writes performed unless --apply is passed)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Apply planned groups to Magpie, model_routing_overrides.json, and ModelAccessStore bindings",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    parser.add_argument("--magpie-url", default=None, help="Loopback Magpie URL")
    parser.add_argument("--cache-path", default=None, help="Optional magpie_usage_cache.jsonl path")
    parser.add_argument("--state-path", default=None, help="Optional model_setup_state.json path")
    args = parser.parse_args(list(argv) if argv is not None else None)

    state_path = Path(args.state_path).resolve() if args.state_path else None
    def read_plan():
        return run_group_sync(
            magpie_url=args.magpie_url,
            cache_path=Path(args.cache_path) if args.cache_path else None,
            state_path=state_path,
        )

    if args.apply:
        from ..model_access.profile_ownership import ProfileDirectoryWriter, ProfileWriterUnavailable
        if state_path is None:
            parser.error("--apply requires --state-path")
        try:
            # Read the plan and write under one owner, not from a view that
            # may have been replaced while a different host was still live.
            with ProfileDirectoryWriter(state_path) as writer:
                plan = read_plan()
                output = dict(plan, apply=_apply_offline(plan, state_path, writer))
        except ProfileWriterUnavailable as exc:
            parser.exit(2, f"{exc}: use the live host for sync, or apply after it exits\n")
    else:
        plan = read_plan()
        output = dict(plan)
    if args.as_json:
        print(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        diff = plan["diff"]
        line = (
            f"groups={len(plan['groups'])} added={len(diff['added'])} updated={len(diff['updated'])} "
            f"unchanged={len(diff['unchanged'])} unhealthy={len(diff['removed_unhealthy'])} "
            f"paid_excluded={len(diff['excluded_paid_subscription'])}"
        )
        if "apply" in output:
            ap = output["apply"]
            line += (
                f" applied_magpie={len(ap['applied_magpie_groups'])} "
                f"overrides_updated={len(ap['overrides_updated'])} "
                f"bindings_created={sum(len(v) for v in ap['bindings_created'].values())} "
                f"errors={len(ap['magpie_errors'])}"
            )
        print(line)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
