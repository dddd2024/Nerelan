"""Time-limited resources Magpie reports, as routing input (#1471, #1429).

Magpie reads every connected account. Two kinds of reading matter for routing
and were dropped before this module:

* A **model allowance**: a window named ``"<model> tokens"`` (for example
  WorkBuddy's ``"deepseek-v4.1-flash tokens (est.)"``, 200M a day). While it has
  headroom above a reserve and its reset is in the future, the matching binding
  costs nothing, so it routes as ``free`` instead of its namespace default.
* **Expiring credits**: a window with ``runs_out_at``/``runs_out`` (for example
  300 raccoon credits that lapse tomorrow). Unused, they are lost.

Both give a bounded preference that grows as the reset or expiry nears, so the
soonest-to-lapse resource is used first. The preference never makes a
subscription cheaper than a free route and never overrides a hard filter.

Fail-safe rules: only FRESH readings count; a provider with more than one account
(in any state) is ambiguous (the gateway picks the account, not us) and contributes
nothing; an allowance that names no model (WorkBuddy AI's "Free model tokens",
"input tokens") is reported but not attributed; an explicit Owner cost class always
wins; a weekly-paced provider is never made free (it keeps its subscription guards);
only bindings that run through the Magpie gateway are matched.
"""
from __future__ import annotations

from datetime import datetime
import math
import os
import re
from typing import Any, Mapping
from urllib.parse import urlsplit

# Headroom kept back so a nearly used allowance is not assumed free.
ALLOWANCE_RESERVE_PERCENT = 5.0
# Credits that run out within this horizon get a growing preference.
CREDIT_HORIZON_SECONDS = 7 * 86400
# Allowances resetting within this horizon get a growing preference.
ALLOWANCE_HORIZON_SECONDS = 86400
# Bounded preferences (score units; free costs 0, subscription at least 1).
ALLOWANCE_BASE_BONUS = .05
ALLOWANCE_URGENCY_BONUS = .25
CREDIT_URGENCY_BONUS = .5
PLAN_EXPIRY_URGENCY_BONUS = .45
DAILY_POOL_URGENCY_BONUS = .20
PROMO_BASE_BONUS = .08
PROMO_URGENCY_BONUS = .25
CREDIT_RATE_EVIDENCE_SECONDS = 900

_MODEL_TOKENS = re.compile(
    r"\s*(?P<model>[A-Za-z0-9][A-Za-z0-9 ._:-]{0,120}?)\s+tokens(?:\s*\((?:est\.?|estimated)\))?\s*", re.I)
# Direct model-named quota windows (e.g. ZCode Start Plan "GLM-5.4", "GLM-5.3-Flash").
_DIRECT_MODEL_WINDOW = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{1,80}$")
# Window titles that say "tokens" without naming a model.
_UNNAMED = frozenset({"free model", "free models", "model", "models", "free", "total", "daily", "weekly",
                      "monthly", "input", "output", "prompt", "completion", "cached", "cache", "premium",
                      "extra", "bonus", "remaining", "used", "credits", "quota", "session", "requests",
                      "usage", "balance", "plan", "subscription", "default", "all", "standard", "pro"})
_PROMO_KEYWORDS = ("promo", "promotion", "限时免费", "free trial", "limited free", "limited-time free", "gift", "bonus credits")

EMPTY: dict[str, Any] = {"models": {}, "credits": {}, "unattributed": [], "ambiguous": [], "catalog": {}}

# What one model's use draws on (Owner 2026-12-08: an account's ordinary credits running
# out does not make every model on it unusable). Every admission path asks
# ``model_entitlement`` and ``gating_windows`` instead of reading account windows itself:
# discovery, cost class, upstream exhaustion, probe holds and group membership.
FREE_MODEL = "free_model"            # Magpie: free, or rate 0 (a promotion may be why)
MODEL_ALLOWANCE = "model_allowance"  # its own window or promotion, with headroom
ACCOUNT_CREDITS = "account_credits"  # rate > 0: the account's gating windows decide
UNKNOWN_ENTITLEMENT = "unknown"      # Magpie states nothing about this model


def _model_prices(models: Any) -> dict[str, dict[str, Any]]:
    """``provider/model`` -> Magpie's ``free``/``rate``/``rate_was`` where it states any."""
    prices: dict[str, dict[str, Any]] = {}
    conflicts: set[str] = set()
    for item in models or ():
        if not isinstance(item, Mapping) or not isinstance(item.get("model_id"), str):
            continue
        entry = {key: item.get(key) for key in ("free", "rate", "rate_was") if item.get(key) is not None}
        key = item["model_id"].lower()
        if key in conflicts or (key in prices and prices[key] != entry):
            conflicts.add(key)
            prices[key] = {"conflicting": True}
        else:
            prices[key] = entry
    return {key: price for key, price in prices.items() if price}


def _is_promotional_window(window: Mapping[str, Any]) -> bool:
    """Promotion-shaped quota evidence must never be treated as ordinary room."""
    return (window.get("promotional") is True or bool(window.get("free_until"))
            or bool(window.get("promo_until"))
            or any(kw in str(window.get("name") or "").lower() for kw in _PROMO_KEYWORDS))


def _confirmed_promo_active(model_id: str, offer: Mapping[str, Any], allowances: Mapping[str, Any],
                            *, deadline: str, now: float, account_ref: str | None = None) -> bool:
    """A promotion's zero price, identified account and deadline are still valid."""
    provider = model_id.split("/", 1)[0].lower()
    account = _free_entitlement_account(model_id, allowances, now=now)
    expires = offer.get(deadline)
    return (offer.get("confirmed_free") is True and offer.get("provider") == provider
            and bool(account) and offer.get("account_ref") == account.get("account_ref")
            and (account_ref is None or offer.get("account_ref") == account_ref)
            and type(expires) in (int, float) and expires > now)


def _promotion_for(model_id: str, allowances: Mapping[str, Any], *, now: float,
                   account_ref: str | None = None) -> Mapping[str, Any] | None:
    """The provider promotion that covers this model and is still running, if any."""
    provider = model_id.split("/", 1)[0].lower()
    promo = (allowances.get("promotions") or {}).get(provider)
    models = promo.get("models") if isinstance(promo, Mapping) else None
    if not (isinstance(models, (list, tuple, set, frozenset)) and models):
        return None
    if not ("*" in models or f"{provider}/*" in models or model_id.lower() in models
            or model_id.split("/", 1)[-1].lower() in models):
        return None
    return promo if _confirmed_promo_active(model_id, promo, allowances, deadline="free_until", now=now,
                                            account_ref=account_ref) else None


def model_entitlement(model_id: str, allowances: Mapping[str, Any] | None, *, now: float,
                      account_ref: str | None = None) -> dict[str, Any]:
    """What using ``provider/model`` spends, from Magpie's catalog and quota windows.

    ``kind`` is FREE_MODEL (no ordinary credits: Magpie says free or rate 0),
    MODEL_ALLOWANCE (its own active window or promotion), ACCOUNT_CREDITS (rate > 0)
    or UNKNOWN_ENTITLEMENT. ``promotion`` is True while a reduced rate or a promotion
    window runs. Only the last two kinds are gated by the account's credit windows.
    """
    allowances = allowances or {}
    key = model_id.lower()
    price = (allowances.get("catalog") or {}).get(key) or {}
    rate, rate_was = price.get("rate"), price.get("rate_was")
    rate = rate if type(rate) in (int, float) and rate >= 0 else None          # never a bool
    rate_was = rate_was if type(rate_was) in (int, float) and rate_was >= 0 else None
    discounted = rate is not None and rate_was is not None and rate_was > rate
    result: dict[str, Any] = {"model": key, "promotion": discounted}
    result.update({name: price[name] for name in ("free", "rate", "rate_was") if name in price})
    # Positive rates or an explicit paid flag contradict zero-price claims.
    # A separately scoped current allowance can still cover this model below.
    if price.get("free") is not False and (rate is None or rate == 0) and (
            price.get("free") is True or rate == 0):
        return {**result, "kind": FREE_MODEL}
    allowance = (allowances.get("models") or {}).get(key)
    if allowance_active(allowance, now=now) and (
            not allowance.get("promotional") or
            _confirmed_promo_active(key, allowance, allowances, deadline="resets_at", now=now,
                                    account_ref=account_ref)):
        return {**result, "kind": MODEL_ALLOWANCE, "window": allowance.get("window"),
                "promotion": discounted or bool(allowance.get("promotional"))}
    promo = _promotion_for(key, allowances, now=now, account_ref=account_ref)
    if promo is not None:
        return {**result, "kind": MODEL_ALLOWANCE, "window": promo.get("window"), "promotion": True}
    if rate is not None and rate > 0:
        return {**result, "kind": ACCOUNT_CREDITS}
    return {**result, "kind": UNKNOWN_ENTITLEMENT}


def account_windows_gate(entitlement: Mapping[str, Any]) -> bool:
    """Whether the account's credit windows decide this model's use (not free, no own allowance)."""
    return entitlement.get("kind") in {ACCOUNT_CREDITS, UNKNOWN_ENTITLEMENT}


def _ordinary_allowance_name(allowance: Any, *, provider: str, account_ref: str | None) -> str:
    """A model allowance names an ordinary window only on its observed account."""
    if (not isinstance(allowance, Mapping) or allowance.get("promotional")
            or allowance.get("provider") != provider.lower()
            or allowance.get("account_ref") != account_ref):
        return ""
    return str(allowance.get("window") or "").casefold()


def own_windows(model_id: str, windows: Any, allowances: Mapping[str, Any] | None, *,
                account_ref: str | None = None) -> list[Mapping[str, Any]]:
    """The model's ordinary quota windows, excluding promotional and aside evidence."""
    provider, _, leaf = model_id.partition("/")
    model = (leaf or provider).casefold()
    allowance = ((allowances or {}).get("models") or {}).get(model_id.lower())
    names = {model, _ordinary_allowance_name(allowance, provider=provider, account_ref=account_ref)} - {""}
    return [w for w in gating_windows(windows) if not _is_promotional_window(w)
            and str(w.get("name", "")).casefold() in names]


def gating_windows(windows: Any) -> list[Mapping[str, Any]]:
    """The windows that decide whether the account can serve.

    Magpie marks informational windows ``aside`` (workbuddy's "Credits" beside its
    gating "Total credits"); an aside window never gates, even when it is the only one.
    """
    return [w for w in windows or () if isinstance(w, Mapping) and w.get("aside") is not True]


def model_window_names(allowances: Mapping[str, Any] | None, *, provider: str,
                       account_ref: str | None = None) -> set[str]:
    """Ordinary model-owned window names within this provider/account, not global titles."""
    allowances = allowances or {}
    prefix = provider.casefold() + "/"
    names = {_ordinary_allowance_name(entry, provider=provider, account_ref=account_ref)
             for key, entry in (allowances.get("models") or {}).items()
             if str(key).casefold().startswith(prefix)}
    names |= {str(key).split("/", 1)[-1].casefold() for key in (allowances.get("catalog") or {})
              if str(key).casefold().startswith(prefix)}
    return names - {""}


def account_windows(windows: Any, allowances: Mapping[str, Any] | None, *, provider: str,
                    account_ref: str | None = None) -> list[Mapping[str, Any]]:
    """The account's ordinary gating windows: neither aside, promotional nor model-owned.

    Another model's own window is neither room nor a limit for this one (review of
    b56a656d: "GLM-5.4 tokens" at 30 % must not admit a credit model whose account
    credits are spent, nor a spent one exclude every model of the provider).
    """
    names = model_window_names(allowances, provider=provider, account_ref=account_ref)
    return [w for w in gating_windows(windows) if not _is_promotional_window(w)
            and str(w.get("name", "")).casefold() not in names]


def own_window_spent(model_id: str, windows: Any, allowances: Mapping[str, Any] | None, *,
                     account_ref: str | None = None) -> bool:
    own = own_windows(model_id, windows, allowances, account_ref=account_ref)
    return bool(own) and all(_spent(w) for w in own)


def _spent(window: Mapping[str, Any]) -> bool:
    used, remaining = _number(window.get("used_percent")), _number(window.get("remaining_percent"))
    return window.get("unlimited") is not True and ((used is not None and used >= 100)
                                                    or (remaining is not None and remaining <= 0))


def entitled_despite_account(model_id: str, windows: Any, allowances: Mapping[str, Any] | None, *,
                             now: float, account_ref: str | None = None) -> bool:
    """The model can still serve although the account's credit windows are spent.

    True for a model that does not spend those credits (free, rate 0, its own active
    allowance or promotion) unless its own window is itself spent.
    """
    if account_windows_gate(model_entitlement(model_id, allowances, now=now, account_ref=account_ref)):
        return False
    return not own_window_spent(model_id, windows, allowances, account_ref=account_ref)


def _timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo else None


def _number(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and value == value and value >= 0 else None


def read_allowances(snapshot: Mapping[str, Any] | None, *, now: float) -> dict[str, Any]:
    """Allowances and expiring credits from one parsed Magpie snapshot; EMPTY when unusable."""
    if not isinstance(snapshot, Mapping) or snapshot.get("status") != "available":
        return {key: type(value)() for key, value in EMPTY.items()}
    # Every account Magpie lists, whatever its state: with more than one, the gateway
    # may pick any of them, so no single reading speaks for the route.
    by_provider: dict[str, list[Mapping[str, Any]]] = {}
    for account in snapshot.get("accounts") or ():
        if isinstance(account, Mapping) and isinstance(account.get("provider"), str) and account["provider"]:
            by_provider.setdefault(account["provider"].lower(), []).append(account)
    result: dict[str, Any] = {"models": {}, "credits": {}, "unattributed": [], "ambiguous": [],
                              "catalog": _model_prices(snapshot.get("models"))}
    for provider, accounts in sorted(by_provider.items()):
        if len(accounts) != 1:
            # Disambiguate when exactly one account is FRESH and every other account
            # is an unusable quota_error (e.g. expired login with no windows).
            # A second STALE or FRESH account remains ambiguous.
            live = [
                a for a in accounts
                if not (a.get("state") == "UNKNOWN" and a.get("reason") == "quota_error" and not (a.get("windows") or ()))
            ]
            if len(live) != 1 or live[0].get("state") != "FRESH":
                result["ambiguous"].append(provider)
                continue
            account = live[0]
        else:
            account = accounts[0]
        if account.get("state") != "FRESH":
            continue
        # The published rates are provider-wide. A positive reduction can only
        # inform a concrete account's estimate when the gateway has one account.
        account_ref = account.get("account_ref")
        observed_at = _timestamp(account.get("observed_at"))
        valid_account = (isinstance(account_ref, str) and bool(account_ref)
                         and observed_at is not None
                         and observed_at <= now < observed_at + CREDIT_RATE_EVIDENCE_SECONDS)
        if valid_account and account.get("account_identified") is True:
            result.setdefault("free_entitlement_accounts", {})[provider] = {
                "account_ref": account_ref,
                "evidence_observed_at": observed_at,
                "evidence_valid_until": observed_at + CREDIT_RATE_EVIDENCE_SECONDS,
            }
        if len(accounts) == 1 and valid_account:
            result.setdefault("credit_rate_accounts", {})[provider] = {
                "account_ref": account_ref,
                "evidence_valid_until": observed_at + CREDIT_RATE_EVIDENCE_SECONDS,
            }
        plan_until = _timestamp(account.get("plan_until"))
        if plan_until is not None and plan_until > now and str(account.get("renew") or "").lower() == "off":
            plan_expiries = result.setdefault("plan_expiries", {})
            prev_exp = plan_expiries.get(provider)
            if prev_exp is None or plan_until < prev_exp["plan_until"]:
                plan_expiries[provider] = {
                    "provider": provider,
                    "plan": account.get("plan") or "",
                    "plan_until": plan_until,
                    "renew": "off",
                    "account_ref": account.get("account_ref"),
                }
        for window in account.get("windows") or ():
            if not isinstance(window, Mapping) or not isinstance(window.get("name"), str):
                continue
            remaining = _number(window.get("remaining_percent"))
            resets_at = _timestamp(window.get("resets_at"))
            runs_out_at = _timestamp(window.get("runs_out_at"))
            runs_out = _number(window.get("runs_out"))
            if runs_out_at is not None and runs_out_at > now and runs_out:
                current = result["credits"].get(provider)
                if current is None or runs_out_at < current["runs_out_at"]:
                    result["credits"][provider] = {"provider": provider, "window": window["name"],
                                                   "runs_out_at": runs_out_at, "runs_out": runs_out,
                                                   "account_ref": account.get("account_ref")}
            if ("daily" in window["name"].lower() and remaining is not None
                    and remaining > ALLOWANCE_RESERVE_PERCENT and window.get("unlimited") is not True
                    and (resets_at is None or resets_at > now)):
                daily_map = result.setdefault("daily_pools", {})
                prev = daily_map.get(provider)
                if prev is None or (resets_at is not None and (prev.get("resets_at") is None or resets_at < prev["resets_at"])):
                    daily_map[provider] = {"provider": provider, "window": window["name"],
                                           "remaining_percent": remaining, "resets_at": resets_at,
                                           "limit": _number(window.get("limit")),
                                           "account_ref": account.get("account_ref")}
            # A promotional window is not an ordinary included allowance
            # merely because its name looks like a model or "<model> tokens".
            # Its advertised terms alone decide eligibility; never let either
            # rejected or accepted promo metadata fall through and overwrite it.
            if _is_promotional_window(window):
                deadlines = [date for date in (
                    _timestamp(window.get("free_until") or window.get("promo_until")), resets_at)
                    if date is not None]
                promo_until = min(deadlines) if deadlines else None
                confirmed_free = window.get("free_until_explicit") is True or any(
                    label in window["name"].lower()
                    for label in ("limited-time free", "limited free", "free trial", "限时免费"))
                has_promo_headroom = (window.get("unlimited") is True
                                      or (remaining is not None and remaining > ALLOWANCE_RESERVE_PERCENT))
                promo_models = [
                    m.strip().lower() for m in (window.get("models") or ())
                    if isinstance(m, str) and m.strip()
                    and ("/" not in m.strip() or m.strip().lower().startswith(f"{provider}/"))
                ]
                if (window.get("aside") is True or not confirmed_free or not has_promo_headroom
                        or not valid_account or account.get("account_identified") is not True
                        or promo_until is None or promo_until <= now or not promo_models):
                    continue
                promo_map = result.setdefault("promotions", {})
                promo_entry = {
                    "provider": provider, "window": window["name"],
                    "confirmed_free": True,
                    "remaining_percent": remaining, "free_until": promo_until,
                    "models": promo_models,
                    "account_ref": account_ref,
                }
                prev_promo = promo_map.get(provider)
                if prev_promo is None or promo_until < prev_promo["free_until"]:
                    promo_map[provider] = promo_entry
                for promo_model in promo_models:
                    if promo_model == "*" or promo_model == f"{provider}/*":
                        continue
                    target_key = promo_model if "/" in promo_model else f"{provider}/{promo_model}"
                    result["models"].setdefault(target_key, {
                        "provider": provider, "window": window["name"],
                        "remaining_percent": remaining if remaining is not None else 100.0,
                        "resets_at": promo_until, "limit": _number(window.get("limit")),
                        "account_ref": account_ref, "model": promo_model.split("/", 1)[-1],
                        "promotional": True,
                        "confirmed_free": True,
                    })
                continue
            if window.get("aside") is True:
                continue
            match = _MODEL_TOKENS.fullmatch(window["name"])
            if match is not None:
                if remaining is None or window.get("unlimited") is True:
                    continue
                model = match["model"].lower()
                entry = {"provider": provider, "window": window["name"], "remaining_percent": remaining,
                         "resets_at": resets_at, "limit": _number(window.get("limit")),
                         "account_ref": account.get("account_ref")}
                if model in _UNNAMED or " " in model:  # a description, not a model id
                    result["unattributed"].append(entry)
                else:
                    result["models"][f"{provider}/{model}"] = {**entry, "model": model}
            else:
                # Direct model-named quota window (e.g. ZCode Start Plan "GLM-5.4", "GLM-5.3-Flash").
                win_name = window["name"].strip()
                win_lower = win_name.lower()
                win_limit = _number(window.get("limit"))
                if (remaining is not None and window.get("unlimited") is not True
                        and win_limit is not None and win_limit > 0
                        and _DIRECT_MODEL_WINDOW.fullmatch(win_name)
                        and win_lower not in _UNNAMED
                        and any(ch.isdigit() for ch in win_name)):
                    entry = {"provider": provider, "window": win_name, "remaining_percent": remaining,
                             "resets_at": resets_at, "limit": win_limit,
                             "account_ref": account.get("account_ref"), "model": win_lower}
                    result["models"][f"{provider}/{win_lower}"] = entry
    return result


def allowance_active(allowance: Mapping[str, Any] | None, *, now: float) -> bool:
    if not allowance:
        return False
    resets_at = allowance.get("resets_at")
    return (allowance.get("remaining_percent", 0) > ALLOWANCE_RESERVE_PERCENT
            and (resets_at is None or resets_at > now))


def gateway_connection(connection: Mapping[str, Any], magpie_url: str | None = None) -> bool:
    """The connection is the local Magpie gateway (same loopback port as its URL)."""
    origin = urlsplit(magpie_url or os.environ.get("REVERSE_AGENT_MAGPIE_URL", "http://127.0.0.1:3425"))
    try:
        url = urlsplit(str(connection.get("base_url") or ""))
        port, expected = url.port, origin.port
    except ValueError:
        return False
    return url.hostname in {"127.0.0.1", "::1", "localhost"} and port is not None and port == expected


def _free_entitlement_account(model_id: str, allowances: Mapping[str, Any],
                              *, now: float) -> Mapping[str, Any]:
    provider = model_id.split("/", 1)[0].lower()
    account = (allowances.get("free_entitlement_accounts") or {}).get(provider) or {}
    if account.get("evidence_observed_at", float("inf")) <= now < account.get("evidence_valid_until", 0):
        return account
    return {}


def effective_cost(binding: Mapping[str, Any], connection: Mapping[str, Any], owner: Mapping[str, Any],
                   allowances: Mapping[str, Any], *, now: float,
                   magpie_url: str | None = None) -> tuple[str, dict[str, Any]]:
    """The binding's cost class with Magpie's time-limited resources applied, and why.

    Returns ``(cost_class, resources)``; ``resources`` is empty when nothing applies.
    """
    from .routing_inputs import binding_cost_class, explicit_cost_class, routing_group_id, weekly_pace_config
    cost_class = binding_cost_class(binding, connection, owner)
    # A weekly-paced account (Codex, Claude...) keeps its subscription guards: pacing,
    # quota capacity and reset buffers apply only to the subscription class.
    paced = {str(name).lower() for name in weekly_pace_config(owner).get("providers", ())}
    model_id = binding.get("model_id") if isinstance(binding.get("model_id"), str) else ""
    if "/" not in model_id or not allowances or not gateway_connection(connection, magpie_url):
        return cost_class, {}
    # Preserve the existing primary-member base policy for group routing.
    # A group with multiple possible members cannot prove one exact free
    # entitlement from its primary member alone.
    effective_model_id = model_id
    group = routing_group_id(model_id)
    single_member = not group
    if group:
        groups = (owner or {}).get("groups") if isinstance(owner, Mapping) else None
        group_entry = groups.get(model_id) if isinstance(groups, Mapping) else None
        if not isinstance(group_entry, Mapping) and isinstance(groups, Mapping):
            group_entry = next((v for k, v in groups.items() if str(k).lower() == model_id.lower() and isinstance(v, Mapping)), None)
        members = group_entry.get("members") if isinstance(group_entry, Mapping) else None
        if isinstance(members, (list, tuple)) and members and isinstance(members[0], str) and "/" in members[0]:
            effective_model_id = members[0]
            single_member = len(members) == 1
            if not explicit_cost_class(binding, connection, owner):
                cost_class = binding_cost_class({**binding, "model_id": effective_model_id}, connection, owner)
    provider = effective_model_id.split("/", 1)[0].lower()
    explicit = explicit_cost_class(binding, connection, owner)
    account = _free_entitlement_account(effective_model_id, allowances, now=now)
    if connection.get("account_ref") and connection["account_ref"] != account.get("account_ref"):
        account = {}
    # Preserve explicit Owner policy, native CLI subscriptions and paced
    # upstream guards. Contradictory current catalog pricing invalidates an
    # otherwise legacy free default (not an explicit Owner policy).
    price = (allowances.get("catalog") or {}).get(effective_model_id.lower()) or {}
    price_rate = price.get("rate")
    if (not explicit and cost_class == "free"
            and (price.get("free") is False or price.get("conflicting") is True
                 or (type(price_rate) in (int, float) and price_rate > 0))):
        cost_class = "paid_api"
    can_promote = (single_member and bool(account) and not explicit and provider not in paced
                   and connection.get("auth_method") != "external_cli_session"
                   and not routing_group_id(effective_model_id))
    resources: dict[str, Any] = {}
    allowance = (allowances.get("models") or {}).get(effective_model_id.lower())
    if allowance_active(allowance, now=now) and (
            not allowance.get("promotional") or _confirmed_promo_active(
                effective_model_id, allowance, allowances, deadline="resets_at", now=now)):
        scoped_allowance = (bool(account) and allowance.get("provider") == provider
                            and allowance.get("account_ref") == account.get("account_ref")
                            and (not allowance.get("promotional") or
                                 (allowance.get("confirmed_free") is True
                                  and type(allowance.get("resets_at")) in (int, float))))
        resources["allowance"] = {key: allowance.get(key) for key in
                                  ("window", "remaining_percent", "resets_at", "limit")}
        if cost_class == "subscription" and can_promote and scoped_allowance:
            resources["allowance"].update(default_cost_class=cost_class, **account)
            cost_class = "free"
    credit = (allowances.get("credits") or {}).get(provider)
    if credit and cost_class in {"free", "subscription"}:
        resources["credit_expiry"] = {key: credit.get(key) for key in ("window", "runs_out_at", "runs_out")}
    plan_expiry = (allowances.get("plan_expiries") or {}).get(provider)
    if plan_expiry and cost_class in {"free", "subscription"} and plan_expiry.get("plan_until", 0) > now:
        resources["plan_expiry"] = {key: plan_expiry.get(key) for key in ("plan", "plan_until", "renew")}
    daily = (allowances.get("daily_pools") or {}).get(provider)
    if daily and cost_class in {"free", "subscription"}:
        resources["daily_pool"] = {key: daily.get(key) for key in ("window", "remaining_percent", "resets_at", "limit")}
    promo = _promotion_for(effective_model_id, allowances, now=now)
    if (promo is not None and account and promo.get("provider") == provider
            and promo.get("confirmed_free") is True
            and promo.get("account_ref") == account.get("account_ref")
            and type(promo.get("free_until")) in (int, float) and now < promo["free_until"]):
        resources["promotional_free"] = {key: promo.get(key) for key in
                                         ("window", "remaining_percent", "free_until", "account_ref")}
        if cost_class == "subscription" and can_promote:
            resources["promotional_free"]["default_cost_class"] = cost_class
            cost_class = "free"
    entitlement = model_entitlement(effective_model_id, allowances, now=now)
    if (entitlement["kind"] == FREE_MODEL and can_promote
            and binding.get("free_status") != "paid"):
        # The current catalog expressly prices this exact model at zero and
        # the gateway has an identified, fresh account for that provider.
        resources["free_model"] = {
            **{key: entitlement.get(key) for key in ("free", "rate", "rate_was", "promotion")
               if key in entitlement},
            **account, "default_cost_class": cost_class,
        }
        cost_class = "free"
    if (cost_class in {"subscription", "paid_api"} and model_id == effective_model_id
            and not model_id.lower().startswith(("group/", "auto/"))
            and provider not in paced and entitlement["kind"] == ACCOUNT_CREDITS):
        account = (allowances.get("credit_rate_accounts") or {}).get(provider) or {}
        rate, normal_rate = entitlement.get("rate"), entitlement.get("rate_was")
        if (now < account.get("evidence_valid_until", 0)
                and type(rate) in (int, float) and type(normal_rate) in (int, float)
                and math.isfinite(normal_rate) and 0 < rate < normal_rate):
            resources["credit_rate_offer"] = {
                **account, "current_rate": rate, "normal_rate": normal_rate,
            }
    return cost_class, resources


def _approach(seconds_left: float, horizon: float) -> float:
    """0 at the horizon or beyond, rising to 1 when the moment is now."""
    return max(0., min(1., 1. - seconds_left / horizon))


def urgency(resources: Mapping[str, Any] | None, *, now: float) -> float:
    """Bounded preference for using a resource before it resets or runs out."""
    if not resources:
        return 0.
    bonus = 0.
    allowance = resources.get("allowance")
    if allowance:
        bonus += ALLOWANCE_BASE_BONUS
        resets_at = allowance.get("resets_at")
        if type(resets_at) in (int, float):
            bonus += ALLOWANCE_URGENCY_BONUS * _approach(resets_at - now, ALLOWANCE_HORIZON_SECONDS)
    credit = resources.get("credit_expiry")
    if credit and type(credit.get("runs_out_at")) in (int, float):
        bonus += CREDIT_URGENCY_BONUS * _approach(credit["runs_out_at"] - now, CREDIT_HORIZON_SECONDS)
    plan_expiry = resources.get("plan_expiry")
    if plan_expiry and type(plan_expiry.get("plan_until")) in (int, float) and plan_expiry["plan_until"] > now:
        bonus += PLAN_EXPIRY_URGENCY_BONUS * _approach(plan_expiry["plan_until"] - now, CREDIT_HORIZON_SECONDS)
    daily = resources.get("daily_pool")
    if daily:
        bonus += ALLOWANCE_BASE_BONUS
        resets_at = daily.get("resets_at")
        if type(resets_at) in (int, float):
            bonus += DAILY_POOL_URGENCY_BONUS * _approach(resets_at - now, ALLOWANCE_HORIZON_SECONDS)
    promo = resources.get("promotional_free")
    if promo:
        bonus += PROMO_BASE_BONUS
        free_until = promo.get("free_until")
        if type(free_until) in (int, float):
            bonus += PROMO_URGENCY_BONUS * _approach(free_until - now, ALLOWANCE_HORIZON_SECONDS)
    return round(min(0.95, bonus), 6)


def native_subscription_evidence(connection: Mapping[str, Any], quota: Mapping[str, Any], *,
                                 now: float) -> dict[str, Any]:
    """Project verified headroom on a managed account for the Standard CLI route."""
    from .quota_reservation import ADMISSION_FRESHNESS_SECONDS
    from .subscription_gateway import is_native_route
    from ..model_access.contracts import NATIVE_CLI_PROVIDERS
    from ..model_access.quota_forecast import parse_time
    from ..model_access.subscription_quota import CODEX_PRO_WEEKLY_ONLY

    account = connection.get("account_ref")
    endpoint = connection.get("base_url")
    if (not isinstance(account, str) or not account.strip() or not is_native_route("codex", connection)
            or (connection.get("upstream_provider_id"), connection.get("protocol_family"), "codex")
                != NATIVE_CLI_PROVIDERS["codex"]
            or not isinstance(endpoint, str) or endpoint.lower().removesuffix("/") not in
                {"https://chatgpt.com", "https://chatgpt.com:443"}
            or quota.get("account_ref") != account or quota.get("state") != "OBSERVED"
            or quota.get("fresh") is not True or quota.get("uncertain") or quota.get("eligible") is False
            or quota.get("aged_admission") or quota.get("reading_age_seconds") is not None):
        return {}
    at = parse_time(quota.get("observed_at"))
    if at is None or not 0 <= now - at < ADMISSION_FRESHNESS_SECONDS:
        return {}
    source = (quota.get("source"), quota.get("provenance"))
    official = source == ("codex_session_log", "OFFICIAL_VIA_CLI")
    identified = source == ("magpie", "EXTERNAL_MAGPIE") and quota.get("account_identified") is True
    plan = str(quota.get("plan") or "").casefold()
    if quota.get("quota_window_policy") == CODEX_PRO_WEEKLY_ONLY:
        if not ((official and plan in {"pro", "prolite"}) or (identified and plan in {"", "pro", "prolite"})):
            return {}
        required = {"weekly"}
    elif official and plan == "plus" and not quota.get("quota_window_policy"):
        required = {"five_hour", "weekly"}
    else:
        return {}
    windows = quota.get("windows")
    if not isinstance(windows, (list, tuple)) or len(windows) != len(required):
        return {}
    until = at + ADMISSION_FRESHNESS_SECONDS
    for window in windows:
        if not isinstance(window, Mapping) or not isinstance(window.get("window"), str) or window["window"] not in required:
            return {}
        required.remove(window["window"])
        used = window.get("used_percent")
        reset = parse_time(window.get("resets_at"))
        if (type(used) not in (int, float) or not 0 <= used < 100
                or window.get("reset_passed") or reset is None or reset <= now):
            return {}
        until = min(until, reset)
    return {"account_ref": account, "observed_at": at, "valid_until": until,
            "basis": "native_subscription_included_usage"}
