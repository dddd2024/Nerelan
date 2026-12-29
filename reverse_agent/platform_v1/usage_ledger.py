"""One token ledger for every executor (P0-3, provider-free observation).

Executors count tokens differently. OpenCode records non-cached input, cache
reads/writes and reasoning separately from output (``task_usage_observations``). Codex reports ``input_tokens``
*including* the cached part. Claude Code reports non-cached input and cache reads and
writes separately. Here every finished task becomes the same five counters, so totals
and prices compare like with like:

    input        non-cached input tokens
    cache_read   input tokens served from the provider's prompt cache (None when the CLI did not say)
    cache_write  input tokens written to the prompt cache (None when the CLI did not say)
    output       output tokens (reasoning included, as providers bill it)
    reasoning    the reasoning part of ``output`` when reported, informational only

Nothing here reads provider output beyond the persisted, allowlisted event metadata.
"""

from __future__ import annotations

from contextlib import nullcontext
from functools import wraps
import json
import math
from typing import Any, Mapping

OK_STATUSES = frozenset({"READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE", "COMPLETED"})
COUNTERS = ("input", "cache_read", "cache_write", "output", "reasoning")

# Cost-equivalent weights (#1504): a window's token budget is charged in
# weighted units, not the raw counter sum, so a prompt-cache read (about 10%
# of fresh input's list price on most providers) no longer exhausts a window
# as fast as fresh input. Module constants; a window policy may override
# individual counters later.
COST_EQUIVALENT_WEIGHTS: dict[str, float] = {
    "input": 1.0,
    "cache_read": 0.1,
    "cache_write": 1.25,
    "output": 1.0,
    "reasoning": 1.0,
}
_UNIT_FIELDS = {
    "input": "input_units",
    "cache_read": "cache_read_units",
    "cache_write": "cache_write_units",
    "output": "output_units",
    "reasoning": "reasoning_units",
}


def cost_equivalent_units(
    observation: Any,
    weights: Mapping[str, float] | None = None,
    *,
    unknown_as_zero: bool = False,
) -> int | None:
    """Cost-equivalent token units of one usage observation (#1504).

    Fresh input counts 1.0, a cache read 0.1, a cache write 1.25 and output
    1.0. OpenCode reports reasoning beside output, so it counts 1.0 too;
    ``native_summary`` rows already fold reasoning into output and must not
    count it twice (the per-executor rules above). An override mapping
    replaces only the counters it names. Unknown usage stays unknown
    (``None``, never a silent zero); ``unknown_as_zero`` serves only the
    Owner window's partial-reading fallback charge, which by Owner decision
    2026-11-08 charges what partial readings say with the reservation as
    the floor. Accepts mappings and ``sqlite3.Row`` observations.
    """
    if not isinstance(observation, Mapping):
        try:
            observation = dict(observation)
        except (TypeError, ValueError):
            return None
    if not isinstance(observation, Mapping):
        return None
    charged = {**COST_EQUIVALENT_WEIGHTS, **(weights or {})}
    if observation.get("status") != "OBSERVED" and not unknown_as_zero:
        return None
    total = 0.0
    for counter, weight in charged.items():
        value = _int(observation.get(_UNIT_FIELDS.get(counter, f"{counter}_units")))
        if value is None:
            if not unknown_as_zero:
                return None
            continue
        if counter == "reasoning" and observation.get("source_kind") == "native_summary":
            continue
        total += value * weight
    return int(math.floor(total + 0.5))


def _store_locked(function):
    """Read through the TaskStore's own lock.

    The store shares one SQLite connection across the host's threads. Reading it
    unlocked while the coordinator writes interleaves cursors: a planning request
    then sees another query's rows or a half-written reservation (2026-11-14).
    The lock is re-entrant, so callers that already hold it are unaffected.
    """
    @wraps(function)
    def locked(store: Any, *args: Any, **kwargs: Any) -> Any:
        with getattr(store, "_lock", None) or nullcontext():
            return function(store, *args, **kwargs)
    return locked


def _int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _native(usage: dict[str, Any], executor_kind: str) -> dict[str, int | None] | None:
    total_in, cached, output = (_int(usage.get(key)) for key in ("input_tokens", "cached_input_tokens", "output_tokens"))
    if total_in is None or output is None:
        return None
    if executor_kind == "codex":
        # OpenAI includes cached tokens in input_tokens. Keep that input upper bound when the split is unknown.
        return {"input": max(total_in - (cached or 0), 0), "cache_read": cached, "cache_write": None,
                "output": output, "reasoning": _int(usage.get("reasoning_output_tokens"))}
    return {"input": total_in, "cache_read": cached, "cache_write": _int(usage.get("cache_write_input_tokens")),
            "output": output, "reasoning": None}


def _has_task_subtotal(row: Any) -> bool:
    return (row["input_units"] is not None and row["output_units"] is not None
            and (row["status"] == "OBSERVED"
                 or (row["status"] == "PARTIAL" and row["source_kind"] == "native_summary")))


def _completions(conn: Any, ids: list[str]) -> dict[str, dict[str, Any]]:
    marks = ",".join("?" * len(ids))
    completion: dict[str, dict[str, Any]] = {}
    for row in conn.execute(f"SELECT task_id, metadata FROM task_events WHERE type = 'EXECUTOR_COMPLETED' "
                            f"AND task_id IN ({marks}) ORDER BY seq", ids):
        try:
            metadata = json.loads(row["metadata"] or "{}")
        except (ValueError, TypeError):
            continue
        if isinstance(metadata, dict):
            previous = completion.get(row["task_id"], {})
            # A later identity-only event is not a correction to the same
            # executor's token or cost receipt. Never cross known identities.
            if (not isinstance(metadata.get("token_usage"), dict) and previous
                    and all(not previous.get(k) or not metadata.get(k) or previous[k] == metadata[k]
                            for k in ("execution_id", "agent_session_id"))):
                for k in ("models", "cli_reported_cost_usd", "token_usage", "execution_id", "agent_session_id"):
                    if metadata.get(k) is None and k in previous:
                        metadata[k] = previous[k]
            completion[row["task_id"]] = metadata
    return completion


def _positive_completion(row: Any, meta: Mapping[str, Any]) -> bool:
    if meta.get("role", "executor") != "executor" or (
        meta.get("execution_id") and meta["execution_id"] != row["execution_id"]
    ):
        return False
    cost = meta.get("cli_reported_cost_usd")
    if type(cost) in (int, float) and cost > 0:
        return True
    usage = meta.get("token_usage")
    return isinstance(usage, Mapping) and any((_int(usage.get(k)) or 0) > 0 for k in (
        "input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens", "reasoning_output_tokens"))


def prefer_bound_role_subtotal(store: Any, gateway: Any, local: list[Any]) -> bool:
    """Use one compatible, bound gateway reading when local OpenCode telemetry is incomplete."""
    from .real_settlement import gateway_receipt_roles

    local_roles = {r["role"] for r in local}
    if (not local_roles or not local_roles <= {"planner", "coder", "reviewer"}
            or gateway["status"] != "OBSERVED"
            or any(r["source_kind"] not in {"assistant_message", "step_finish", "cleanup_unconfirmed"} for r in local)):
        return False
    eligible = [r for r in local if _has_task_subtotal(r)]
    incomplete = any(r["status"] != "OBSERVED" or any(_int(r[k]) is None for k in _UNIT_FIELDS.values())
                     for r in local)
    larger = False
    for k in _UNIT_FIELDS.values():
        if _int(gateway[k]) is None or any((_int(r[k]) or 0) > gateway[k] for r in local):
            return False
        subtotal = sum(_int(r[k]) or 0 for r in eligible)
        if subtotal > gateway[k]:
            return False
        larger |= subtotal < gateway[k]
    if not (incomplete or larger) or not any(gateway[k] for k in _UNIT_FIELDS.values()):
        return False
    # Fully observed rows do not prove that every request has a local row.
    # A larger reading by itself is not evidence of a missing request.
    roles = gateway_receipt_roles(store, gateway, local, require_unique_role_sessions=True,
                                  require_role_gap=not incomplete)
    return local_roles <= roles <= {"planner", "coder", "reviewer"}


def _separate_task_aggregates(store: Any, rows: list[Any]) -> list[Any]:
    """A single executor-labelled gateway row can cover several OpenCode roles."""
    from .real_settlement import gateway_receipt_roles

    groups: dict[tuple[str, str], list[Any]] = {}
    for row in rows:
        groups.setdefault((row["task_id"], row["execution_id"]), []).append(row)
    result = []
    for group in groups.values():
        gateways = [r for r in group if r["source_kind"] == "magpie_measured"]
        local = [r for r in group if r["source_kind"] != "magpie_measured"]
        if not gateways or not any(r["role"] != "executor" for r in local):
            result.extend(group)
            continue
        gateway = gateways[0]
        roles = gateway_receipt_roles(store, gateway, local) if len(gateways) == 1 else set()
        if roles == {"executor"} and all(r["role"] in {"executor", "reviewer"} for r in local):
            result.extend(group)  # The separately observed reviewer is outside the bound requests.
            continue
        if (len(gateways) == 1 and _has_task_subtotal(gateway) and any(gateway[k] for k in _UNIT_FIELDS.values())
                and (prefer_bound_role_subtotal(store, gateway, local) or not any(
                    r["role"] != "reviewer" and _has_task_subtotal(r) for r in local))):
            # Preserve the known gateway quantity once; incomplete local
            # attribution still prevents a complete list-price or credit claim.
            result.append(gateway)
            result.extend(dict(r, status="UNKNOWN", cache_read_units=None) for r in local)
            continue
        # Retain the per-role subtotal once. A full list price additionally
        # needs independent scope evidence and agreement on all five counts.
        result.extend(local)
        if (roles != {r["role"] for r in local}
                or any(r["status"] != "OBSERVED" or any(_int(r[k]) is None for k in _UNIT_FIELDS.values())
                       for r in group)
                or any(sum(r[k] for r in local) != gateway[k] for k in _UNIT_FIELDS.values())):
            result.extend(dict(r, status="UNKNOWN", cache_read_units=None) for r in gateways)
    return result


def accounting_rows(store: Any, rows: list[Any], completion: Mapping[str, Mapping[str, Any]]) -> list[Any]:
    """Use message totals before gateway totals, within the same execution role."""
    def positive(r: Any) -> bool:
        return any((r[field] or 0) > 0 for field in (
            "input_units", "output_units", "cache_read_units", "cache_write_units", "reasoning_units"))

    def collapse(items: list[Any], summary: str) -> list[Any]:
        groups: dict[tuple[str, ...], list[Any]] = {}
        selected = []
        for r in items:
            kind = r["source_kind"]
            key = (r["task_id"], r["execution_id"], r["role"])
            if summary == "assistant_message":
                source = r["source_id"]
                if kind == "step_finish" and ":" in source:
                    source = source.rpartition(":")[0]
                elif kind != summary:
                    selected.append(r)
                    continue
                key += (source,)
            elif kind == "cleanup_unconfirmed":
                # Numeric evidence cannot establish that the process exited.
                selected.append(r)
                continue
            groups.setdefault(key, []).append(r)
        for group in groups.values():
            totals = [r for r in group if r["source_kind"] == summary and _has_task_subtotal(r)]
            if (summary == "magpie_measured" and group[0]["role"] == "executor"
                    and not any(map(positive, group))
                    and _positive_completion(group[0], completion.get(group[0]["task_id"], {}))):
                # Completion can be the only evidence of a CLI fee or of
                # work across models, with or without a stored gateway row.
                selected.extend(dict(r, status="UNKNOWN", cache_read_units=None) for r in group)
            elif not totals:
                selected.extend(group)
            elif not any(map(positive, totals)) and any(
                r["source_kind"] != summary and (positive(r) or (r["cost_micro_units"] or 0) > 0)
                for r in group
            ):
                # An all-zero summary contradicts known work. Keep the lower
                # bound from details and flag the estimate as incomplete.
                selected.extend(dict(r, status="UNKNOWN", cache_read_units=None)
                                if r["source_kind"] == summary else r for r in group)
            else:
                selected.extend(r for r in group if r["source_kind"] == summary)
        return selected

    messages = collapse(rows, "assistant_message")
    return collapse(_separate_task_aggregates(store, messages), "magpie_measured")


def _observation_list_price(rows: list[Any], completion: Mapping[str, Any]) -> tuple[float | None, int]:
    """Price selected rows by model. Return the estimate and count of unpriced rows."""
    from ..model_access.pricing import equivalent_cost, vendor_for

    # An independent review is not the entire price when the executor's
    # usage survives only on the completion event, with no model split.
    if rows and all(r["role"] == "reviewer" for r in rows) and any(
        _positive_completion(r, completion) for r in rows
    ):
        return None, 1
    total = 0.0
    unknown = 0
    groups: dict[str, dict[str, Any]] = {}
    for row in rows:
        # A truncated OpenCode message or a partial gateway aggregate can
        # have all five counters. Neither is a complete amount to add.
        if row["status"] not in {"OBSERVED", "PARTIAL"} or (
            row["source_kind"] in {"assistant_message", "step_finish", "magpie_measured"}
            and not _has_task_subtotal(row)
        ):
            unknown += 1
            continue
        is_native = row["source_kind"] == "native_summary"
        if is_native:
            needed = ("input_units", "cache_read_units", "output_units")
            if vendor_for(row["model_id"] or "") == "anthropic":
                needed = (*needed, "cache_write_units")
        else:
            needed = ("input_units", "cache_read_units", "cache_write_units", "output_units", "reasoning_units")
        if any(_int(row[key]) is None for key in needed):
            unknown += 1
            continue
        counters = {
            "input": row["input_units"],
            "cache_read": row["cache_read_units"],
            "cache_write": _int(row["cache_write_units"]) or 0,
            "output": row["output_units"] if is_native else (row["output_units"] + row["reasoning_units"]),
        }
        group = groups.setdefault(row["model_id"] or "", {"count": 0,
            "tokens": {key: 0 for key in counters}})
        group["count"] += 1
        for key, value in counters.items():
            group["tokens"][key] += value
    # Price after aggregation: the shared price core rounds USD to six
    # decimals, so rounding every tiny streaming row would erase real cost.
    for model, group in groups.items():
        usd = equivalent_cost(model, group["tokens"]).get("usd")
        if type(usd) not in (int, float) or not math.isfinite(usd) or usd < 0:
            unknown += group["count"]
            continue
        total += usd
    return (round(total, 6) if rows and not unknown and math.isfinite(total) else None), unknown


def task_token_records(store: Any, *, limit: int = 500) -> list[dict[str, Any]]:
    """Normalized token counters for the most recent ``limit`` finished, model-backed tasks."""
    return task_usage_snapshot(store, limit=limit)[0]


@_store_locked
def task_usage_snapshot(
    store: Any, *, limit: int = 500, price_ids: tuple[str, ...] = (),
) -> tuple[list[dict[str, Any]], dict[str, tuple[list[Any], float | None]]]:
    """Read each source once for both the normalized counters and per-model estimates."""
    conn = store._conn
    tasks = conn.execute(
        "SELECT id, binding_ref, executor_kind, status FROM tasks WHERE binding_ref <> '' "
        "AND status IN ({}) ORDER BY rowid DESC LIMIT ?".format(",".join("?" * (len(OK_STATUSES) + 1))),
        (*sorted(OK_STATUSES), "FAILED", limit)).fetchall()
    ids = [row["id"] for row in tasks]
    observation_ids = list(dict.fromkeys([*ids, *price_ids]))
    placeholders = ",".join("?" * len(observation_ids))
    by_task: dict[str, list[Any]] = {}
    per_task: dict[str, dict[str, int | None]] = {}
    missing_cache_reads: set[str] = set()
    rows = conn.execute(
            "SELECT id, task_id, execution_id, role, model_id, source_kind, source_id, status, cost_micro_units, "
            "input_units, cache_read_units, cache_write_units, "
            "output_units, reasoning_units FROM task_usage_observations "
            f"WHERE task_id IN ({placeholders}) AND status IN ('OBSERVED', 'PARTIAL', 'UNKNOWN')",
            observation_ids).fetchall()
    completion = _completions(conn, observation_ids)
    has_non_review = set()
    for row in accounting_rows(store, rows, completion):
        task_id = row["task_id"]
        by_task.setdefault(task_id, []).append(row)
        if row["cache_read_units"] is None:
            missing_cache_reads.add(task_id)
        if not _has_task_subtotal(row):
            continue
        if row["role"] != "reviewer":
            has_non_review.add(task_id)
        acc = per_task.setdefault(task_id, {
            "input": 0, "cache_read": None, "cache_write": None,
            "output": 0, "reasoning": None,
        })
        acc["input"] += int(row["input_units"])
        if row["cache_read_units"] is not None:
            acc["cache_read"] = (acc["cache_read"] or 0) + int(row["cache_read_units"])
        if row["cache_write_units"] is not None:
            acc["cache_write"] = (acc["cache_write"] or 0) + int(row["cache_write_units"])
        reason = int(row["reasoning_units"]) if row["reasoning_units"] is not None else None
        if reason is not None:
            acc["reasoning"] = (acc["reasoning"] or 0) + reason
        # native_summary already folds reasoning into output_units; OpenCode reports reasoning beside output.
        extra_reason = 0 if row["source_kind"] == "native_summary" else (reason or 0)
        acc["output"] += int(row["output_units"]) + extra_reason
    observed = per_task
    records = []
    for row in tasks:
        meta = completion.get(row["id"], {})
        counters = observed.get(row["id"])
        source = "usage_observation"
        if row["id"] not in has_non_review and isinstance(meta.get("token_usage"), dict):
            native = _native(meta["token_usage"], row["executor_kind"])
            if counters is None:
                counters, source = native, "executor_completed"
            elif (native is not None and row["executor_kind"] in {"claude_code", "codex"}
                  and any(_positive_completion(r, meta) for r in by_task[row["id"]])):
                # A separately observed reviewer is not the native executor.
                for key, value in native.items():
                    if value is not None:
                        counters[key] = (counters[key] or 0) + value
                if native["cache_read"] is None:
                    missing_cache_reads.add(row["id"])
        models = [name for name in meta.get("models", []) if isinstance(name, str)][:8]
        cost = meta.get("cli_reported_cost_usd")
        records.append({
            "task_id": row["id"], "binding_ref": row["binding_ref"], "executor_kind": row["executor_kind"],
            "ok": row["status"] in OK_STATUSES, "tokens": counters, "source": source if counters else None,
            "cache_read_partial": (row["id"] in missing_cache_reads and counters is not None
                                   and counters["cache_read"] is not None),
            "models": models, "kind": "code", "difficulty": "unknown",
            "observed_at": meta.get("observed_at"), "turn_count": _int(meta.get("turn_count")),
            "cli_reported_cost_usd": float(cost) if type(cost) in (int, float) and cost >= 0 else None,
        })
    priced = {
        tid: (by_task[tid], _observation_list_price(by_task[tid], completion.get(tid, {}))[0])
        for tid in price_ids if tid in by_task
    }
    return records, priced


@_store_locked
def estimation_records(store: Any, *, limit: int = 500) -> list[dict[str, Any]]:
    """Claim-level measured history without changing the task accounting projection."""
    records = [
        {**record, "tokens": {**record["tokens"], "cache_read": None}}
        if record.get("cache_read_partial") else record
        for record in task_token_records(store, limit=limit)
    ]
    conn = store._conn
    # Claim snapshots are the durable training boundary, including failed attempts.
    table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='platform_budget_reservations'").fetchone()
    if table:
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(platform_budget_reservations)")}
        if "settlement_json" in columns:
            learned = []
            for row in conn.execute("SELECT * FROM platform_budget_reservations WHERE state<>'ACTIVE' ORDER BY rowid DESC LIMIT ?", (limit,)):
                try:
                    fact = json.loads(row["settlement_json"])
                except (TypeError, ValueError):
                    continue  # a reservation without a readable settlement teaches nothing
                if not isinstance(fact, dict):
                    continue
                estimate = fact.get("estimate", {}).get("estimate", {})
                if not estimate or not fact.get("tokens") or any(fact["tokens"].get(k) is None for k in ("input", "cache_read", "output")):
                    continue
                learned.append({"task_id": row["task_id"], "claim_epoch": row["claim_epoch"],
                    "binding_ref": row["binding_ref"], "kind": estimate.get("kind", "code"),
                    "difficulty": estimate.get("difficulty", "unknown"), "ok": False, "measured": True,
                    "tokens": fact["tokens"], "turn_count": fact["turn_count"],
                    "observed_at": row["reconciled_at"], "source": "claim_settlement",
                    "models": [], "cli_reported_cost_usd": None})
            trained = {r["task_id"] for r in learned}
            records = [r for r in records if r["task_id"] not in trained] + learned
    return records


@_store_locked
def latest_rate_limits(store: Any, binding_refs: list[str], *, limit: int = 200) -> tuple[list, str] | None:
    """The newest persisted ``rate_limits`` notices among tasks of these bindings, with their time."""
    if not binding_refs:
        return None
    marks = ",".join("?" * len(binding_refs))
    for row in store._conn.execute(
            f"SELECT e.metadata, e.timestamp FROM task_events e JOIN tasks t ON t.id = e.task_id "
            f"WHERE e.type = 'EXECUTOR_COMPLETED' AND t.binding_ref IN ({marks}) "
            f"ORDER BY e.timestamp DESC LIMIT ?", (*binding_refs, limit)):
        try:
            notices = json.loads(row["metadata"] or "{}").get("rate_limits")
        except (ValueError, TypeError, AttributeError):
            continue
        if isinstance(notices, list) and notices:
            return notices, row["timestamp"]
    return None


@_store_locked
def task_feedback_metrics(store: Any, task_id: str) -> dict[str, Any]:
    """List-price cost (USD) and wall time of one task, for per-account feedback.

    The multi-account scheduler ranks accounts by *relative* cost, so this
    reuses the same normalized counters and list prices as
    :func:`quota_guard.typical_task_units` instead of inventing a second cost
    model. It is deliberately one task at a time — it is called once per finished
    attempt, never in a loop over history.

    A completed coordinator claim restricts usage to its exact window/epoch and
    returns the account captured by its reservation plus a stable outcome id.
    One unknown model or missing token counter keeps the whole cost UNKNOWN.
    Manual task lifetime remains available for reporting, labelled as including
    waits; it is not an attempt's response latency. Completed claims may instead
    expose a monotonic executor interval recorded by the host in their fenced
    settlement. Missing/recovered intervals stay UNKNOWN, not task age.

    ``cost_units`` is a **list-price estimate**, not
    money billed: Magpie's ``usage --csv`` carries the real per-request
    ``cost_usd`` and is the preferred cash source when it is available
    (see docs/architecture/MAGPIE_CAPABILITY_AUDIT_2026-11-04.md). Unknown prices
    or missing telemetry yield ``None`` for that field: an unpriced task must not
    be counted as free.
    """
    metrics: dict[str, Any] = {"cost_units": None, "wall_seconds": None,
                              "basis": "list_price", "cost_state": "UNKNOWN",
                              "scope": "unavailable", "outcome_id": None, "account_ref": None,
                              "wall_time_basis": "task_lifetime_including_waits"}
    if not task_id:
        return metrics
    conn = store._conn
    try:
        tables = {row["name"] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('platform_coordinator_claims', 'platform_budget_reservations')")}
        claim = (conn.execute("SELECT window_id, epoch, status FROM platform_coordinator_claims WHERE task_id=?",
                              (task_id,)).fetchone() if "platform_coordinator_claims" in tables else None)
        params: tuple = (task_id,)
        where = "task_id=? AND claim_epoch=0"
        metrics["scope"] = "task"
        if claim is not None:
            metrics["scope"] = "incomplete_claim"
            # This callback runs after completion. Never substitute another
            # epoch, a live binding's changed identity, or an unfinished claim.
            if claim["status"] != "COMPLETE" or "platform_budget_reservations" not in tables:
                return metrics
            reservation = conn.execute(
                "SELECT account_ref, state, estimate_json, settlement_json FROM platform_budget_reservations "
                "WHERE task_id=? AND window_id=? AND claim_epoch=?",
                (task_id, claim["window_id"], claim["epoch"])).fetchone()
            if reservation is None or reservation["state"] not in {"RECONCILED", "UNKNOWN", "OVERRUN"}:
                return metrics
            frozen = json.loads(reservation["estimate_json"] or "{}").get("feedback_identity", {})
            frozen_account = reservation["account_ref"] or frozen.get("account_ref")
            metrics.update(scope="claim_attempt", account_ref=frozen_account or None,
                           outcome_id=f"{task_id}:{claim['window_id']}:{claim['epoch']}",
                           wall_time_basis="UNKNOWN")
            wall = _settled_attempt_seconds(reservation["settlement_json"])
            if wall is not None:
                metrics.update(wall_seconds=wall, wall_time_basis="attempt_elapsed")
            where = "task_id=? AND window_id=? AND claim_epoch=?"
            params = (task_id, claim["window_id"], claim["epoch"])
        rows = conn.execute(
            "SELECT id, task_id, execution_id, role, source_id, model_id, source_kind, status, cost_micro_units, "
            "input_units, cache_read_units, cache_write_units, "
            f"output_units, reasoning_units FROM task_usage_observations WHERE {where}", params).fetchall()
        completion = _completions(conn, [task_id]) if rows else {}
        selected = accounting_rows(store, rows, completion)
        estimate, unknown = _observation_list_price(selected, completion.get(task_id, {}))
        metrics.update(observation_count=len(selected), unpriced_observations=unknown)
        if estimate is not None:
            metrics.update(cost_units=estimate, cost_state="ESTIMATED_LIST_PRICE")
    except Exception:  # noqa: BLE001 - feedback must never break a finished task
        metrics["cost_units"] = None
    try:
        row = conn.execute("SELECT created_at, updated_at FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is not None and metrics["scope"] == "task":
            metrics["wall_seconds"] = _elapsed_seconds(row["created_at"], row["updated_at"])
    except Exception:  # noqa: BLE001
        metrics["wall_seconds"] = None
    return metrics


def _settled_attempt_seconds(raw: Any) -> float | None:
    import math
    try:
        timing = json.loads(raw or "{}").get("attempt_metrics", {})
        wall = timing.get("wall_seconds")
        if (type(timing.get("schema_version")) is int and timing["schema_version"] == 1
                and timing.get("state") == "OBSERVED" and timing.get("basis") == "executor_attempt_elapsed"
                and type(wall) in (int, float) and math.isfinite(wall) and wall >= 0):
            return float(wall)
    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        pass
    return None


def _elapsed_seconds(start: Any, end: Any) -> float | None:
    from datetime import datetime
    try:
        first = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
        last = datetime.fromisoformat(str(end).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    seconds = (last - first).total_seconds()
    return round(seconds, 3) if seconds >= 0 else None


def _cache_hit_sums() -> dict[str, int]:
    return dict.fromkeys(("tasks", "input", "cache_read", "cache_write"), 0)


def _tally_cache(entry: dict[str, Any], tokens: Mapping[str, int | None], *, cache_read_partial: bool) -> None:
    """Count only complete cache reads toward the hit rate."""
    if cache_read_partial or tokens.get("cache_read") is None:
        entry["cache_read_unknown_tasks"] += 1
        entry["cache_read_unknown_input"] += tokens.get("input") or 0
    else:
        hit = entry["cache_hit"]
        hit["tasks"] += 1
        hit["input"] += tokens.get("input") or 0
        hit["cache_read"] += tokens.get("cache_read") or 0
        hit["cache_write"] += tokens.get("cache_write") or 0
    if tokens.get("cache_write") is None:
        entry["cache_write_unknown_tasks"] += 1


def cache_hit_rate(entry: Mapping[str, Any]) -> float | None:
    """Cache reads over all prompt tokens of tasks with complete cache-read reporting.

    Real zeros count as reported. Partial and unreported reads stay out of
    the rate, and their excluded input is reported as ``cache_read_unknown_input``.
    Returns ``None`` when there are no eligible prompt tokens.
    """
    hit = entry.get("cache_hit") or {}
    denom = hit.get("input", 0) + hit.get("cache_read", 0) + hit.get("cache_write", 0)
    if denom <= 0:
        return None
    return round(hit.get("cache_read", 0) / denom, 6)


def binding_token_totals(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per binding: summed counters, how many tasks reported tokens, and the models seen."""
    totals: dict[str, dict[str, Any]] = {}
    for record in records:
        entry = totals.setdefault(record["binding_ref"], {
            **dict.fromkeys(COUNTERS, 0), "tasks": 0, "tasks_with_tokens": 0,
            "cache_write_unknown_tasks": 0, "cache_read_unknown_tasks": 0,
            "cache_read_unknown_input": 0, "cache_hit": _cache_hit_sums(),
            "models": {}, "cli_reported_cost_usd": None})
        entry["tasks"] += 1
        tokens = record["tokens"]
        if not tokens:
            continue
        entry["tasks_with_tokens"] += 1
        for key in COUNTERS:
            entry[key] += tokens.get(key) or 0
        cache_read_partial = record.get("cache_read_partial") is True
        _tally_cache(entry, tokens, cache_read_partial=cache_read_partial)
        # Attribute the task's tokens to the one concrete model it reported, if exactly one.
        model = record["models"][0] if len(record["models"]) == 1 else ""
        per_model = entry["models"].setdefault(model, {
            **dict.fromkeys(COUNTERS, 0), "cache_write_unknown_tasks": 0,
            "cache_read_unknown_tasks": 0, "cache_read_unknown_input": 0,
            "cache_hit": _cache_hit_sums()})
        for key in COUNTERS:
            per_model[key] += tokens.get(key) or 0
        _tally_cache(per_model, tokens, cache_read_partial=cache_read_partial)
        if record["cli_reported_cost_usd"] is not None:
            entry["cli_reported_cost_usd"] = (entry["cli_reported_cost_usd"] or 0.0) + record["cli_reported_cost_usd"]
    return totals
