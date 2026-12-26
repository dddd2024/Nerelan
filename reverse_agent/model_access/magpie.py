"""Default-off, read-only observations from a loopback Magpie gateway.

Only cached quotas are requested. No credential discovery or logging occurs here.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request

from . import http_safe


def magpie_enabled(env: Mapping[str, str]) -> bool:
    return env.get("REVERSE_AGENT_MAGPIE") == "1"


# Application identification only. Magpie accepts any Authorization value, so this
# is a fixed local constant and never an upstream credential.
MAGPIE_AUTH = "Bearer magpie-nerelan"


def validate_loopback_origin(base_url: Any) -> bool:
    """True only for a loopback http(s) origin with no credentials and no query.

    Every Magpie read validates its origin here so no caller can widen it.
    """
    try:
        url = urlsplit(base_url)
        if (url.scheme not in ("http", "https") or url.hostname not in ("127.0.0.1", "::1", "localhost")
                or url.username is not None or url.password is not None or url.path not in ("", "/")
                or url.query or url.fragment):
            return False
        url.port  # Validate the port before issuing any request.
    except (TypeError, ValueError, AttributeError):
        return False
    return True


def _decode(payload: Any) -> Any:
    if isinstance(payload, (str, bytes, bytearray)):
        try:
            return json.loads(payload)
        except (ValueError, UnicodeError):
            return None
    return payload


def _private_strings(payload: Any) -> set[str]:
    values: set[str] = set()
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key in ("user", "alias", "from") and isinstance(value, str) and value:
                values.add(value)
            values.update(_private_strings(value))
    elif isinstance(payload, list):
        for value in payload:
            values.update(_private_strings(value))
    return values


def _text(value: Any, secrets: set[str]) -> str | None:
    if not isinstance(value, str) or not value or any(s in value for s in secrets):
        return None
    if any('\ud800' <= ch <= '\udfff' for ch in value):
        return None
    return value


def parse_hello(payload: Any) -> str | None:
    payload = _decode(payload)
    if not isinstance(payload, dict) or payload.get("name") != "magpie":
        return None
    return _text(payload.get("version"), _private_strings(payload))


def _number(value: Any, maximum: float = math.inf) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0 or value > maximum:
        return None
    # Avoid converting arbitrarily large JSON integers to floats.
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _rate(value: Any) -> float | None:
    """A non-negative finite credit multiplier, else None."""
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    return float(value)


def parse_models(payload: Any) -> list[dict[str, Any]]:
    payload = _decode(payload)
    if not isinstance(payload, dict) or payload.get("object") != "list" or not isinstance(payload.get("data"), list):
        return []
    secrets = _private_strings(payload)
    result = []
    for item in payload["data"]:
        if not isinstance(item, dict):
            continue
        model_id = _text(item.get("id"), secrets)
        if model_id is None:
            continue
        architecture = item.get("architecture") if isinstance(item.get("architecture"), dict) else {}
        modalities = item.get("input_modalities", item.get("modalities", architecture.get("input_modalities", ["text"])))
        top_provider = item.get("top_provider") if isinstance(item.get("top_provider"), dict) else {}
        result.append({
            "model_id": model_id,
            "provider": model_id.split("/", 1)[0] if "/" in model_id else _text(item.get("owned_by"), secrets),
            "display_name": _text(item.get("display_name"), secrets),
            "reasoning": item.get("reasoning") if isinstance(item.get("reasoning"), bool) else None,
            "context_window": _number(item.get("context_window", item.get("context_length"))),
            "max_output_tokens": _number(item.get("max_output_tokens", top_provider.get("max_completion_tokens"))),
            "input_modalities": [m for m in modalities if isinstance(m, str) and m in {"text", "image", "audio", "video"}]
                if isinstance(modalities, list) else ["text"],
            "native_endpoints": [endpoint for endpoint in item.get("native_endpoints", [])
                                 if isinstance(endpoint, str) and endpoint in {"/v1/responses", "/responses", "/v1/chat/completions", "/chat/completions", "responses", "chat/completions"}]
                if isinstance(item.get("native_endpoints", []), list) else [],
            # A Magpie routing group or auto-router id, served by several member accounts.
            "is_group": model_id.startswith(("group/", "auto/")),
            # The model's own price on its account (Owner 2026-12-08): ``free`` or a
            # ``rate`` of 0 spends none of the account's ordinary credits; a ``rate_was``
            # above ``rate`` is a running promotion. None when Magpie does not say.
            "free": item.get("free") if isinstance(item.get("free"), bool) else None,
            "rate": _rate(item.get("rate")),
            "rate_was": _rate(item.get("rateWas")),
        })
    return result


def _date(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _account() -> dict[str, Any]:
    return dict(provider=None, kind=None, plan=None, account_ref=None, windows=[],
                cached_windows=[], state="UNKNOWN", reason="invalid_schema", observed_at=None,
                provenance="EXTERNAL_MAGPIE", source_version=None, reset_cards=None)


def _reset_cards(raw: Any) -> dict[str, Any] | None:
    """Count and soonest expiry of held Codex rate-limit resets; card ids are dropped."""
    if not isinstance(raw, dict) or _number(raw.get("count"), 1000) is None:
        return None
    each = raw.get("each")
    expiries = [_date(card.get("until")) for card in (each if isinstance(each, list) else ())
                if isinstance(card, dict)]
    soonest = min((date for date in expiries if date), default=None)
    return {"count": int(raw["count"]), "next_expires_at": soonest.isoformat() if soonest else None}


def parse_quotas(payload: Any, now: datetime, max_age_seconds: float = 900) -> list[dict[str, Any]]:
    """Normalize cache readings; unknown observations contain no quota percentages.

    source_version is populated by fetch after the separate hello handshake.
    """
    payload = _decode(payload)
    if not isinstance(payload, dict) or payload.get("object") != "list" or not isinstance(payload.get("data"), list):
        return [_account()]
    secrets = _private_strings(payload)
    result = []
    for raw in payload["data"]:
        account = _account()
        result.append(account)
        if not isinstance(raw, dict):
            continue
        provider = _text(raw.get("provider"), secrets)
        user = raw.get("user")
        account.update(provider=provider, kind=raw.get("kind") if raw.get("kind") in ("subscription", "plan", "balance") else None,
                       plan=_text(raw.get("plan"), secrets), reset_cards=_reset_cards(raw.get("resets")))
        plan_until = _date(raw.get("until"))
        if plan_until is not None:
            account["plan_until"] = plan_until.isoformat()
        raw_renew = raw.get("renew")
        if isinstance(raw_renew, str) and raw_renew.strip().lower() in ("on", "off"):
            account["renew"] = raw_renew.strip().lower()
        if provider:
            identified = isinstance(user, str) and bool(user.strip())
            identity = json.dumps([provider, user if identified else None], ensure_ascii=True)
            account["account_ref"] = hashlib.sha256(identity.encode()).hexdigest()[:12]
            if identified:
                account["account_identified"] = True
        dates = [_date(raw[key]) for key in ("readAt", "asOf") if key in raw]
        if dates and all(dates):
            account["observed_at"] = min(dates).isoformat()
        reason, undated = None, False
        if not provider or not account["kind"]:
            reason = "invalid_schema"
        elif "error" in raw:
            reason = "quota_error"
        elif raw.get("readDeferred") is not None and raw.get("readDeferred") is not False:
            reason = "read_deferred"
        elif not dates:
            # Magpie leaves asOf out of a new reading and readAt out when it does not know it:
            # the windows are real, only their age is unknown.
            undated = True
        elif not all(dates) or not isinstance(now, datetime) or now.tzinfo is None or _number(max_age_seconds) is None:
            reason = "invalid_timestamp"
        elif any((now - date).total_seconds() < 0 for date in dates):
            reason = "invalid_timestamp"
        elif any((now - date).total_seconds() > max_age_seconds for date in dates):
            account["state"] = "STALE"
            reason = "stale_reading"
        windows = raw.get("windows")
        if reason is None and (not isinstance(windows, list) or not windows):
            reason = "missing_windows"
        # Validate windows with the same checks/privacy filtering for fresh,
        # undated, and stale readings.  Stale windows are preserved in
        # cached_windows for display only; windows stays [] so admission
        # semantics treat stale the same as unknown.
        stale = reason == "stale_reading"
        normalized = []
        if reason is None or stale:
            for window in (windows if isinstance(windows, list) else []):
                if not isinstance(window, dict):
                    reason = "invalid_window"
                    normalized = []
                    break
                used, remaining = _number(window.get("used"), 100), _number(window.get("remaining"), 100)
                name = _text(window.get("name"), secrets)
                reset = _date(window.get("resetsAt"))
                if name is None or used is None or remaining is None or ("resetsAt" in window and reset is None) or ("unlimited" in window and not isinstance(window["unlimited"], bool)):
                    reason = "invalid_window"
                    normalized = []
                    break
                entry = dict(name=name, used_percent=used, remaining_percent=remaining,
                             resets_at=reset.isoformat() if reset else None,
                             unlimited=window.get("unlimited", False))
                # Magpie marks a window "aside" when it is shown for information and does
                # not decide whether the account can serve (workbuddy's "Credits" beside its
                # gating "Total credits"). Kept so admission reads only gating windows.
                if window.get("aside") is True:
                    entry["aside"] = True
                # Size, expiry and promotional scope of time-limited resources (#1471, #1533),
                # kept only when Magpie states them; malformed fields invalidate the window.
                if "promotional" in window:
                    if not isinstance(window["promotional"], bool):
                        reason = "invalid_window"
                        normalized = []
                        break
                    entry["promotional"] = window["promotional"]
                for promo_key in ("freeUntil", "promoUntil"):
                    if promo_key in window:
                        promo_dt = _date(window[promo_key])
                        if promo_dt is None:
                            reason = "invalid_window"
                            normalized = []
                            break
                        prior = _date(entry.get("free_until"))
                        entry["free_until"] = min(prior, promo_dt).isoformat() if prior else promo_dt.isoformat()
                        # promoUntil alone can describe a nonzero discount;
                        # only freeUntil expressly promises a free interval.
                        if promo_key == "freeUntil":
                            entry["free_until_explicit"] = True
                if reason == "invalid_window":
                    break
                if "models" in window:
                    raw_models = window["models"]
                    if not isinstance(raw_models, list):
                        reason = "invalid_window"
                        normalized = []
                        break
                    parsed_models = []
                    for item in raw_models:
                        clean_model = _text(item, secrets) if isinstance(item, str) else None
                        if not clean_model:
                            reason = "invalid_window"
                            normalized = []
                            break
                        parsed_models.append(clean_model)
                    if reason == "invalid_window":
                        break
                    entry["models"] = parsed_models
                if _number(window.get("limit")) is not None:
                    entry["limit"] = window["limit"]
                runs_out_at = _date(window.get("runsOutAt"))
                if runs_out_at is not None and _number(window.get("runsOut")) is not None:
                    entry.update(runs_out_at=runs_out_at.isoformat(), runs_out=window["runsOut"])
                normalized.append(entry)
        if reason is None:
            account.update(state="UNDATED", reason="no_read_time") if undated else account.update(state="FRESH", reason=None)
            account.update(windows=normalized, cached_windows=[])
        elif reason == "stale_reading":
            account.update(state="STALE", reason=reason, windows=[], cached_windows=normalized)
        else:
            # Errors (including invalid_window found while validating a stale
            # reading) override any earlier stale state to UNKNOWN.
            account.update(state="UNKNOWN", reason=reason, windows=[], cached_windows=[])
    counts: dict[str, int] = {}
    for account in result:
        ref = account["account_ref"]
        if ref:
            counts[ref] = counts.get(ref, 0) + 1
    for account in result:
        if counts.get(account["account_ref"], 0) > 1:
            account.update(state="UNKNOWN", reason="duplicate_account", windows=[], cached_windows=[])
    return result


def fetch_magpie_snapshot(base_url: str = "http://127.0.0.1:3425", timeout: float = 2.0,
                          opener: Any = None, *, refresh: bool = False) -> dict[str, Any]:
    """Fetch explicitly; callers may pass REVERSE_AGENT_MAGPIE_URL as base_url.

    When ``refresh`` is True, query ``/v1/magpie/quotas`` without ``?kept=1`` so
    Magpie actively probes stale/expired upstream windows.
    The injectable opener has the same callable contract as http_safe.urlopen.
    """
    snapshot = dict(status="refused", version=None, models=[], accounts=[], reason="invalid_url")
    if not validate_loopback_origin(base_url):
        return snapshot
    open_request = opener or http_safe.urlopen

    def get(path: str) -> Any:
        request = Request(base_url.rstrip("/") + path, headers={"Authorization": MAGPIE_AUTH}, method="GET")
        with open_request(request, timeout=timeout) as response:
            status = response.getcode()
            if status is not None and not 200 <= status < 300:
                raise HTTPError(request.full_url, status, "request refused", {}, None)
            return _decode(response.read())

    try:
        hello = get("/api/hello")
        version = parse_hello(hello)
        if version is None:
            snapshot.update(status="not_magpie", reason="invalid_hello")
            return snapshot
        snapshot["version"] = version
        models = parse_models(get("/v1/models"))
        quota_path = "/v1/magpie/quotas" if refresh else "/v1/magpie/quotas?kept=1"
        accounts = parse_quotas(get(quota_path), datetime.now(timezone.utc))
        for account in accounts:
            account["source_version"] = version
        snapshot.update(status="available", models=models, accounts=accounts, reason=None)
    except HTTPError as exc:
        snapshot.update(status="refused" if 300 <= exc.code < 400 else "unavailable",
                        reason="redirect_refused" if 300 <= exc.code < 400 else "http_error")
    except Exception:
        # Transport errors may embed URLs, response bodies, or personal data.
        snapshot.update(status="unavailable", reason="request_failed")
    return snapshot


DEFAULT_MAGPIE = {"enabled": False, "executable": "", "base_url": "http://127.0.0.1:3425"}


def validate_settings(value: Any, *, check_file: bool = True) -> dict[str, Any]:
    """Validate Owner metadata; defer file existence on load to keep host startup available."""
    if not isinstance(value, dict) or set(value) - set(DEFAULT_MAGPIE):
        raise ValueError("invalid Magpie settings")
    result = {**DEFAULT_MAGPIE, **value}
    if type(result["enabled"]) is not bool:
        raise ValueError("Magpie enabled must be a boolean")
    executable = result["executable"]
    if not isinstance(executable, str):
        raise ValueError("Magpie executable must be an absolute .exe path")
    if executable or result["enabled"]:
        path = Path(executable)
        if not path.is_absolute() or path.suffix.lower() != ".exe":
            raise ValueError("Magpie executable must be an absolute .exe path")
        if check_file and not path.is_file():
            raise ValueError("Magpie executable must be an existing file")
    try:
        url = urlsplit(result["base_url"])
        host = url.hostname
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError()
        if (url.scheme not in ("http", "https") or url.username is not None or url.password is not None
                or url.path not in ("", "/") or url.query or url.fragment or url.port == 0):
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Magpie base_url must be a loopback HTTP(S) origin") from None
    result["base_url"] = result["base_url"].rstrip("/")
    return result
