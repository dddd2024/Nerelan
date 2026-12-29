"""Host wiring for real resource settlement (#1531).

Reuses the existing positive-identity Magpie usage reader
(:mod:`reverse_agent.model_access.magpie_usage`) and interval credit settlement
(:mod:`reverse_agent.model_access.magpie_settlement`) rather than duplicating
gateway clients or inventing heuristic time-window spend splits.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
from contextlib import contextmanager
from decimal import Decimal
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..model_access.magpie import magpie_enabled
from ..model_access.magpie_credit_receipts import build_credit_receipt
from ..model_access.magpie_settlement import reconcile_account_interval
from ..model_access.magpie_usage import correlate_task_usage, fetch_usage_requests, unknown_session_provider

_logger = logging.getLogger(__name__)
_MAX_IDENTITY_QUERIES = 16

# Pre-dispatch refusals / setup blocks where no executor ever ran a model call.
PRE_DISPATCH_ZERO_CLASSES = frozenset({
    "pre_validation_failed",
    "review_not_independent",
    "no_runnable_model",
    "pinned_model_unavailable",
    "no_willing_model",
    "policy_denied",
    "executor_unavailable",
    "review_transport_unsupported",
})


def is_confirmed_pre_dispatch_zero(conn: Any, task_id: str, task_row: Mapping[str, Any]) -> bool:
    """True only when failure occurred before any executor run was started.

    Requires BOTH an explicit pre-dispatch classification (or pre-worktree
    preparation block) AND zero ``EXECUTOR_RUNNING``/``EXECUTOR_COMPLETED``
    events so genuine mid-run crashes never collapse to ``$0``.
    """
    classification = str(task_row["failure_classification"] or "").strip()
    detail = str(task_row["failure_detail"] or "").strip() if "failure_detail" in task_row.keys() else ""
    eligible_failure = classification in PRE_DISPATCH_ZERO_CLASSES or (
        classification == "blocked" and detail.startswith("worktree_preparation_failed:")
    )
    if not eligible_failure:
        return False
    executed = conn.execute(
        "SELECT 1 FROM task_events WHERE task_id = ? "
        "AND type IN ('EXECUTOR_RUNNING', 'EXECUTOR_COMPLETED') LIMIT 1",
        (task_id,),
    ).fetchone()
    return executed is None


def _identity_events(
    store: Any, task_id: str | None = None,
) -> Iterable[tuple[str, str, tuple[str, ...], str, str]]:
    query = (
        "SELECT task_id, metadata FROM task_events WHERE type IN "
        "('EXECUTOR_COMPLETED', 'EXECUTOR_FINISHED', 'EXECUTOR_RUNNING', "
        "'STREAM_ABORT_CONFIRMED', 'STREAM_ABORT_UNKNOWN')"
    )
    if task_id is None:
        # Do not materialize the full stream of unrelated progress messages.
        rows = store._conn.execute(
            query + " AND CASE WHEN json_valid(metadata) THEN COALESCE("
            "json_type(metadata,'$.agent_session_id'), json_type(metadata,'$.request_ids'), "
            "json_type(metadata,'$.rids'), json_type(metadata,'$.request_id'), "
            "json_type(metadata,'$.rid')) IS NOT NULL ELSE 1 END")
    else:
        rows = store._conn.execute(query + " AND task_id = ? ORDER BY seq", (task_id,))
    for row in rows:
        try:
            meta = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(meta, Mapping):
            continue
        session = meta.get("agent_session_id")
        session = session.strip() if isinstance(session, str) else ""
        keys = []
        for name in ("request_ids", "rids"):
            if isinstance(meta.get(name), list):
                keys.extend(meta[name])
        keys.extend((meta.get("request_id"), meta.get("rid")))
        rids = tuple(k.strip() for k in keys if isinstance(k, str) and k.strip())
        if session or rids:
            yield (row["task_id"], session, rids, str(meta.get("role") or ""),
                   str(meta.get("execution_id") or ""))


def task_positive_identities(store: Any, task_id: str) -> tuple[list[str], list[str]]:
    """Keep queries in event order, including attempts that never completed."""
    sessions, rids = {}, {}
    for _, session, requests, _, _ in _identity_events(store, task_id):
        if session:
            sessions[session] = None
        rids.update(dict.fromkeys(requests))
    return list(sessions), list(rids)


def gateway_receipt_roles(
    store: Any, gateway: Any, local: Sequence[Any], *, require_unique_role_sessions: bool = False,
    require_subtotal_proof: bool = False,
) -> set[str]:
    """Identify roles in one task aggregate from its existing bound request receipts.

    Absence of a match does not establish that observations are independent.
    Use these identities only to avoid overlap, never to certify a provider debit.
    The incomplete-local fallback additionally requires every known session
    to have retained requests and exactly one known session per proven role.
    """
    from ..model_access.magpie_credit_receipts import _ref

    tid, execution = gateway["task_id"], gateway["execution_id"]
    evidence = store._conn.execute(
        "SELECT e.detail, e.raw_json_digest, e.value, t.orchestration_mode, t.executor_kind "
        "FROM task_evidence e JOIN tasks t ON e.task_id=t.id AND e.label=t.execution_id "
        "WHERE e.task_id=? AND e.label=? AND e.category='MagpieReportedCredits' AND e.status='BOUND'",
        (tid, execution)).fetchall()
    if len(evidence) != 1:
        return set()
    entry, = evidence
    detail = entry["detail"]
    if not isinstance(detail, str) or entry["value"] != entry["raw_json_digest"]:
        return set()
    if hashlib.sha256(detail.encode()).hexdigest() != entry["value"]:
        return set()
    try:
        doc = json.loads(detail)
    except ValueError:
        return set()
    if (not isinstance(doc, dict) or doc.get("source") != "magpie_gateway" or doc.get("execution_id") != execution
            or doc.get("usage_observation_id") != gateway["id"]
            or doc.get("retained_receipts_directly_matched") is not True
            or doc.get("requests_truncated") is not False or doc.get("excluded_handed_on") != 0):
        return set()
    receipts = doc.get("receipts")
    if not isinstance(receipts, list) or not receipts or len(receipts) != doc.get("correlated_terminal_request_count"):
        return set()

    direct: set[str] = set()
    origins: dict[str, str] = {}
    links: dict[str, str] = {}
    execution_links: set[str] = set()
    sessions: dict[str, str] = {}
    known_sessions: set[str] = set()
    for _, session, ids, role, event_execution in _identity_events(store, tid):
        if event_execution and event_execution != execution:
            return set()
        if not role and entry["orchestration_mode"] == "single" and entry["executor_kind"] in {"codex", "claude_code"}:
            role = "executor"  # Native CLI completion events are executor-only.
        if session:
            known_sessions.add(_ref(session))
        if session and role and sessions.setdefault(_ref(session), role) != role:
            return set()  # Another role also claims this session, even without a request ID.
        for rid in ids:
            ref = _ref(rid)
            direct.add(ref)
            if session and origins.setdefault(ref, _ref(session)) != _ref(session):
                return set()  # An unlabelled completion can still contradict a labelled event.
            if role and session:
                links[ref] = role  # Both the session and its role must be unique.
                if event_execution == execution:
                    execution_links.add(ref)
            elif role:
                return set()
    roles = set()
    seen = set()
    receipt_sessions: set[str] = set()
    for receipt in receipts:
        if not isinstance(receipt, dict) or receipt.get("match") != "request_id":
            return set()
        ref = receipt.get("request_ref")
        if not isinstance(ref, str) or ref in seen or ref not in links:
            return set()
        if origins[ref] != receipt.get("session_ref"):
            return set()
        seen.add(ref)
        receipt_sessions.add(origins[ref])
        roles.add(links[ref])
    if roles == {"executor"} and entry["orchestration_mode"] != "single":
        return set()
    strict = require_unique_role_sessions or require_subtotal_proof
    if strict and (
        known_sessions != receipt_sessions or len(sessions) != len(roles)
    ):
        # A team's locally known session with no retained request, or
        # several sessions for one role, leaves the role subtotal ambiguous.
        return set()
    covered_refs = seen | sessions.keys()
    if direct != seen or any(r["role"] not in roles and _ref(r["source_id"]) in covered_refs for r in local):
        return set()
    if require_subtotal_proof:
        from collections import Counter

        # Compare distinct terminal requests, not repeated event/query counts.
        # A missing role cannot explain another role's surplus. Cleanup
        # markers describe the process, never an additional model request.
        readings = [r for r in local if r["source_kind"] != "cleanup_unconfirmed"]
        recorded = Counter(r["role"] for r in readings)
        bound = Counter(links[ref] for ref in seen)
        if (entry["executor_kind"] != "opencode" or entry["orchestration_mode"] != "sequential_team"
                or execution_links != seen or not recorded or not recorded <= bound
                or (recorded == bound and all(r["status"] == "OBSERVED" for r in readings))):
            return set()
    if strict:
        # Step/message collapse and a claim-filtered view can both hide a
        # different epoch. Do not bridge a boundary when filling a subtotal.
        scopes = store._conn.execute(
            "SELECT DISTINCT window_id, claim_epoch FROM task_usage_observations "
            "WHERE task_id=? AND execution_id=? LIMIT 2", (tid, execution)).fetchall()
        if len(scopes) != 1:
            return set()
    return roles


_Owners = dict[str, set[str]]


@contextmanager
def _settlement_snapshot(store: Any):
    """Serialize this connection and keep a single SQLite view across other writers."""
    with store._lock:
        store._conn.execute("SAVEPOINT magpie_usage_receipt")
        try:
            yield
            store._conn.execute("RELEASE magpie_usage_receipt")
        except BaseException:
            store._conn.execute("ROLLBACK TO magpie_usage_receipt")
            store._conn.execute("RELEASE magpie_usage_receipt")
            raise


def _identity_owners(store: Any, rows: Sequence[Mapping[str, Any]]) -> tuple[_Owners, _Owners, _Owners]:
    """Only index identities in this read. A resumed thread can span tasks and windows."""
    from ..model_access.magpie_credit_receipts import _ref

    def wanted(key: str) -> _Owners:
        return {v: set() for row in rows if isinstance(row, Mapping)
                and isinstance(v := row.get(key), str) and v}

    sessions, requests = wanted("session"), wanted("rid")
    retained: _Owners = {}
    if not sessions and not requests:
        return sessions, requests, retained
    for tid, session, rids, _, _ in _identity_events(store):
        if session in sessions:
            sessions[session].add(tid)
        for rid in rids:
            if rid in requests:
                requests[rid].add(tid)

    # An earlier settlement can predate the resume event. Its immutable
    # request reference can rule out a second claim, never grant a new one.
    refs = {_ref(rid): rid for rid in requests}
    for entry in store._conn.execute(
        "SELECT e.task_id, json_extract(r.value, '$.request_ref') AS ref "
        "FROM task_evidence e, json_each(CASE WHEN json_valid(e.detail) THEN e.detail END, '$.receipts') r "
        "WHERE e.category = 'MagpieReportedCredits' AND r.type = 'object'"
    ):
        rid = refs.get(entry["ref"])
        if rid:
            retained.setdefault(rid, set()).add(entry["task_id"])
    return sessions, requests, retained


def _exclusive_sessions(task_id: str, sessions: Sequence[str], rids: Sequence[str],
                        rows: Sequence[Mapping[str, Any]], owners: tuple[_Owners, _Owners, _Owners]
                        ) -> list[str] | None:
    """Allow a shared session only through independently bound request IDs.

    An unassigned peer could be part of this attempt. Returning an apparent
    partial match would supersede the local subtotal for the whole execution.
    """
    by_session, by_rid, retained = owners
    shared = {s for s in sessions if len(by_session.get(s, ())) > 1}
    for row in rows:
        if not isinstance(row, Mapping) or row.get("handed_on") is True:
            continue
        session, rid = row.get("session"), row.get("rid")
        if session not in sessions and rid not in rids:
            continue
        direct = by_rid.get(rid, set()) if isinstance(rid, str) else set()
        participants = by_session.get(session, set()) if isinstance(session, str) else set()
        if len(direct) > 1 or (direct and participants and not direct <= participants):
            return None
        if len(participants) > 1:
            exact = row.get("reported_credit_identity")
            if not direct or (isinstance(exact, Mapping) and exact.get("rid") != rid):
                return None
            if task_id not in direct:
                continue  # Belongs to another attempt on this thread.
        if isinstance(rid, str) and retained.get(rid, set()) - {task_id}:
            return None
    return [s for s in sessions if s not in shared]


def _accepts_query(fetcher: Callable[..., Mapping[str, Any]]) -> bool:
    """Check keyword support (including **kwargs) without probing the gateway."""
    try:
        inspect.signature(fetcher).bind_partial(query="")
    except (TypeError, ValueError):
        return False
    return True


def _query_settlement_projection(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """Compare only normalized values used to attribute or persist a request."""
    cost = row.get("cost_usd")
    return (
        row.get("t_epoch") is not None,
        row.get("handed_on") is True,
        unknown_session_provider(row.get("provider")),
        row.get("provider_account") or "unknown",
        row.get("served") or row.get("model") or "unknown",
        *(row.get(field) for field in ("input", "output", "reasoning", "cache_read", "cache_write")),
        cost if row.get("priced") is True and isinstance(cost, (int, float)) else None,
    )


def _conflicting_query_receipts(
    rows: Sequence[Mapping[str, Any]], sessions: Sequence[str], rids: Sequence[str]
) -> bool:
    """Reject disagreements only for a RID with a potentially attributable copy."""
    wanted_sessions, wanted_rids = set(sessions), set(rids)
    first_by_rid: dict[str, Mapping[str, Any]] = {}
    attributable: set[str] = set()
    disputed: set[str] = set()
    for row in rows:
        rid = row["rid"]  # Checked before comparing multi-query results.
        session = row.get("session")
        if (
            row.get("handed_on") is not True and row.get("t_epoch") is not None
            and (rid in wanted_rids or (isinstance(session, str) and session in wanted_sessions))
        ):
            attributable.add(rid)
        first = first_by_rid.setdefault(rid, row)
        if rid not in disputed and first is not row:
            first_session = first.get("session")
            known_session = first_session if session is None else session
            direct_enrichment = (
                rid in wanted_rids and (first_session is None or session is None)
                and isinstance(known_session, str) and bool(known_session)
            )
            if (
                (first_session != session and not direct_enrichment)
                or _query_settlement_projection(first) != _query_settlement_projection(row)
            ):
                disputed.add(rid)
            elif direct_enrichment and first_session is None:
                # Remember the known session so later copies cannot contradict it.
                first_by_rid[rid] = row
        if rid in attributable and rid in disputed:
            return True
    return False


def reconcile_task_usage_from_magpie(
    store: Any,
    task: Any,
    *,
    env: Mapping[str, str] | None = None,
    magpie_url: str | None = None,
    usage_rows: Iterable[Mapping[str, Any]] | None = None,
    usage_fetcher: Callable[..., Mapping[str, Any]] | None = None,
    complete: bool = True,
) -> dict[str, Any]:
    """Backfill/reconcile missing, incomplete, or unpriced task usage via Magpie.

    Zero network calls when ``REVERSE_AGENT_MAGPIE`` is not ``1`` (unless test
    inputs ``usage_rows`` or ``usage_fetcher`` are supplied directly).
    Never sums Magpie rows with local observations for the same execution, and
    never emits a superseding ``magpie_measured`` observation when gateway usage
    coverage is incomplete (``complete is not True``).
    """
    active_env = env if env is not None else os.environ
    task_id = str(getattr(task, "id", "") or "")
    if not task_id:
        return {"status": "skipped", "reason": "missing_task_id"}
    if usage_rows is None and usage_fetcher is None and not magpie_enabled(active_env):
        return {"status": "skipped", "reason": "magpie_disabled"}

    local_rows = store._conn.execute(
        "SELECT id, execution_id, role, model_id, provider_id, source_kind, status, "
        "input_units, output_units, reasoning_units, cache_read_units, cache_write_units, "
        "cost_micro_units FROM task_usage_observations WHERE task_id = ? "
        "ORDER BY created_at ASC, id ASC",
        (task_id,),
    ).fetchall()
    local_dicts = [dict(row) for row in local_rows]
    execution_id = str(getattr(task, "execution_id", "") or "exec-unknown")

    # Skip unnecessary gateway reads when the current execution already has a
    # complete OBSERVED record with known cost (or a magpie_measured record).
    if any(
        row["source_kind"] == "magpie_measured" and row["execution_id"] == execution_id
        for row in local_dicts
    ):
        return {"status": "skipped", "reason": "already_reconciled"}
    if local_dicts and all(
        row["status"] == "OBSERVED"
        and row["cost_micro_units"] is not None
        and all(
            row[col] is not None
            for col in ("input_units", "output_units", "reasoning_units", "cache_read_units", "cache_write_units")
        )
        for row in local_dicts
    ):
        return {"status": "skipped", "reason": "local_complete"}

    sessions, rids = task_positive_identities(store, task_id)
    if not sessions and not rids:
        return {"status": "skipped", "reason": "no_positive_identity"}

    incomplete = {"status": "incomplete", "reason": "incomplete_gateway_coverage"}
    if usage_rows is not None:
        if complete is not True:
            return incomplete
        fetched_rows = list(usage_rows)
    else:
        url = magpie_url or active_env.get("REVERSE_AGENT_MAGPIE_URL", "http://127.0.0.1:3425")
        fetcher = fetch_usage_requests if usage_fetcher is None else usage_fetcher
        queries: Sequence[str | None] = (None,)  # Legacy fetchers read the ledger once.
        if _accepts_query(fetcher):
            queries = list(dict.fromkeys([*sessions, *rids]))
            if len(queries) > _MAX_IDENTITY_QUERIES:
                return incomplete

        fetched_rows = []
        for query in queries:
            if query is None:
                payload = fetcher(base_url=url)
            elif fetcher is fetch_usage_requests:
                payload = fetcher(base_url=url, query=query, timeout=5.0)
            else:
                payload = fetcher(base_url=url, query=query)
            if not isinstance(payload, Mapping) or payload.get("status") != "ok":
                reason = payload.get("reason") if isinstance(payload, Mapping) else "fetch_failed"
                return {"status": "unavailable", "reason": str(reason or "fetch_failed")}
            if payload.get("complete") is not True:
                return incomplete
            fetched_rows.extend(payload.get("rows") or ())

        # A private rid can be scrubbed even when the raw page was complete.
        # Without it the correlator cannot collapse overlaps between scans.
        if len(queries) > 1:
            if any(
                not isinstance(row, Mapping) or not isinstance(row.get("rid"), str) or not row["rid"]
                for row in fetched_rows
            ):
                return incomplete
            # Each scan can be complete without sharing an accounting revision.
            if _conflicting_query_receipts(fetched_rows, sessions, rids):
                return incomplete

    # Keep the network read outside the lock. Check ownership and commit both
    # pieces of evidence within one snapshot, including for older responses.
    try:
        with _settlement_snapshot(store):
            return _record_usage_read(store, task, execution_id, local_dicts, sessions, rids, fetched_rows)
    except Exception:  # noqa: BLE001 - observation mismatch/collision must not crash coordinator
        _logger.debug("magpie usage observation append skipped for %s", task_id, exc_info=True)
        return {"status": "skipped", "reason": "record_rejected"}


def _record_usage_read(store: Any, task: Any, execution_id: str, local_dicts: Sequence[Mapping[str, Any]],
                       sessions: list[str], rids: list[str], fetched_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    task_id = str(task.id)
    incomplete = {"status": "incomplete", "reason": "incomplete_gateway_coverage"}
    current = store._conn.execute("SELECT execution_id FROM tasks WHERE id=?", (task_id,)).fetchone()
    if (not current or current["execution_id"] != execution_id
            or task_positive_identities(store, task_id) != (sessions, rids)):
        return incomplete
    observations = store._conn.execute("SELECT id FROM task_usage_observations WHERE task_id=?", (task_id,))
    if {r["id"] for r in observations} != {r["id"] for r in local_dicts}:
        return incomplete  # Another writer appended usage while the read was in flight.
    exclusive = _exclusive_sessions(task_id, sessions, rids, fetched_rows, _identity_owners(store, fetched_rows))
    if exclusive is None:
        return incomplete
    correlated = correlate_task_usage(local_dicts, fetched_rows, sessions=exclusive, rids=rids)
    if correlated.get("basis") != "magpie_measured" or correlated.get("request_count", 0) <= 0:
        return {"status": "no_match", "reason": "no_matching_magpie_requests"}

    totals = correlated["totals"]
    req_rows = correlated.get("requests") or ()
    rid_key = sorted(str(r.get("rid") or r.get("session") or "") for r in req_rows if (r.get("rid") or r.get("session")))
    if not rid_key:
        rid_key = [*sorted(sessions), *sorted(rids)]
    digest = hashlib.sha256(json.dumps({"execution_id": execution_id, "keys": rid_key}, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    observation_id = f"magpie-{task_id[-12:]}-{digest}"
    source_id = f"magpie-req-{digest}"

    token_keys = ("input", "output", "reasoning", "cache_read", "cache_write")
    all_tokens_present = all(
        isinstance(totals.get(k), int) and not isinstance(totals.get(k), bool) and totals[k] >= 0
        for k in token_keys
    )
    unpriced_calls = int(totals.get("unpriced_calls") or 0)
    cost_usd = totals.get("cost_usd")
    if unpriced_calls == 0 and isinstance(cost_usd, (int, float)) and cost_usd >= 0:
        # This field is a signed SQLite integer. A positive amount smaller
        # than its resolution cannot attest zero or justify a free claim.
        micro = round(Decimal(str(cost_usd)) * 1_000_000)
        cost_micro_units: int | None = micro if micro < 2**63 and (micro > 0 or cost_usd == 0) else None
    else:
        cost_micro_units = None

    obs_status = "OBSERVED" if all_tokens_present else "PARTIAL"
    if (all_tokens_present and not any(totals[k] for k in token_keys)
            and cost_micro_units is None and totals["has_positive_price"]):
        # A later, rounded CSV zero cannot settle this contradictory receipt.
        # Keep nonzero observed token totals usable regardless of price precision.
        obs_status = "PARTIAL"
    served_models = sorted((correlated.get("served_models") or {}).keys())
    model_id = str(getattr(task, "binding_ref", "") or (served_models[0] if served_models else "magpie-measured"))
    accounts = sorted((correlated.get("accounts") or {}).keys())
    provider_id = f"magpie:{accounts[0]}" if len(accounts) == 1 else "magpie"
    safe_provider = "".join(ch if ch.isalnum() or ch in "._:/@-" else "_" for ch in provider_id)[:120]
    safe_model = "".join(ch if ch.isalnum() or ch in "._:/@-" else "_" for ch in model_id)[:120] or "magpie"

    kwargs: dict[str, Any] = {
        "observation_id": observation_id,
        "execution_id": execution_id,
        "role": "executor",
        "model_id": safe_model,
        "provider_id": safe_provider,
        "source_kind": "magpie_measured",
        "source_id": source_id,
        "status": obs_status,
        "input_units": totals.get("input"),
        "output_units": totals.get("output"),
        "reasoning_units": (int(totals.get("reasoning") or 0) if obs_status == "OBSERVED" else totals.get("reasoning")),
        "cache_read_units": totals.get("cache_read"),
        "cache_write_units": totals.get("cache_write"),
        "cost_micro_units": cost_micro_units,
    }
    if obs_status == "OBSERVED" and kwargs["cache_read_units"] is None:
        kwargs["cache_read_units"] = 0
    if obs_status == "OBSERVED" and kwargs["cache_write_units"] is None:
        kwargs["cache_write_units"] = 0

    credit_receipt = build_credit_receipt(
        correlated, fetched_rows, execution_id=execution_id, request_ids=rids,
    )
    store.append_usage_observation(task_id, **kwargs)
    if credit_receipt is not None:
        credit_receipt["usage_observation_id"] = observation_id
        store._bind_artifact_evidence(
            task_id, category="MagpieReportedCredits", label=execution_id, document=credit_receipt,
        )

    return {
        "status": "reconciled",
        "observation_id": observation_id,
        "observation_status": obs_status,
        "requests": int(totals.get("requests") or 0),
        "unpriced_calls": unpriced_calls,
        "cost_micro_units": cost_micro_units,
        **({"reported_credit_receipt_status": "retained"} if credit_receipt is not None else {}),
    }


def settle_account_interval_from_store(
    store: Any,
    *,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    magpie_rows: Iterable[Mapping[str, Any]],
    account_ref: str,
    window_id: str | None = None,
    credit_conversion: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Reconcile an account's before/after credit delta via ``magpie_settlement``.

    Uses active/historical ``platform_budget_reservations`` for ``account_ref``
    to enforce the verified-exclusive overlap check and positive-identity
    ``correlate_task_usage`` for each bound task attempt.
    """
    rows = list(magpie_rows)
    with _settlement_snapshot(store):
        res_rows = [dict(r) for r in store._conn.execute(
            "SELECT task_id, account_ref, window_id, created_at, reconciled_at "
            "FROM platform_budget_reservations WHERE account_ref = ?",
            (account_ref,),
        )]
        owners = _identity_owners(store, rows)
    scoped = [r for r in res_rows if window_id is None or r.get("window_id") == window_id]
    task_ids = list(dict.fromkeys(str(r["task_id"]) for r in scoped if r.get("task_id")))

    task_usages: list[dict[str, Any]] = []
    attributed_rids: set[str] = set()
    # Use the same scan for every task, including siblings that picked up
    # the same native thread. Later bindings belong to the next report.
    session_owners, request_owners, _ = owners
    for tid in task_ids:
        sessions = [s for s, tasks in session_owners.items() if tid in tasks]
        rids = [rid for rid, tasks in request_owners.items() if tid in tasks]
        if not sessions and not rids:
            continue
        exclusive = _exclusive_sessions(tid, sessions, rids, rows, owners)
        if exclusive is None:
            continue
        # Only the attributed gateway totals enter this interval.
        corr = correlate_task_usage((), rows, sessions=exclusive, rids=rids)
        if corr["request_count"] <= 0:
            continue
        for req in corr["requests"]:
            if isinstance(req.get("rid"), str) and req["rid"]:
                attributed_rids.add(req["rid"])
        totals = corr["totals"]
        task_usages.append({
            "task_id": tid,
            "account_ref": account_ref,
            "coverage": "identity_bound",
            "requests": totals["requests"],
            "tokens": {
                k: totals.get(k)
                for k in ("input", "output", "cache_read", "cache_write", "cache_write_1h", "reasoning")
            },
            "cost_usd": totals.get("cost_usd"),
            "priced": totals.get("unpriced_calls", 0) == 0 and totals.get("cost_usd") is not None,
        })

    unattributed_rows = sum(
        1 for row in rows
        if isinstance(row, Mapping)
        and not row.get("handed_on")
        and (not row.get("rid") or row.get("rid") not in attributed_rids)
    )
    # Exclude settled tasks inside task_usages from `other_reservations`; siblings stay checked.
    settled_ids = {t["task_id"] for t in task_usages}
    other_reservations = [
        {"account_ref": r["account_ref"], "created_at": r["created_at"], "reconciled_at": r["reconciled_at"]}
        for r in res_rows
        if r.get("task_id") not in settled_ids
    ]
    return reconcile_account_interval(
        before,
        after,
        task_usages=task_usages,
        other_reservations=other_reservations,
        unattributed_request_rows=unattributed_rows,
        credit_conversion=credit_conversion,
    )
