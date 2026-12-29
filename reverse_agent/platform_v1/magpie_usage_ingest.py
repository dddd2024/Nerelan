"""Read-only ingestion of Magpie's per-request usage CSV (P1 step 1).

Why this exists: `equivalent_cost()` in this repository prices tokens from a
published list. Magpie already records what each request actually cost, which
account it ran on, whether the model was swapped and whether it was rejected.
Reading that is strictly cheaper and more accurate than estimating it — and it
answers the three cost bases the Owner asked to keep apart:

* **cash**    — billed pay-as-you-go spend (``billing_class == "payg"``);
* **quota**   — allowance consumed on a signed-in subscription, valued at the
  price Magpie reports (``billing_class == "subscription"``);
* **list price** — the local estimate, still the fallback when Magpie is absent.

Magpie's provider_account identifies the subscription that answered the call.
The session creator can be different, for example after failover. A key
fingerprint identifies API traffic. Neither an agent login nor a reported
list value establishes an actual subscription debit.

Boundaries — this module never changes dispatch, never calls a model, and never
stores an account identity:

* the executable must be given explicitly (``REVERSE_AGENT_MAGPIE_EXE``); there
  is no machine-path default and no PATH lookup;
* the CSV is read through one bounded subprocess with a timeout, no shell;
* account identity is reduced to a salted-free SHA-256 prefix — the raw e-mail
  or key name never reaches disk;
* an absent Magpie, a timeout or a malformed CSV yields ``[]``, never an error.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import re
import subprocess
import tempfile
from decimal import Decimal
from itertools import chain
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from ..model_access.magpie_usage import unknown_session_provider
from ..model_access.quota_forecast import parse_time

# Bounded so a long window cannot exhaust memory; Magpie writes one row per request.
MAX_ROWS = 20_000
CACHE_LIMIT = 5_000
NORMALIZATION_VERSION = 6
DEFAULT_LAST = "6h"
DEFAULT_TIMEOUT = 25.0

# Columns kept from the CSV. Everything else (keys, caller names, error bodies)
# is dropped on purpose: it is either PII or not needed for economics.
_TOKEN_COLUMNS = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cache_read": "cache_read_tokens",
    "cache_write": "cache_write_tokens",
    "reasoning": "reasoning_tokens",
}


def magpie_executable(env: Mapping[str, str] | None = None) -> Optional[Path]:
    """The explicitly configured Magpie CLI, or ``None``.

    No default and no PATH lookup: running an arbitrary binary found by name is
    exactly the kind of implicit authority this repository avoids.
    """
    raw = (env if env is not None else os.environ).get("REVERSE_AGENT_MAGPIE_EXE", "").strip()
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_absolute() and path.is_file() else None


def _number(value: Any) -> Optional[float]:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _flag(value: Any) -> bool:
    return str(value).strip().lower() in {"true", "1", "yes"}


def _account_id(value: Any) -> Optional[str]:
    """Stable, non-reversible account handle; the raw identifier is discarded."""
    text = str(value or "").strip().lower()
    if not text:
        return None
    return "acct_" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def read_usage(exe: Path, *, last: str = DEFAULT_LAST,
               timeout: float = DEFAULT_TIMEOUT) -> list[dict[str, Any]]:
    """Run ``magpie usage --csv --last <last>`` once and parse it.

    Read-only: the CLI prints what it already stored. A non-zero exit, a timeout
    or an unreadable file returns ``[]`` — the caller degrades to list-price
    estimates instead of failing.
    """
    command = [str(exe), "usage", "--csv", "--last", str(last)]
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell, explicit path
            command, capture_output=True, text=True, timeout=timeout,
            shell=False, check=False, encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return []
    if completed.returncode != 0 or not completed.stdout:
        return []
    return parse_usage_csv(completed.stdout)


def parse_usage_csv(text: str) -> list[dict[str, Any]]:
    """Normalize Magpie's CSV into rows safe to persist and aggregate."""
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or "cost_usd" not in reader.fieldnames:
        return []
    rows: list[dict[str, Any]] = []
    for raw in reader:
        if len(rows) >= MAX_ROWS:
            break
        row = _normalize(raw)
        if row is not None:
            rows.append(row)
    return rows


def _normalize(raw: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    request_id = str(raw.get("request_id") or "").strip()
    time = str(raw.get("time") or "").strip()
    if not request_id and not time:
        return None
    agent = str(raw.get("agent") or "").strip().lower() or None
    # Both sides of a Codex log/gateway pair can carry the response ID.
    # It is never a provider request ID. Retain only its digest.
    source = raw.get("source")
    if source == "":
        source = "gateway"  # Magpie's own records leave this CSV cell empty.
    response = raw.get("response_id")
    response_ref = None
    if (agent == "codex" and isinstance(response, str)
            and re.fullmatch(r"resp_[a-zA-Z0-9_-]{1,251}", response)):
        response_ref = hashlib.sha256(response.encode()).hexdigest()
    provider = str(raw.get("provider") or "").strip() or None
    account = _account_id(raw.get("provider_account"))
    billing_class = ("payg" if str(raw.get("provider_key_id") or "").strip()
                     else "subscription" if account and provider and not unknown_session_provider(provider)
                     else "unknown")
    tokens = {}
    for key, column in _TOKEN_COLUMNS.items():
        value = _number(raw.get(column))
        tokens[key] = int(value) if value is not None and value.is_integer() else None
    return {
        "normalization_version": NORMALIZATION_VERSION,
        "request_id": request_id or None,
        "response_ref": response_ref,
        "source": source if source in ("log", "gateway", "reported") else None,
        "handed_on": _flag(raw.get("handed_on")),
        "time": time or None,
        # ``agent`` is the executor name (codex/claude/workbuddy). ``provider`` is
        # the vendor (anthropic/openai) and must never be used for attribution.
        "agent": agent,
        # Opaque UUID: the executor reports the same value as agent_session_id,
        # which turns attribution from a time-window guess into an exact match.
        "session": str(raw.get("session") or "").strip() or None,
        "provider": provider,
        "asked_model": str(raw.get("requested_model") or "").strip() or None,
        "served_model": str(raw.get("served_model") or raw.get("model") or "").strip() or None,
        "swapped": _flag(raw.get("swapped")),
        "rejected": _flag(raw.get("rejected")),
        "status": _number(raw.get("status")),
        "tries": _number(raw.get("tries")),
        "duration_ms": _number(raw.get("duration_ms")),
        "tokens": tokens,
        # Magpie's own number, kept verbatim so a classification change is reversible.
        "reported_cost_usd": _number(raw.get("cost_usd")),
        "reported_credits": _number(raw.get("credits")),
        "account_id": account,
        "creator_id": _account_id(raw.get("session_account")),
        "billing_class": billing_class,
    }


def cost_basis_values(row: Mapping[str, Any]) -> dict[str, Optional[float]]:
    """Split one request into the cash and quota bases (never blended).

    A subscription request is paid in allowance: its reported cost is the
    opportunity value of what it consumed, so ``cash`` is a real ``0.0`` while
    ``quota`` carries the number. A pay-as-you-go request is the opposite. An
    unknown reported cost stays ``None`` in both — not zero.
    """
    row = _billing_evidence(row)
    reported = row.get("reported_cost_usd")
    if (unknown_session_provider(row.get("provider")) or _number(reported) is None
            or row.get("billing_class") not in {"subscription", "payg"}):
        return {"cash_cost_usd": None, "quota_opportunity_units": None}
    if row.get("billing_class") == "subscription":
        return {"cash_cost_usd": 0.0, "quota_opportunity_units": float(reported)}
    return {"cash_cost_usd": float(reported), "quota_opportunity_units": 0.0}


def _add_usd(a: float, b: float) -> float:
    """Add decimal CSV amounts without rounding sub-micro charges to zero."""
    return float(Decimal(str(a)) + Decimal(str(b)))


def _credit_summary(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Describe reported fields only. Credits from different pools have no common unit."""
    count = known = 0
    subtotal = 0.0
    pool = None
    comparable = True
    for row in rows:
        count += 1
        value = _number(row.get("reported_credits"))
        if value is not None:
            known += 1
            subtotal += value
            provider = row.get("provider")
            identity = (None if unknown_session_provider(provider) else provider, row.get("account_id"))
            if pool is None:
                pool = identity
            elif identity != pool or not all(pool):
                comparable = False
    measured = subtotal if known and comparable and math.isfinite(subtotal) else None
    return {"credit_requests": known, "reported_credits_subtotal": measured,
            "reported_credits_total": measured if known == count and pool and all(pool) else None}


def cost_facts(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate spend per account / provider, with failed-attempt cost visible.

    ``failed_cost_share`` is what makes a cheap-but-flaky route visible: it is
    the money that bought no successful response (in both bases).
    """
    accounts: dict[str, dict[str, Any]] = {}
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    totals = {"requests": 0, "failed": 0, "unknown_cost": 0,
              "cash_usd": 0.0, "quota_value_usd": 0.0,
              "failed_cash_usd": 0.0, "failed_quota_value_usd": 0.0}
    for row in _unique_rows(rows):
        basis = cost_basis_values(row)
        failed = bool(row.get("rejected")) or (row.get("status") or 0) >= 400
        key = row.get("account_id") or "unattributed"
        grouped.setdefault(key, []).append(row)
        entry = accounts.setdefault(key, {
            "account_id": None if key == "unattributed" else key,
            "billing_class": row.get("billing_class"),
            "requests": 0, "failed": 0, "unknown_cost": 0,
            "cash_usd": 0.0, "quota_value_usd": 0.0,
            "swapped": 0, "providers": set(), "models": set(),
        })
        entry["requests"] += 1
        totals["requests"] += 1
        if failed:
            entry["failed"] += 1
            totals["failed"] += 1
        if row.get("swapped"):
            entry["swapped"] += 1
        if row.get("provider"):
            entry["providers"].add(row["provider"])
        if row.get("served_model"):
            entry["models"].add(row["served_model"])
        cash, quota = basis["cash_cost_usd"], basis["quota_opportunity_units"]
        if cash is None or quota is None:
            entry["unknown_cost"] += 1
            totals["unknown_cost"] += 1
            continue
        entry["cash_usd"] = _add_usd(entry["cash_usd"], cash)
        entry["quota_value_usd"] = _add_usd(entry["quota_value_usd"], quota)
        totals["cash_usd"] = _add_usd(totals["cash_usd"], cash)
        totals["quota_value_usd"] = _add_usd(totals["quota_value_usd"], quota)
        if failed:
            totals["failed_cash_usd"] = _add_usd(totals["failed_cash_usd"], cash)
            totals["failed_quota_value_usd"] = _add_usd(totals["failed_quota_value_usd"], quota)
    totals.update(_credit_summary(chain.from_iterable(grouped.values())))
    for key, entry in accounts.items():
        entry.update(_credit_summary(grouped[key]))
        entry["providers"] = sorted(entry["providers"])
        entry["models"] = sorted(entry["models"])[:8]
        entry["spend_total"] = _add_usd(entry["cash_usd"], entry["quota_value_usd"])
    totals["spend_total"] = _add_usd(totals["cash_usd"], totals["quota_value_usd"])
    totals["failed_cost_share"] = (
        round((totals["failed_cash_usd"] + totals["failed_quota_value_usd"]) / totals["spend_total"], 4)
        if totals["spend_total"] else None)
    totals["basis_provenance"] = "magpie_reported_cost"
    # A conflicting window has no measured zero. Preserve any genuine
    # subtotal from other, independently priced requests.
    for bucket in chain((totals,), accounts.values()):
        if bucket["requests"] and bucket["unknown_cost"] == bucket["requests"]:
            bucket["cash_usd"] = bucket["quota_value_usd"] = bucket["spend_total"] = None
    return {"totals": totals, "accounts": accounts}


def default_cache_path() -> Path:
    base = os.environ.get("REVERSE_AGENT_RUNTIME_DIR") or str(Path.cwd() / ".platform_v1_runtime")
    return Path(base) / "magpie_usage_cache.jsonl"


def _reported_request_id(row: Mapping[str, Any]) -> str | None:
    """Legacy CSV keys contained the raw (sometimes padded) model after time:."""
    rid = row.get("request_id")
    if not isinstance(rid, str) or not rid.strip():
        return None
    if row.get("time") and rid.strip().startswith(f"{row['time']}:"):
        return None
    return rid.strip()


def _local_key(row: Mapping[str, Any], *, include_session: bool = True) -> str:
    # Cache overlap only. This value never leaves the index as a request ID.
    fields = ("time", "agent", "served_model", "provider", "account_id", "tokens")
    if include_session:
        fields += ("session",)
    if row.get("creator_id"):
        # Match the old local index only. The payer still has to agree.
        row = dict(row, account_id=row["creator_id"])
    if isinstance(row.get("tokens"), Mapping):
        # Use the old zero-filled shape to locate possible copies, including
        # v4 rows without IDs. The original, unfilled values determine agreement.
        row = dict(row, tokens={k: row["tokens"].get(k) or 0 for k in _TOKEN_COLUMNS})
    return json.dumps([row.get(k) for k in fields], sort_keys=True)


def _legacy_key(row: Mapping[str, Any]) -> bool:
    rid = row.get("request_id")
    version = row.get("normalization_version")
    prefix = f"{row.get('time')}:"
    return (type(version) is int and 1 <= version <= 3 and isinstance(rid, str)
            and rid.startswith(prefix) and rid[len(prefix):].strip() == (row.get("served_model") or ""))


def _known_session(row: Mapping[str, Any]) -> str | None:
    session = row.get("session")
    return session if isinstance(session, str) and session.strip() else None


def _old_billing(row: Mapping[str, Any]) -> bool:
    version = row.get("normalization_version")
    return type(version) is int and 2 <= version <= 5


def _billing_evidence(row: Mapping[str, Any]) -> Mapping[str, Any]:
    # The original CSV is the only way to recover the answering account.
    # Older subscription rows saved the creator in the payer's field.
    if _old_billing(row) and "creator_id" not in row and row.get("billing_class") == "subscription":
        return dict(row, creator_id=row.get("account_id"), account_id=None, billing_class="unknown")
    return row


def _same_charge(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    if any(a.get(k) != b.get(k) for k in ("provider", "session", "reported_credits", "reported_cost_usd")):
        return False
    if a.get("creator_id") and b.get("creator_id") and a["creator_id"] != b["creator_id"]:
        return False
    if _old_billing(a):
        a, b = b, a
    if (_old_billing(b) and a.get("normalization_version") == NORMALIZATION_VERSION
            and b.get("billing_class") == "unknown" and not b.get("usage_conflict")):
        if b.get("account_id"):
            return a.get("account_id") == b["account_id"]
        if b.get("creator_id"):
            return a.get("creator_id") == b["creator_id"]
    return all(a.get(k) == b.get(k) for k in ("account_id", "billing_class"))


def _conflict(row: Mapping[str, Any]) -> dict[str, Any]:
    return dict(row, usage_conflict=True, reported_credits=None, reported_cost_usd=None, billing_class="unknown")


def rate_pressure_tokens(row: Mapping[str, Any]) -> int:
    """One call's conservative TPM load. This is not a measured token receipt."""
    tokens = row.get("tokens") if isinstance(row.get("tokens"), Mapping) else row
    total = 0
    for field in _TOKEN_COLUMNS:
        value = tokens.get(field)
        if field not in tokens and field in {"input", "output"}:
            value = tokens.get("in" if field == "input" else "out")
        if (type(value) is int or type(value) is float and math.isfinite(value)) and value > 0:
            total += int(value)
    peak = row.get("rate_pressure_tokens") if row.get("token_conflict") else None
    return max(total, peak) if type(peak) is int else total


def _response_refs(row: Mapping[str, Any]) -> set[str]:
    disputed = row.get("disputed_response_refs")
    values = disputed if isinstance(disputed, list) else []
    return {ref for ref in (row.get("response_ref"), *values)
            if isinstance(ref, str) and re.fullmatch(r"[0-9a-f]{64}", ref)}


def rate_models(row: Mapping[str, Any]) -> set[str]:
    """Candidate models for pressure only. Do not split a charge across them."""
    prior = row.get("rate_models")
    models = prior if isinstance(prior, list) else []
    served = row.get("served_model") or row.get("served") or row.get("asked_model") or row.get("model")
    return {m.strip().lower() for m in (served, *models) if isinstance(m, str) and "/" in m}


def _zero_filled(row: Mapping[str, Any]) -> bool:
    version = row.get("normalization_version")
    return type(version) is int and 1 <= version <= 4


def _comparable_counts(older: Mapping[str, Any], current: Mapping[str, Any]) -> Any:
    """Compare old automatic zeros with blanks without changing the stored evidence."""
    left, right = current.get("tokens"), older.get("tokens")
    if (_zero_filled(older) and current.get("normalization_version") in (5, NORMALIZATION_VERSION)
            and isinstance(left, Mapping) and isinstance(right, Mapping)):
        return {k: None if n == 0 and left.get(k) is None else n for k, n in right.items()}
    return right


def _retain_rate_time(result: dict[str, Any], *copies: Mapping[str, Any]) -> None:
    """Keep recent pressure even when the billing record is older than the log."""
    latest = parse_time(result.get("time"))
    result.pop("rate_time", None)
    for row in copies:
        for k in ("time", "rate_time"):
            stamp = parse_time(row.get(k))
            if stamp is not None and (latest is None or stamp > latest):
                result["rate_time"], latest = row[k], stamp


def _combine_copies(a: Mapping[str, Any], b: Mapping[str, Any]) -> Mapping[str, Any]:
    if a == b:
        return a
    # Prefer the observation that actually distinguishes blanks from zero.
    # This also retains source and hand-off evidence, absent from v4.
    if (_old_billing(a) and b.get("normalization_version") == NORMALIZATION_VERSION
            or _zero_filled(a) and b.get("normalization_version") == 5):
        a, b = b, a
    refs = _response_refs(a) | _response_refs(b)
    models = rate_models(a) | rate_models(b)
    left, right = a.get("tokens"), _comparable_counts(b, a)
    disputed = left != right or a.get("token_conflict") or b.get("token_conflict")
    # Rejection and hand-off evidence are independent of response-ID presence.
    incompatible = (len(refs) > 1 or len(models) > 1 or not _same_charge(a, b)
                    or any(k in a and k in b and a[k] != b[k] for k in ("source", "rejected", "handed_on"))
                    or ((a.get("status") or 0) >= 400) != ((b.get("status") or 0) >= 400)
                    or a.get("agent") != b.get("agent") or a.get("served_model") != b.get("served_model"))
    conflict = disputed or incompatible or a.get("usage_conflict") or b.get("usage_conflict")
    result = _conflict(a) if conflict else dict(a)
    # A later copy with equal counters can precede a third, conflicting copy.
    prior, later = parse_time(a.get("time")), parse_time(b.get("time"))
    if later is not None and (prior is None or later > prior):
        result["time"] = b["time"]
    if a.get("rate_time") or b.get("rate_time"):
        _retain_rate_time(result, a, b)
    for field in ("source", "rejected", "handed_on"):
        if field not in result and field in b:
            result[field] = b[field]
    if len(refs) == 1:
        result["response_ref"] = next(iter(refs))
    elif len(refs) > 1:
        result.update(response_ref=None, disputed_response_refs=sorted(refs))
    if models and (result.get("usage_conflict") or models - rate_models(result)):
        result["rate_models"] = sorted(models)
    if disputed:
        # Only the largest whole observation counts towards TPM. Counters
        # without consensus stay unknown, including after another refresh.
        left = left if isinstance(left, Mapping) else {}
        right = right if isinstance(right, Mapping) else {}
        result.update(token_conflict=True, rate_pressure_tokens=max(rate_pressure_tokens(a), rate_pressure_tokens(b)),
                      tokens={k: left.get(k) if left.get(k) == right.get(k) else None for k in _TOKEN_COLUMNS})
    return result


def _codex_pair(log: Mapping[str, Any], request: Mapping[str, Any]) -> bool:
    """Corroborate one native response with one eligible Magpie gateway call."""
    # v4 kept a response digest only for native Codex logs.
    local = log.get("source") == "log" or (log.get("normalization_version") == 4 and "source" not in log)
    if not local or request.get("source") not in ("", "gateway"):
        return False
    if any(row.get("usage_conflict") or row.get("rejected") or row.get("handed_on")
           or (row.get("status") or 0) >= 400 for row in (log, request)):
        return False
    if (not _known_session(log) or not log.get("served_model")
            or not _reported_counters(log) or not _reported_counters(request)
            or any(log.get(k) != request.get(k) for k in ("session", "served_model", "tokens"))):
        return False
    if (log.get("billing_class") in ("subscription", "payg")
            and request.get("billing_class") in ("subscription", "payg")
            and log["billing_class"] != request["billing_class"]):
        return False
    # A subscription account on the log contradicts a key-paid gateway
    # even when the log's supplier is unknown. A creator alone does not.
    if (log.get("account_id") and log.get("billing_class") != "payg"
            and request.get("billing_class") == "payg"):
        return False
    if (log.get("provider") and not unknown_session_provider(log["provider"])
            and log["provider"] != request.get("provider")):
        return False
    if log.get("creator_id") and request.get("creator_id") and log["creator_id"] != request["creator_id"]:
        return False
    return all(log.get(k) is None or log[k] == request.get(k)
               for k in ("account_id", "reported_cost_usd", "reported_credits"))


def _reported_counters(row: Mapping[str, Any]) -> bool:
    counts = row.get("tokens")
    if not isinstance(counts, Mapping):
        return False
    # A blank old export has all the same zeros as a truly free request.
    return all(type(n) is int and n >= 0 and (n > 0 or not _zero_filled(row))
               for n in (counts.get("input"), counts.get("output")))


_RequestKey = tuple[str, str]
_UsageIndex = dict[_RequestKey, Mapping[str, Any]]


def _response_aliases(indexed: _UsageIndex, *, project: bool = False) -> dict[_RequestKey, _RequestKey]:
    """Retain both source rows on disk so later collisions can revoke a match."""
    groups: dict[str, list[_RequestKey]] = {}
    for key, row in indexed.items():
        if row.get("agent") == "codex" or row.get("usage_conflict"):
            for ref in _response_refs(row):
                groups.setdefault(ref, []).append(key)
    aliases = {}
    for ref, keys in groups.items():
        if len(keys) < 2:
            continue
        log = ("response", ref)
        if len(keys) == 2 and log in keys:
            request = keys[0] if keys[1] == log else keys[1]
            if request[0] == "request" and _codex_pair(indexed[log], indexed[request]):
                aliases[log] = request
                if project:
                    shown = dict(indexed[request])
                    _retain_rate_time(shown, indexed[request], indexed[log])
                    indexed[request] = shown
                continue
        if project:
            tokens = indexed[keys[0]].get("tokens")
            disputed = any(indexed[k].get("tokens") != tokens for k in keys)
            for key in keys:
                conflict = _conflict(indexed[key])
                if disputed:
                    conflict["token_conflict"] = True
                indexed[key] = conflict
    return aliases


def _index_requests(rows: Iterable[Mapping[str, Any]], *, for_storage: bool = False,
                    aliases: dict[_RequestKey, _RequestKey] | None = None
                    ) -> tuple[_UsageIndex, list[Mapping[str, Any]]]:
    """Use the same identity for cache overlap and per-task reconciliation."""
    indexed: _UsageIndex = {}
    anonymous = []
    for row in rows:
        row = _billing_evidence(row)
        rid = _reported_request_id(row)
        ref = row.get("response_ref")
        if rid:
            key = ("request", rid)
        elif isinstance(ref, str) and ref:
            key = ("response", ref)
        elif row.get("time") and (row.get("normalization_version") or row.get("request_id")):
            key = ("legacy" if _legacy_key(row) else "local", _local_key(row))
        else:
            anonymous.append(row)
            continue
        previous = indexed.setdefault(key, row)
        if previous is not row:
            # An overlapping export is not an ordered correction stream.
            # A disagreement must survive cache reopen in either input order.
            indexed[key] = _combine_copies(previous, row)

    # Check weak rows while both original sources are still visible.
    kinds = {kind for kind, _ in indexed}
    if "legacy" in kinds or (not for_storage and {"response", "local"} <= kinds):
        _resolve_local_overlaps(indexed, for_storage=for_storage)
    if not for_storage and "request" in kinds:
        linked = _response_aliases(indexed, project=True)
        if aliases is not None:
            aliases.update(linked)
        for local in linked:
            del indexed[local]
    return indexed, anonymous


def _resolve_local_overlaps(indexed: _UsageIndex, *, for_storage: bool) -> None:
    # Only supersede a matching old timestamp key. An ID-less row from a
    # modern export may be a separate call even if every counter matches.
    overlaps: dict[tuple[str, str], set[str | None]] = {}
    for (kind, _), row in list(indexed.items()):
        if kind not in {"response", "local"}:
            continue
        session = _known_session(row)
        legacy = ("legacy", _local_key(row))
        if (session and legacy in indexed and _same_charge(indexed[legacy], row)
                and _comparable_counts(indexed[legacy], row) == row.get("tokens")):
            del indexed[legacy]
        if not for_storage:
            scope = _local_key(row, include_session=False)
            overlaps.setdefault(("legacy", scope), set()).add(session)
            if kind == "response":
                overlaps.setdefault(("local", scope), set()).add(session)
    # Hide possible overlaps from every consumer, but preserve their original
    # fields for a later refresh. Only two known, different sessions rule out
    # an overlap. Missing identity never confirms that both charges apply.
    if overlaps:
        for key, row in indexed.items():
            if key[0] not in {"legacy", "local"}:
                continue
            sessions = overlaps.get((key[0], _local_key(row, include_session=False)))
            session = _known_session(row)
            if sessions and (None in sessions or not session or session in sessions):
                indexed[key] = _conflict(row)


def _unique_rows(rows: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    indexed, anonymous = _index_requests(rows)
    return [*indexed.values(), *anonymous]


def _can_price_credits(row: Mapping[str, Any]) -> bool:
    """Rate samples require a real answering account and a usable denominator."""
    provider = row.get("provider")
    account = row.get("account_id") or row.get("provider_account")
    if (not isinstance(provider, str) or not provider.strip() or unknown_session_provider(provider)
            or not isinstance(account, str) or not account.strip()):
        return False
    # The runtime reader can present flat in/out fields. CSV rows retain
    # missing counters and the version that distinguishes old padded zeros.
    counts = row.get("tokens") if isinstance(row.get("tokens"), Mapping) else row
    core = {k: counts.get(k, counts.get(alias)) for k, alias in (("input", "in"), ("output", "out"))}
    if not _reported_counters({"tokens": core, "normalization_version": row.get("normalization_version")}):
        return False
    return any(type(n) is int and n > 0 for n in (
        core["input"], core["output"], counts.get("cache_read"), counts.get("cache_write")))


def routing_usage_rows(rows: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Give raw exports and reopened caches the same cost evidence."""
    result = []
    for row in _unique_rows(row for row in rows if isinstance(row, Mapping)):
        if row.get("usage_conflict") or row.get("token_conflict"):
            result.extend(dict(row, served_model=model) for model in sorted(rate_models(row)))
        elif row.get("reported_credits") is not None and not _can_price_credits(row):
            # Keep the source subtotal in reports and the observed load in
            # rate limits. Only the routing view loses this price sample.
            result.append(dict(row, reported_credits=None))
        else:
            result.append(row)
    return result


def merge_into_cache(rows: Iterable[Mapping[str, Any]], *,
                     path: Optional[Path] = None,
                     limit: int = CACHE_LIMIT) -> int:
    """Append unseen requests to the JSONL cache, keeping the newest ``limit``.

    Deduplicate by request or native response identity. Re-reading an overlapping
    window must not double-count spend. A legacy identity upgrade adds no spend.
    """
    added, _ = _refresh_cache(rows, path, limit)
    return added


def _cache_tail(known: _UsageIndex, limit: int) -> Iterable[Mapping[str, Any]]:
    def recency(key: _RequestKey) -> tuple[float, bool]:
        row = known[key]
        # Exports mix UTC and local RFC3339 offsets. For a tie at the cap,
        # prefer the response digest that can still corroborate a later log.
        when = parse_time(row.get("rate_time") or row.get("time"))
        return (when if when is not None else -math.inf, len(known) > limit and bool(row.get("response_ref")))

    ordered = sorted(known, key=recency)
    kept = {key: known[key] for key in ordered[-limit:]}
    if len(kept) < len(known):
        # If trimming splits a confirmed pair, prefer the gateway record.
        # Removing part of an ambiguous group must not certify the rest.
        aliases = {}
        before, _ = _index_requests(known.values(), aliases=aliases)
        for local, request in aliases.items():
            if local in kept and request not in kept:
                del kept[local]
                kept[request] = known[request]
            if request in kept and local not in kept:
                kept[request] = before[request]
        after, _ = _index_requests(kept.values())
        for key in kept:
            if before.get(key, {}).get("usage_conflict") and not after.get(key, {}).get("usage_conflict"):
                kept[key] = before[key]
    return kept.values()


def _refresh_cache(rows: Iterable[Mapping[str, Any]], path: Optional[Path], limit: int) -> tuple[int, _UsageIndex]:
    """Return the reconciled index before trimming the on-disk history."""
    target = Path(path) if path is not None else default_cache_path()
    previous, _ = _index_requests(_cached_rows(target), for_storage=True)
    known, _ = _index_requests(chain(previous.values(), rows), for_storage=True)
    if known == previous:
        return 0, known
    previous_count = len(previous) - len(_response_aliases(previous))
    added = max(0, len(known) - len(_response_aliases(known)) - previous_count)
    ordered = _cache_tail(known, limit)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            for item in ordered:
                stream.write(json.dumps(dict(item), ensure_ascii=False, sort_keys=True) + "\n")
        os.replace(temp_name, target)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    return added, known


def _window_rows(rows: Iterable[Mapping[str, Any]], history: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    # Reconcile against the other windows, but report only identities in this
    # export. Do this before the cache cap can evict a touched request.
    touched, anonymous = _index_requests(rows, for_storage=True)
    aliases = {}
    resolved, _ = _index_requests(chain(history, touched.values()), aliases=aliases)
    keys = dict.fromkeys(aliases.get(key, key) for key in touched)
    return [resolved[k] if k in resolved else _conflict(touched[k]) for k in keys] + anonymous


def read_usage_window(rows: Iterable[Mapping[str, Any]], *,
                      cache_path: Optional[Path] = None) -> list[Mapping[str, Any]]:
    """Read-only counterpart for the cost doctor."""
    return _window_rows(rows, _cached_rows(cache_path or default_cache_path()))


def read_cache(path: Optional[Path] = None) -> list[dict[str, Any]]:
    target = Path(path) if path is not None else default_cache_path()
    return [dict(row) for row in _unique_rows(_cached_rows(target))]


def _cached_rows(target: Path) -> list[dict[str, Any]]:
    if not target.exists():
        return []
    rows: list[dict[str, Any]] = []
    try:
        with target.open("r", encoding="utf-8") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    # Version 1 could not distinguish a name from billing evidence.
                    ver = item.get("normalization_version")
                    if not isinstance(ver, int) or isinstance(ver, bool) or ver < 2:
                        item["billing_class"] = "unknown"
                        item["account_id"] = None
                    rows.append(item)
    except OSError:
        return []
    return rows


def ingest(*, last: str = DEFAULT_LAST, timeout: float = DEFAULT_TIMEOUT,
           cache_path: Optional[Path] = None,
           env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """One read-only refresh: CLI -> normalize -> cache -> aggregate.

    Returns ``{"available": bool, "reason": str|None, "added": int, "rows": int,
    "facts": {...}}``. Unavailable Magpie is a normal outcome, not an error.
    """
    summary, _ = ingest_window(last=last, timeout=timeout, cache_path=cache_path, env=env)
    return summary


def ingest_window(*, last: str = DEFAULT_LAST, timeout: float = DEFAULT_TIMEOUT,
                  cache_path: Optional[Path] = None, env: Mapping[str, str] | None = None
                  ) -> tuple[dict[str, Any], list[Mapping[str, Any]]]:
    """Keep normalized rows internal to the report, outside its JSON summary."""
    exe = magpie_executable(env)
    if exe is None:
        return {"available": False, "reason": "magpie_executable_not_configured",
                "added": 0, "rows": 0, "facts": cost_facts([])}, []
    rows = read_usage(exe, last=last, timeout=timeout)
    if not rows:
        return {"available": False, "reason": "no_usage_rows", "added": 0, "rows": 0,
                "facts": cost_facts([])}, []
    added, merged = _refresh_cache(rows, cache_path, CACHE_LIMIT)
    current = _window_rows(rows, merged.values())
    return {"available": True, "reason": None, "added": added, "rows": len(rows),
            "facts": cost_facts(current), "cache_rows": len(read_cache(cache_path))}, current


def main(argv: Optional[list[str]] = None) -> int:
    """``python -m reverse_agent.platform_v1.magpie_usage_ingest --json``."""
    import argparse
    parser = argparse.ArgumentParser(description="Read Magpie usage (read-only) into the local cache.")
    parser.add_argument("--last", default=DEFAULT_LAST, help="window such as 2h, 90m, 7d")
    parser.add_argument("--json", action="store_true", help="print the normalized aggregate")
    args = parser.parse_args(argv)
    result = ingest(last=args.last)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"available={result['available']} reason={result['reason']} "
              f"rows={result['rows']} added={result['added']}")
        totals = result["facts"]["totals"]
        if totals["requests"] and not totals["unknown_cost"]:
            print(f"cash=${totals['cash_usd']} quota_value=${totals['quota_value_usd']} "
                  f"failed_share={totals['failed_cost_share']}")
        else:
            print(f"cash=UNKNOWN quota_value=UNKNOWN failed_share=UNKNOWN unknown_cost_rows={totals['unknown_cost']}")
        credits = totals["reported_credits_total"]
        print(f"reported_credits={credits if credits is not None else 'UNKNOWN'} "
              f"credit_rows={totals['credit_requests']}/{totals['requests']}")
    return 0 if result["available"] else 1


if __name__ == "__main__":  # pragma: no cover - manual entry point
    raise SystemExit(main())


# --- conservative attribution to task attempts ----------------------------------
#
# A native session can span several attempts. Use its reported identity first.
# Missing identity on either side allows a unique executor/time fallback.
# A different known session is positive evidence against that fallback.

# Magpie's agent names per executor kind. Only verified pairs are listed; an
# executor not listed here simply never matches, instead of guessing.
AGENTS_BY_EXECUTOR: dict[str, frozenset[str]] = {
    "codex": frozenset({"codex"}),
    "claude_code": frozenset({"claude", "claude-desktop"}),
    "opencode": frozenset({"opencode"}),
}

ATTRIBUTION_SLACK_SECONDS = 120.0


def _epoch(value: Any) -> Optional[float]:
    """ISO timestamp -> epoch seconds; ``None`` when unreadable."""
    from datetime import datetime
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def attempts_from_store(store: Any, *, limit: int = 200,
                        accepted_statuses: Optional[set[str]] = None) -> list[dict[str, Any]]:
    """Recent finished tasks, shaped as attribution windows.

    ``accepted`` reuses the ledger's definition of a successful run, so cost per
    accepted change here and in :func:`usage_ledger.task_token_records` agree.
    """
    from .usage_ledger import OK_STATUSES
    statuses = accepted_statuses if accepted_statuses is not None else set(OK_STATUSES)
    rows = store._conn.execute(
        "SELECT id, status, executor_kind, orchestration_mode, created_at, updated_at "
        "FROM tasks WHERE binding_ref <> '' ORDER BY rowid DESC LIMIT ?", (limit,)).fetchall()
    sessions = _agent_sessions(store, [row["id"] for row in rows])
    attempts = []
    for row in rows:
        started, finished = _epoch(row["created_at"]), _epoch(row["updated_at"])
        if started is None:
            continue
        attempts.append({
            "task_id": row["id"],
            "executor_kind": row["executor_kind"],
            "mode": row["orchestration_mode"] or "single",
            "started_at": started,
            "finished_at": finished if finished is not None and finished >= started else started,
            "accepted": row["status"] in statuses,
            "status": row["status"],
            "agent_session_id": sessions.get(row["id"]),
        })
    return attempts


def _agent_sessions(store: Any, task_ids: list[str]) -> dict[str, str]:
    """The agent session id each attempt reported, when the executor exposes one.

    Prefers ``EXECUTOR_COMPLETED.metadata.agent_session_id`` and falls back to
    ``EXECUTOR_RUNNING`` (e.g. ``Native session started`` / ``Native session resumed``)
    so failed, timed-out or interrupted attempts still correlate by session id.
    Absent for executors that do not publish one; those attempts stay on the
    time-window fallback instead of being excluded.
    """
    if not task_ids:
        return {}
    import json
    marks = ",".join("?" * len(task_ids))
    found: dict[str, str] = {}
    rows = store._conn.execute(
        f"SELECT task_id, type, metadata FROM task_events "
        f"WHERE type IN ('EXECUTOR_COMPLETED', 'EXECUTOR_RUNNING') AND task_id IN ({marks}) "
        f"ORDER BY CASE WHEN type = 'EXECUTOR_COMPLETED' THEN 0 ELSE 1 END, seq DESC",
        tuple(task_ids),
    ).fetchall()
    for row in rows:
        task_id = row["task_id"]
        if task_id in found:
            continue
        try:
            metadata = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(metadata, dict):
            session = metadata.get("agent_session_id")
            if isinstance(session, str) and session:
                found[task_id] = session
    return found


def correlate_usage(rows: Iterable[Mapping[str, Any]],
                    attempts: Iterable[Mapping[str, Any]], *,
                    slack_seconds: float = ATTRIBUTION_SLACK_SECONDS,
                    coverage_window: Optional[tuple[float, float]] = None,
                    agents_by_executor: Optional[Mapping[str, Iterable[str]]] = None) -> dict[str, Any]:
    """Attribute each request to at most one attempt, or say why it could not be.

    Returns ``{"attempts": {task_id: {...}}, "unattributed": [...],
    "ambiguous": [...], "summary": {...}}``. A shared session needs one
    matching time window. Without an exact session match, executor and time
    must identify one candidate and neither identity may contradict the other.
    """
    # A row's timestamp range does not prove export completeness. Only an
    # independently verified, untruncated export interval can supply coverage.
    rows = _unique_rows(rows)
    mapping = {key: {str(a) for a in value} for key, value in
               (agents_by_executor or AGENTS_BY_EXECUTOR).items()}
    windows = []
    for attempt in attempts:
        windows.append({
            "task_id": attempt["task_id"],
            "agents": mapping.get(str(attempt.get("executor_kind")), set()),
            "start": float(attempt["started_at"]) - slack_seconds,
            "end": float(attempt["finished_at"]) + slack_seconds,
            "mode": attempt.get("mode") or "single",
            "accepted": bool(attempt.get("accepted")),
            "status": attempt.get("status"),
            "agent_session_id": attempt.get("agent_session_id"),
            "rows": [],
            "coverage_complete": bool(coverage_window is not None
                and coverage_window[0] <= float(attempt["started_at"])
                and coverage_window[1] >= float(attempt["finished_at"])),
        })
    by_task = {window["task_id"]: window for window in windows}
    unattributed: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    by_session: dict[str, list[dict[str, Any]]] = {}
    for window in windows:
        if window.get("agent_session_id"):
            by_session.setdefault(window["agent_session_id"], []).append(window)
    for row in rows:
        if row.get("usage_conflict"):
            unattributed.append({"request_id": _reported_request_id(row), "reason": "conflicting_usage"})
            continue
        at = _epoch(row.get("time"))
        session = str(row.get("session") or "").strip()
        exact = by_session.get(session, []) if session else []
        if len(exact) > 1:
            # Native resume reuses the same agent_session_id across sequential attempts.
            # Disambiguate by each attempt's time window before marking ambiguous.
            timed = ([window for window in exact if at >= window["start"] and at <= window["end"]]
                     if at is not None else [])
            if len(timed) == 1:
                timed[0]["rows"].append(row)
                continue
            ambiguous.append({"request_id": row.get("request_id"),
                              "candidates": [window["task_id"] for window in (timed or exact)]})
            continue
        if exact:
            exact[0]["rows"].append(row)
            continue
        agent = str(row.get("agent") or "").strip().lower()
        if at is None or not agent:
            unattributed.append({"request_id": row.get("request_id"), "reason": "no_time_or_agent"})
            continue
        matches = [window for window in windows
                   if at >= window["start"] and at <= window["end"] and agent in window["agents"]]
        if not matches:
            unattributed.append({"request_id": row.get("request_id"), "reason": "no_matching_attempt"})
            continue
        if len(matches) > 1:
            ambiguous.append({"request_id": row.get("request_id"),
                              "candidates": [window["task_id"] for window in matches]})
            continue
        # Direct work and independent review can use the same CLI concurrently.
        # An equal session would already have matched in by_session above.
        if session and matches[0]["agent_session_id"]:
            unattributed.append({"request_id": row.get("request_id"), "reason": "session_mismatch"})
            continue
        matches[0]["rows"].append(row)

    for window in windows:
        windows_rows = window.pop("rows")
        cash = quota = 0.0
        unknown = 0
        request_ids: list[str] = []
        for row in windows_rows:
            if rid := _reported_request_id(row):
                request_ids.append(rid)
            basis = cost_basis_values(row)
            if basis["cash_cost_usd"] is None or basis["quota_opportunity_units"] is None:
                unknown += 1
                continue
            cash = _add_usd(cash, basis["cash_cost_usd"])
            quota = _add_usd(quota, basis["quota_opportunity_units"])
        window.update({
            "requests": len(windows_rows),
            "nonzero_request_tokens": any(rate_pressure_tokens(row) > 0 for row in windows_rows),
            "recorded_request_tokens": all(_reported_counters(row) for row in windows_rows),
            "unknown_cost_requests": unknown,
            "cash_cost_usd": cash,
            "quota_opportunity_units": quota,
            **_credit_summary(windows_rows),
            # A response reference or the legacy time:model key is local
            # evidence and cannot replace a reported request identity.
            "credit_identity_matched": bool(windows_rows and window["agent_session_id"]) and all(
                row.get("session") == window["agent_session_id"] and row.get("account_id")
                and row.get("provider") and not unknown_session_provider(row["provider"])
                and row.get("billing_class") in ("subscription", "payg")
                and _reported_request_id(row)
                for row in windows_rows),
            "spend_total": _add_usd(cash, quota),
            "request_ids": sorted(request_ids),
            "response_refs": sorted(row["response_ref"] for row in windows_rows
                                    if isinstance(row.get("response_ref"), str) and row["response_ref"]),
        })
    attributed = sum(window["requests"] for window in windows)
    row_times = [_epoch(row.get("time")) for row in rows]
    row_times = [value for value in row_times if value is not None]
    usage_window = [min(row_times), max(row_times)] if row_times else None
    overlapping = [window for window in windows
                   if usage_window and window["end"] >= usage_window[0]
                   and window["start"] <= usage_window[1]]
    return {
        "attempts": {task_id: window for task_id, window in by_task.items()},
        "unattributed": unattributed,
        "ambiguous": ambiguous,
        "summary": {
            "coverage_complete": bool(windows) and all(w["coverage_complete"] for w in windows),
            "requests": attributed + len(unattributed) + len(ambiguous),
            "attributed": attributed,
            "unattributed": len(unattributed),
            "session_mismatches": sum(r["reason"] == "session_mismatch" for r in unattributed),
            "ambiguous": len(ambiguous),
            # 0 attributed with 0 overlapping attempts means the two datasets do
            # not cover the same period — a data fact, not a matching failure.
            "exact_attempts": sum(1 for window in windows if window.get("agent_session_id")),
            "overlap_attempts": len(overlapping),
            # No usage rows means no overlap at all — not "partial". Reporting
            # partial here used to make an empty dataset look mildly usable.
            "overlap": ("none" if not usage_window or not windows or not overlapping
                        else "full" if len(overlapping) == len(windows) else "partial"),
            "usage_window": usage_window,
            "ambiguity_rate": round(
                (len(ambiguous) / (attributed + len(ambiguous))), 4)
            if attributed + len(ambiguous) else None,
        },
    }


def economics_runs(correlated: Mapping[str, Any], *, strict: bool = True) -> list[dict[str, Any]]:
    """Shape attributed attempts as ``all_in_economics`` input rows.

    ``strict`` (the default, and the only setting fit for decisions) turns an
    incomplete attempt into ``None`` — unknown, not zero. An attempt whose
    requests could not all be matched may have spent money that simply is not
    visible here; pricing that at ``0.0`` would report "free" for work that
    certainly cost something. Pass ``strict=False`` only for a labelled lower
    bound in a dashboard, never to decide between strategies.
    """
    runs = []
    for task_id, window in sorted(correlated.get("attempts", {}).items()):
        complete = (bool(window.get("requests")) and not window.get("unknown_cost_requests")
                    and bool(window.get("coverage_complete"))
                    and not correlated.get("ambiguous") and not correlated.get("unattributed"))
        cash = window.get("cash_cost_usd", 0.0)
        quota = window.get("quota_opportunity_units", 0.0)
        if strict and not complete:
            cash = quota = None
        runs.append({
            "mode": window.get("mode") or "single",
            "accepted": bool(window.get("accepted")),
            "task_count": 1,
            "tokens": {},
            "wall_seconds": None,
            "size_band": "unbanded",
            "task_id": task_id,
            "cash_cost_usd": cash,
            "quota_opportunity_units": quota,
            "cost_complete": complete,
        })
    return runs


def reconcile_task_settlements(
    store: Any,
    magpie_rows: Iterable[Mapping[str, Any]],
    *,
    limit: int = 200,
    coverage_window: Optional[tuple[float, float]] = None,
) -> dict[str, Any]:
    """Reconcile task token ledgers with deduplicated Magpie usage across all cost bases.

    Pure and idempotent: repeated request or response identities are deduplicated before
    attribution, ambiguous/unattributed rows remain explicitly separate (never
    split artificially), and each task carries an ``inputs_digest`` plus distinct
    cost dimensions (``confirmed_zero``, ``payg_cash_usd``, ``subscription_quota_usd``,
    ``credit_debit``, ``list_price_estimate_usd``).
    """
    from .usage_ledger import task_token_records
    from ..model_access import pricing

    attempts = attempts_from_store(store, limit=limit)
    correlated = correlate_usage(magpie_rows, attempts, coverage_window=coverage_window)
    ledger_by_task = {row["task_id"]: row for row in task_token_records(store, limit=limit)}

    settlements: dict[str, dict[str, Any]] = {}
    for task_id, entry in sorted(correlated["attempts"].items()):
        ledger = ledger_by_task.get(task_id)
        tokens = ledger.get("tokens") if ledger else None
        obs_rows = store._conn.execute(
            "SELECT model_id, source_kind, input_units, output_units, reasoning_units, "
            "cache_read_units, cache_write_units FROM task_usage_observations "
            "WHERE task_id=? AND (status='OBSERVED' OR (status='PARTIAL' AND source_kind='native_summary')) "
            "AND input_units IS NOT NULL AND output_units IS NOT NULL ORDER BY rowid",
            (task_id,),
        ).fetchall()
        list_est = None
        if obs_rows:
            total_usd = 0.0
            all_priced = True
            for obs in obs_rows:
                model_name = obs["model_id"] or ""
                extra_reason = 0 if obs["source_kind"] == "native_summary" else int(obs["reasoning_units"] or 0)
                eq = pricing.equivalent_cost(model_name, {
                    "input": int(obs["input_units"]),
                    "cache_read": int(obs["cache_read_units"] or 0),
                    "cache_write": int(obs["cache_write_units"] or 0),
                    "output": int(obs["output_units"]) + extra_reason,
                }) if model_name else {}
                usd = eq.get("usd") if isinstance(eq, Mapping) else None
                if usd is None:
                    all_priced = False
                    break
                total_usd += float(usd)
            if all_priced:
                list_est = round(total_usd, 6)
        elif ledger and tokens and tokens.get("input") is not None and tokens.get("output") is not None:
            models = [m for m in (ledger.get("models") or ()) if isinstance(m, str) and m]
            if len(models) == 1:
                eq = pricing.equivalent_cost(models[0], {
                    "input": tokens["input"],
                    "cache_read": tokens.get("cache_read") or 0,
                    "cache_write": tokens.get("cache_write") or 0,
                    "output": tokens["output"],
                })
                usd = eq.get("usd") if isinstance(eq, Mapping) else None
                if usd is not None:
                    list_est = round(float(usd), 6)

        reqs = entry["requests"]
        unknown_reqs = entry["unknown_cost_requests"]
        cash = entry["cash_cost_usd"] if reqs and unknown_reqs == 0 else None
        quota = entry["quota_opportunity_units"] if reqs and unknown_reqs == 0 else None
        zero_tokens = bool(tokens and all(tokens.get(k) == 0 for k in
                                          ("input", "cache_read", "cache_write", "output")))
        covered = bool(entry.get("coverage_complete") and reqs and entry["recorded_request_tokens"]
                       and not (zero_tokens and entry["nonzero_request_tokens"])
                       and not correlated["ambiguous"] and not correlated["unattributed"])
        credits_debit = entry["reported_credits_total"] if covered and entry["credit_identity_matched"] else None
        confirmed_zero = zero_tokens and cash == 0.0 and quota == 0.0 and credits_debit == 0.0
        if credits_debit is not None and credits_debit > 0:
            cost_basis = "credit_debit"
        elif cash is not None and cash > 0:
            cost_basis = "payg_cash"
        elif quota is not None and quota > 0:
            cost_basis = "subscription_quota"
        elif confirmed_zero:
            cost_basis = "confirmed_zero"
        elif list_est is not None:
            cost_basis = "list_price_estimate"
        else:
            cost_basis = "unknown"

        digest_payload = json.dumps({
            "task_id": task_id,
            "request_ids": entry.get("request_ids", []),
            **({"response_refs": entry["response_refs"]} if entry.get("response_refs") else {}),
            "tokens": tokens,
            "cost_basis": cost_basis,
        }, sort_keys=True, ensure_ascii=True)
        settlements[task_id] = {
            "task_id": task_id,
            "inputs_digest": hashlib.sha256(digest_payload.encode("utf-8")).hexdigest(),
            "requests": reqs,
            "unknown_cost_requests": unknown_reqs,
            "confirmed_zero": confirmed_zero,
            "payg_cash_usd": cash if (cash is not None and cash > 0) else (0.0 if confirmed_zero else None),
            "subscription_quota_usd": quota if (quota is not None and quota > 0) else None,
            "credit_debit": credits_debit,
            "reported_credits_subtotal": entry["reported_credits_subtotal"],
            "credit_requests": entry["credit_requests"],
            "list_price_estimate_usd": list_est,
            "cost_basis": cost_basis,
            "attribution_complete": covered and unknown_reqs == 0,
            "tokens": tokens,
        }
    return {
        "tasks": settlements,
        "unattributed": correlated["unattributed"],
        "ambiguous": correlated["ambiguous"],
        "summary": correlated["summary"],
    }
