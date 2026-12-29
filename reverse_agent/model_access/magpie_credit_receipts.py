"""Bounded evidence of Magpie's vendor-reported plan-credit values.

This is a projection of the existing positively correlated usage read, not
a separate meter, provider balance observation or settlement. A request can
be reported by multiple overlapping identity queries; disagreements never
select one convenient credit amount. Account and request handles are exact
hashes: no raw email, session ID, header, or provider credential is retained.
"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Iterable, Mapping

from .magpie_usage import reported_credit_amount, unknown_session_provider


def _ref(*parts: str) -> str:
    return hashlib.sha256(json.dumps(list(parts), ensure_ascii=True,
                                     separators=(",", ":")).encode()).hexdigest()


def _identity(value: Any) -> str | None:
    if not isinstance(value, str) or not 0 < len(value) <= 256:
        return None
    if not all(ch.isprintable() for ch in value):
        return None
    return value


def _exact_identity(row: Mapping[str, Any], name: str) -> str | None:
    # These values were captured by parse_usage_request before truncation and
    # passed through the same page-wide secret scrub. Legacy normalized rows
    # without the explicit credit identity are not proof of an exact ID.
    identity = row.get("reported_credit_identity")
    exact = (identity.get(name) if isinstance(identity, Mapping) else None)
    return _identity(exact) if exact == row.get(name) else None


def _moment(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _facts(row: Mapping[str, Any]) -> tuple[Any, ...]:
    provider = _exact_identity(row, "provider")
    return (
        None if unknown_session_provider(provider) else provider,
        _exact_identity(row, "provider_account"),
        _moment(row.get("t_epoch")),
        reported_credit_amount(row.get("reported_credits")),
        _identity(row.get("source")),
        _identity(row.get("served") or row.get("model")),
        _identity(row.get("session")),
    )


def build_credit_receipt(
    correlated: Mapping[str, Any], rows: Iterable[Mapping[str, Any]], *,
    execution_id: str, request_ids: Iterable[str],
) -> dict[str, Any] | None:
    """Freeze only the already-bounded terminal-request projection.

    Session matching is documented separately from direct request identity:
    a native thread can span tasks, so this cannot prove the full cost of an
    execution. The ledger's coverage cap, excluded attempts, or missing
    account/credits must not look like complete accounting.
    """
    requests = correlated.get("requests") or ()
    if not any("reported_credits" in row for row in requests):
        return None  # compatibility with old pre-credit normalized inputs
    seen: dict[str, tuple[Any, ...]] = {}
    conflicts: set[str] = set()
    ambiguous_projections: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping) or row.get("handed_on") is True:
            continue
        projected_rid = _identity(row.get("rid"))
        if projected_rid is None:
            continue
        # The old correlator groups by its bounded RID. A long RID can collide
        # with another long RID or with a valid bounded RID. Even when the
        # chosen representative has an exact RID, do not assign credits from
        # that ambiguous group; do not repair token/USD correlation here.
        rid = _exact_identity(row, "rid")
        if rid is None:
            ambiguous_projections.add(projected_rid)
            continue
        facts = _facts(row)
        if seen.setdefault(rid, facts) != facts:
            conflicts.add(rid)
    direct_ids = set(request_ids)
    receipts = []
    for row in requests:
        projected_rid = _identity(row.get("rid"))
        rid = _exact_identity(row, "rid")
        provider, account, moment, credits, origin, model, session = _facts(row)
        reason = None
        if projected_rid in ambiguous_projections:
            reason = "ambiguous_legacy_request_projection"
            rid = None
            provider = account = moment = origin = model = session = None
        elif rid is None:
            reason = "missing_request_identity"
        elif rid in conflicts:
            reason = "conflicting_request_evidence"
            provider = account = moment = origin = model = session = None
        elif provider is None or account is None:
            reason = "missing_account_identity"
        elif moment is None:
            reason = "missing_observation_time"
        elif credits is None:
            reason = "credits_not_reported"
        # A source amount can be retained even when the account is missing,
        # but its identity stays UNKNOWN and it can never be used to assign
        # consumption to an account. Missing or conflicting RID evidence is
        # not even a deduplicated source amount.
        if reason in {"missing_request_identity", "conflicting_request_evidence",
                      "ambiguous_legacy_request_projection"}:
            credits = None
        identity_known = bool(rid and provider and account and moment is not None)
        receipts.append({
            "request_ref": _ref(rid) if rid is not None else None,
            "account_ref": _ref(provider, account) if provider and account else None,
            # Keep the true source-account reference, but not its raw identity
            # or any other arbitrary upstream text in persisted evidence.
            "provider_ref": _ref(provider) if provider else None,
            "observed_at_epoch": moment,
            "record_source_ref": _ref(origin) if origin else None,
            "session_ref": _ref(session) if session else None,
            "model_ref": _ref(model) if model else None,
            "reported_credits": credits,
            "credit_status": "REPORTED" if credits is not None else "UNKNOWN",
            "identity_status": "KNOWN" if identity_known else "UNKNOWN",
            "reason": reason,
            "match": "request_id" if rid in direct_ids else "session_only",
        })
    # The evidence identity is independent of which overlapping query
    # returned a request first.
    receipts.sort(key=lambda row: json.dumps(row, sort_keys=True, ensure_ascii=True))
    excluded = correlated.get("excluded_handed_on", 0)
    truncated = bool(correlated.get("requests_truncated"))
    return {
        "execution_id": execution_id,
        "source": "magpie_gateway",
        "endpoint": "/v1/magpie/usage/requests",
        "unit": "provider_plan_credits",
        "official_debit": None,
        "task_call_coverage": "UNKNOWN",
        "requests_truncated": truncated,
        "correlated_terminal_request_count": correlated.get("request_count"),
        "excluded_handed_on": excluded,
        # This is scoped to retained receipts, never the provider's full
        # execution bill. A session-only match does not certify attribution.
        "retained_receipts_directly_matched": (
            bool(receipts) and not truncated and not excluded
            and all(r["match"] == "request_id" and r["identity_status"] == "KNOWN"
                    for r in receipts)
        ),
        "receipts": receipts,
    }
