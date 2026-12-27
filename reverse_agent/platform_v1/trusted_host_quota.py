"""Quota, liveness, and account headroom mixin for CombinedTrustedHost (R-A2 split of #1575)."""

from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence


def _th() -> Any:
    from . import trusted_host as th

    return th


class TrustedHostQuotaMixin:
    """Quota checks, upstream exhaustion signals, liveness cooldowns, and Magpie quota merging."""

    def _quota_check(self, binding: Mapping[str, Any], *, task_specific: bool = False) -> dict[str, Any] | None:
        from .quota_guard import check, typical_need
        from .usage_ledger import task_token_records
        try:
            connection = self._store.get_connection_public(binding["connection_id"])
            if os.environ.get("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED") == "1":
                from .multi_account.dispatch import account_quarantine_guard
                account = connection.get("account_ref") or connection["connection_id"]
                isolation = account_quarantine_guard(account)
                if isolation.get("skip"):
                    return {"decision": "switch", "reason": "account_quarantined",
                            "window": None, "retry_at": isolation["retry_at"]}
            until = self._limit_hit_until(connection, binding)
            if until is not None:
                # The account itself refused a recent run: exhausted until it resets, whatever the estimate says.
                return {"decision": "switch", "reason": "limit_hit", "window": None,
                        "until": datetime.fromtimestamp(until, timezone.utc).isoformat().replace("+00:00", "Z")}
            exhausted = self._gateway_upstream_exhausted(binding, connection)
            if exhausted is not None:
                return exhausted
            need, source = None, "task_admission"
            if not task_specific:
                records = _th()._cached(self, "_task_records_cache", lambda: task_token_records(self._task_store))
                # One memo per records snapshot: every binding's typical task is computed once,
                # not once per binding checked (route previews were quadratic, round 12).
                memo = getattr(self, "_typical_need_memo", None)
                if memo is None or memo[0] is not records:
                    memo = (records, {})
                    self._typical_need_memo = memo
                need, source = typical_need(records, binding, self._bindings_snapshot(), memo=memo[1])
            verdict = check(connection, {connection.get("executor_provider_id"): self._account_quota(connection)}, need)
            verdict = verdict | {"need_source": source} if verdict else None
            if verdict is None or verdict.get("decision") in {"ok", "warn"}:
                # A recent stall on this upstream (#1596) only ranks a binding the account can
                # still serve; real exhaustion above keeps its own exclusion and refusal.
                cooling = self._liveness_cooldown(binding)
                if cooling is not None:
                    return {"decision": "switch", "reason": "liveness_cooldown", "window": None,
                            "stalls": cooling["stalls"], "cooldown_seconds": cooling["seconds"],
                            "upstream": cooling["upstream"], "quota_verdict": verdict,
                            "until": datetime.fromtimestamp(cooling["until"], timezone.utc).isoformat().replace("+00:00", "Z")}
            return verdict
        except Exception:  # noqa: BLE001 - a quota estimate must never block dispatch by itself
            return {"decision": "error", "reason": "quota_check_failed"}

    def _gateway_upstream_exhausted(self, binding: Mapping[str, Any],
                                    connection: Mapping[str, Any], *,
                                    verified_after: float | None = None) -> dict[str, Any] | None:
        """A Magpie gateway binding whose own upstream account Magpie reads as used up (#1533).

        Native logins get this from ``quota_guard.check``; a gateway binding had no such
        evidence, so a FRESH reading of 0 credits left still routed tasks to it. The
        binding is exhausted when, for every upstream it can reach (one, or each member
        of a routing group), the provider has exactly one account, its reading is FRESH,
        and the window named after the model (else every limited window) is at 100 %
        with a reset that has not passed, and the reading was observed within
        ``_th().GATEWAY_PACE_MAX_AGE_SECONDS``. Anything less certain returns None.
        """
        from .quota_guard import parse_time
        from .resource_allowances import (account_windows, account_windows_gate, gateway_connection,
                                          model_entitlement, own_windows)
        from .routing_inputs import binding_accounts, group_members, routing_group_id
        model_id = binding.get("model_id") if isinstance(binding.get("model_id"), str) else ""
        if "/" not in model_id or not gateway_connection(connection):
            return None
        if routing_group_id(model_id):  # also magpie/group/<id>, as the routing lookups resolve it
            members = [m for m in group_members(model_id, self._routing_groups()) if "/" in m]
        else:
            members = [model_id]
        if not members:
            return None
        if verified_after is None:  # Planner retries already read the pool once for this selection.
            self._subscription_quotas()
        allowances = getattr(self, "_magpie_allowances", None) or {}
        readings = getattr(self, "_magpie_account_readings", {})
        accounts = {str(key).lower(): refs for key, refs in getattr(self, "_magpie_provider_accounts", {}).items()}
        now = time.time()
        hit: list[Mapping[str, Any]] = []
        for member in members:
            provider, model = member.split("/", 1)
            refs = binding_accounts(member, accounts)
            reading = readings.get(next(iter(refs))) if len(refs) == 1 else None
            if not isinstance(reading, Mapping) or reading.get("state") != "FRESH":
                return None
            # A retained reading (a later Magpie fetch failed, or observation is off) is not
            # current evidence: only one observed within the gateway age bound excludes.
            observed = parse_time(reading.get("observed_at")) if reading.get("observed_at") else None
            if observed is None or not 0 <= now - observed <= _th().GATEWAY_PACE_MAX_AGE_SECONDS:
                return None
            windows = [w for w in reading.get("windows") or () if isinstance(w, Mapping)]
            # The model's own window decides for it, whatever the account's credits say.
            # Without one, the account's gating windows decide only for a model that spends
            # them: a free model (Magpie: free / rate 0) or one with its own allowance or
            # promotion keeps serving when ordinary credits run out (Owner 2026-12-08).
            relevant = own_windows(member, windows, allowances, account_ref=reading.get("account_ref"))
            if not relevant:
                if not account_windows_gate(model_entitlement(
                        member, allowances, now=now,
                        account_ref=connection.get("account_ref") or reading.get("account_ref"))):
                    return None
                relevant = account_windows(windows, allowances, provider=provider,
                                           account_ref=reading.get("account_ref"))
            # The shared ordinary-window selectors exclude promotions; only the
            # validated entitlement above can waive the account's credit gate.
            # An unlimited ordinary window is still room, never exhaustion.
            if not relevant or any(w.get("unlimited") for w in relevant):
                return None
            if _th().CombinedTrustedHost._upstream_verified(self, member, connection, allowances, now=now, after=verified_after):
                # The account served a real request the reading says it cannot: what it
                # answered beats what the reading estimates (trae-cn on 2026-12-08 read
                # 100 % used while serving ~100 calls a day). A refusal still wins: a
                # limit_hit hold is checked before this reading.
                return None
            for window in relevant:
                used = window.get("used_percent")
                resets = parse_time(window.get("resets_at")) if window.get("resets_at") else None
                if type(used) not in (int, float) or used < 100 or (resets is not None and resets <= now):
                    return None
            hit += relevant
        resets = [t for t in (parse_time(w.get("resets_at")) for w in hit if w.get("resets_at")) if t]
        until = (datetime.fromtimestamp(min(resets), timezone.utc).isoformat().replace("+00:00", "Z")
                 if len(resets) == len(hit) else None)
        return {"decision": "switch", "reason": "observed_exhausted", "window": hit[0].get("name"),
                "windows": sorted({str(w.get("name")) for w in hit}), "until": until,
                "provider": members[0].split("/", 1)[0].lower(), "source": "magpie_gateway_reading"}

    def _upstream_verified(self, member: str, connection: Mapping[str, Any], allowances: Mapping[str, Any], *,
                           now: float, after: float | None = None) -> bool:
        """A binding that spends ``member``'s account credits holds a valid verified answer.

        Only evidence about the spent resource counts: a single-model binding of the same
        provider on this gateway whose model is itself credit-spending (or unknown). A
        free model's answer, or a routing group's (some member answered), says nothing
        about the account's credits. A genuinely spent account is then tried at most
        until its first refusal, which holds it through ``limit_hit``.
        """
        from .resource_allowances import account_windows_gate, model_entitlement
        from .routing_inputs import routing_group_id
        cache = getattr(self, "_availability_cache", None)
        entries = getattr(cache, "entries", None)
        snapshot = getattr(self, "_bindings_snapshot", None)
        if not isinstance(entries, Mapping) or not callable(snapshot):
            return False
        provider = member.split("/", 1)[0].lower()
        try:
            siblings = [b for b in snapshot() if b.get("connection_id") == connection.get("connection_id")]
        except Exception:  # noqa: BLE001 - no evidence is the safe answer
            return False
        for candidate in siblings:
            model_id = str(candidate.get("model_id") or "")
            if (model_id.split("/", 1)[0].lower() != provider or routing_group_id(model_id)
                    or not account_windows_gate(model_entitlement(model_id, allowances, now=now))):
                continue
            try:
                entry = entries.get(cache.key(candidate, connection)) or {}
            except Exception:  # noqa: BLE001
                continue
            observed, expires = entry.get("observed_at"), entry.get("expires_at")
            if (entry.get("state") == "AVAILABLE" and type(observed) in (int, float)
                    and type(expires) in (int, float) and observed <= now < expires
                    and (after is None or observed > after)):
                return True
        return False

    def _account_quota_candidates(self, connection: Mapping[str, Any], quotas: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        """Observations of this connection's own account.

        A Magpie provider summary is never account evidence. A connection without a
        recorded account is the machine's own CLI login: only the local CLI
        observation describes it, never an external Magpie account.
        """
        account = connection.get("account_ref") or connection["connection_id"]
        observed = _th()._account_observations(quotas, account)
        if connection.get("account_ref"):
            return observed
        provider = connection.get("executor_provider_id") or ""
        own = quotas.get(_th()._LOCAL_CLI_KEY + provider, quotas.get(provider))
        local = [dict(own, account_ref=account)] if isinstance(own, Mapping) and not _th()._external_quota(own) else []
        return local + [q for q in observed if not _th()._external_quota(q)]

    def _gateway_account_quota(self, provider: str) -> dict[str, Any]:
        """The usable observation of the one Magpie account of ``provider``.

        No account, or more than one (the gateway may use either), gives no headroom
        claim; with ``require_fresh`` pacing then holds the model. Without windows the
        view names why in ``pace_input``, so the hold can say so.

        Magpie re-reads a subscription about every 13 minutes (median, Claude Pro on
        2026-11-17; up to ~56), longer than the 600 s admission freshness. A weekly
        window read up to ``_th().GATEWAY_PACE_MAX_AGE_SECONDS`` ago still says where the week
        stands: until the stated reset, use only grows, so an older reading can only
        understate it, by at most that interval's spend, well inside the pacing slack.
        """
        quotas = self._subscription_quotas()
        refs = getattr(self, "_magpie_provider_accounts", {}).get(provider, ())
        if len(refs) != 1:
            return {"windows": [], "pace_input": "no_gateway_account" if not refs else "gateway_account_ambiguous"}
        usable = _th()._usable_quota(refs[0], _th()._account_observations(quotas, refs[0]))
        if usable.get("windows"):
            return usable
        reading = getattr(self, "_magpie_account_readings", {}).get(refs[0])
        paced = _th()._gateway_pace_reading(reading, now=time.time())
        return paced or dict(usable, windows=[], pace_input="no_fresh_gateway_quota")

    def _account_quota(self, connection: Mapping[str, Any]) -> dict[str, Any]:
        """The usable observation of this connection's own account, or {} when there is none."""
        account = connection.get("account_ref") or connection.get("connection_id")
        candidates = self._account_quota_candidates(connection, self._subscription_quotas()) if account else []
        return _th()._usable_quota(account, candidates)

    def _aged_account_reading(self, connection: Mapping[str, Any], *, now: float) -> dict[str, Any] | None:
        """The linked Magpie account's own reading, up to _th().GATEWAY_PACE_MAX_AGE_SECONDS old.

        Only an explicit ``account_ref`` link identifies it; an unlinked login has none.
        """
        self._subscription_quotas()
        ref = connection.get("account_ref")
        reading = getattr(self, "_magpie_account_readings", {}).get(ref) if ref else None
        return _th()._gateway_pace_reading(reading, now=now)

    def _native_pace_quota(self, connection: Mapping[str, Any]) -> dict[str, Any]:
        """Weekly pacing view of a native account: fresh evidence, else its aged reading."""
        usable = self._account_quota(connection)
        if usable.get("windows"):
            return usable
        from .quota_reservation import ADMISSION_FRESHNESS_SECONDS
        aged = self._aged_account_reading(connection, now=time.time())
        # A reading no older than the contract was already judged above; never overrule that.
        return aged if aged and aged["reading_age_seconds"] > ADMISSION_FRESHNESS_SECONDS else usable

    def _liveness_upstream(self, binding: Mapping[str, Any],
                           connections: Mapping[str, Mapping[str, Any]]) -> str:
        """The upstream a stall cools down: the same identity as a limit-hit hold (#1522).

        A Magpie gateway binding is its upstream namespace on that gateway; any other
        binding is its recorded account, else its own connection.
        """
        from .resource_allowances import gateway_connection
        connection = connections.get(binding.get("connection_id"), {})
        account = connection.get("account_ref")
        if account:
            return f"account:{account}"
        from .routing_inputs import routing_group_id
        # A stall with no member evidence stays on the route, even if the
        # group currently lists a single possible account.
        refs = () if routing_group_id(binding.get("model_id")) else self._binding_account_refs(binding, connection)
        if gateway_connection(connection) and len(refs) == 1:
            return "account:" + next(iter(refs))
        namespace = _th()._upstream_namespace(binding)
        if namespace and gateway_connection(connection):
            return f"gateway:{binding.get('connection_id')}:{namespace}"
        return f"connection:{binding.get('connection_id')}"

    def _liveness_attempts(self) -> tuple[dict[str, str], dict[str, list[dict[str, Any]]]]:
        """Recent stall/success rows grouped by upstream: one indexed query per store change.

        Cached on the connection's change counter, so routing across every binding reads
        the task table once, and a new stall or success is seen by the next routing call.
        """
        from .quota_guard import PERSISTENT_FAULT_LOOKBACK_SECONDS
        conn = self._task_store._conn
        key = conn.total_changes
        cached = getattr(self, "_liveness_attempts_cache", None)
        if cached is not None and cached[0] == key and time.monotonic() - cached[1] < 30:
            return cached[2]
        connections = {c["connection_id"]: c for c in self._store.list_connections_public()}
        bindings = {b["binding_id"]: b for b in self._store.list_bindings_public()}
        upstreams = {ref: self._liveness_upstream(b, connections) for ref, b in bindings.items()}
        since = datetime.fromtimestamp(time.time() - PERSISTENT_FAULT_LOOKBACK_SECONDS,
                                       timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        grouped: dict[str, list[dict[str, Any]]] = {}
        by_binding: dict[str, list[dict[str, Any]]] = {}
        task_cols = {col[1] for col in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        has_created_at = "created_at" in task_cols
        has_id = "id" in task_cols
        select_fields = ["binding_ref", "status", "failure_classification", "failure_detail", "failure_at", "updated_at"]
        if has_id:
            select_fields.insert(0, "id")
        if has_created_at:
            select_fields.append("created_at")
        select_cols = ", ".join(select_fields)
        rows = conn.execute(
            f"SELECT {select_cols} FROM tasks "
            "WHERE updated_at >= ? AND status IN ('FAILED', 'READY_FOR_REVIEW', 'BLOCKED') AND binding_ref != ''",
            (since,),
        ).fetchall()
        phase_by_task: dict[str, str] = {}
        if has_id:
            failed_ids = [row["id"] for row in rows if row["status"] == "FAILED" and row["id"]]
            if failed_ids and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_events'"
            ).fetchone() is not None:
                for start in range(0, len(failed_ids), 500):
                    chunk = failed_ids[start:start + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    for ev in conn.execute(
                        f"SELECT task_id, metadata FROM task_events "
                        f"WHERE task_id IN ({placeholders}) "
                        f"AND type IN ('EXECUTOR_FINISHED', 'EXECUTOR_FAILED') "
                        f"AND metadata LIKE '%\"dispatch_phase\"%' "
                        f"ORDER BY seq ASC",
                        chunk,
                    ).fetchall():
                        try:
                            meta = json.loads(ev["metadata"] or "{}")
                        except (ValueError, TypeError):
                            continue
                        phase = meta.get("dispatch_phase") if isinstance(meta, dict) else None
                        if phase in {"pre_prompt", "post_prompt"}:
                            phase_by_task[ev["task_id"]] = phase
        for row in rows:
            upstream = upstreams.get(row["binding_ref"])
            if upstream is None:
                continue
            status, classification = row["status"], row["failure_classification"]
            if status == "BLOCKED":
                # A routing-retry-budget park hides the failed attempt it settled (#1871);
                # read it as that attempt, so it still counts as a route fault. A native
                # reviewer stall kept BLOCKED to preserve the unresolved-operation gate
                # also carries confirmed post-launch stall evidence (#1937). Other parks
                # are policy/blockers, never attempt evidence.
                if classification == "routing_retry_budget_exhausted":
                    attempt = _th()._parked_attempt_classification(row)
                    if not attempt:
                        continue
                    status, classification = "FAILED", attempt
                elif (classification == "blocked"
                      and (row["failure_detail"] or "").startswith(
                          ("model_review_completion_unknown:executor_stalled:",
                           "model_review_completion_unknown:server_stream_stalled:"))):
                    status, classification = "FAILED", (row["failure_detail"] or "").split(":", 2)[1]
                else:
                    continue
            try:
                at = datetime.fromisoformat((row["failure_at"] or row["updated_at"]).replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError, AttributeError):
                continue
            duration_seconds = None
            if has_created_at:
                try:
                    if row["created_at"]:
                        created_ts = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")).timestamp()
                        if at >= created_ts:
                            duration_seconds = at - created_ts
                except (KeyError, ValueError, TypeError, AttributeError):
                    duration_seconds = None
            task_id = row["id"] if has_id else ""
            entry = {"status": status, "failure_classification": classification,
                     "failure_detail": row["failure_detail"] or "", "at": at,
                     **({"dispatch_phase": phase_by_task[task_id]} if task_id and task_id in phase_by_task else {}),
                     **({"duration_seconds": duration_seconds} if duration_seconds is not None else {})}
            by_binding.setdefault(row["binding_ref"], []).append(entry)
            source = bindings.get(row["binding_ref"])
            members = self._group_failure_members(source, row["failure_detail"]) if source and status == "FAILED" else ()
            targets = {self._liveness_upstream(dict(source, model_id=m), connections) for m in members} or {upstream}
            for target in targets:
                grouped.setdefault(target, []).append(
                    {"status": status, "failure_classification": classification, "at": at})
        for attempts in grouped.values():
            attempts.sort(key=lambda item: item["at"], reverse=True)
        for attempts in by_binding.values():
            attempts.sort(key=lambda item: item["at"], reverse=True)
        now_mono = time.monotonic()
        self._liveness_attempts_cache = (key, now_mono, (upstreams, grouped))
        self._liveness_attempts_by_binding_cache = (key, now_mono, by_binding)
        return upstreams, grouped

    def _stall_rate_stats(self, binding: Mapping[str, Any], *, kind: str, now: float) -> dict[str, Any] | None:
        """7-day executed stall rate for one binding (#1937), reusing _liveness_attempts."""
        if kind not in {"code", "review"}:
            return None
        conn = getattr(getattr(self, "_task_store", None), "_conn", None)
        if conn is None or not hasattr(conn, "total_changes") or not callable(getattr(conn, "execute", None)):
            return None
        from .quota_guard import stall_rate_stats
        try:
            self._liveness_attempts()
        except Exception:  # noqa: BLE001 - optional history lookup must not break routing on partial schemas
            return None
        cached = getattr(self, "_liveness_attempts_by_binding_cache", None)
        by_binding = cached[2] if cached is not None else {}
        attempts = by_binding.get(binding["binding_id"], ())
        if not attempts:
            return None
        return stall_rate_stats(attempts, now=now, kind=kind)

    def _liveness_cooldown(self, binding: Mapping[str, Any]) -> dict[str, Any] | None:
        """The active liveness cool-down of the binding's upstream (#1596), or None."""
        from .quota_guard import liveness_cooldown
        from .routing_inputs import group_members, routing_group_id
        members = (group_members(binding.get("model_id"), self._routing_groups())
                   if routing_group_id(binding.get("model_id")) else ())
        upstreams, grouped = self._liveness_attempts()
        upstream = upstreams.get(binding["binding_id"])
        if upstream is None:
            return None
        now = time.time()
        hold = liveness_cooldown(grouped.get(upstream, ()), now=now)
        if members:
            connections = {c["connection_id"]: c for c in self._store.list_connections_public()}
            holds = [liveness_cooldown(grouped.get(self._liveness_upstream(
                dict(binding, model_id=m), connections), ()), now=now) for m in members]
            if all(holds):
                earliest = min(holds, key=lambda h: h["until"])
                if hold is None or earliest["until"] > hold["until"]:
                    hold = earliest
        return None if hold is None else hold | {"upstream": upstream}

    def _group_member_limit(self, connection, binding, members):
        """A refusal on one member and exhausted readings on the rest can close the group."""
        from .quota_guard import parse_time
        holds = {m: self._limit_hit_until(connection, dict(binding, model_id=m)) for m in members}
        deadlines = [t for t in holds.values() if t is not None]
        if not deadlines:
            return None  # The ordinary gateway check handles pure exhaustion.
        for member, until in holds.items():
            if until is not None:
                continue
            exhausted = self._gateway_upstream_exhausted(dict(binding, model_id=member), connection)
            if exhausted is None:
                return None
            reset = parse_time(exhausted.get("until"))
            if reset is not None:
                deadlines.append(reset)
        return min(deadlines)

    def _limit_hit_until(self, connection: Mapping[str, Any],
                         binding: Mapping[str, Any] | None = None) -> float | None:
        """When a run on this account last failed for quota, and the account has not reset since."""
        from .quota_guard import account_refusal_hold, limit_hit_until
        from .routing_inputs import binding_accounts, group_members, routing_group_id
        group_candidates = {}
        isolated_model = False
        group_route = False
        member_limit = None
        # A recorded account is shared by every connection naming it; an unbound login is only itself.
        account = connection.get("account_ref")
        connections = {c["connection_id"] for c in self._store.list_connections_public()
                       if c.get("account_ref") == account} if account else set()
        connections.add(connection.get("connection_id"))
        candidates = [b for b in self._bindings_snapshot() if b["connection_id"] in connections]
        from .resource_allowances import gateway_connection
        namespace = _th()._upstream_namespace(binding) if binding is not None and not account else ""
        if namespace and gateway_connection(connection):
            groups = self._routing_groups()
            model_id = str(binding.get("model_id") or "")
            members = group_members(model_id, groups)
            if members and not any(routing_group_id(m) for m in members):
                member_limit = self._group_member_limit(connection, binding, members)
            # The local Magpie gateway fronts many upstream accounts behind one connection.
            # One upstream's refusal holds only that upstream's models, never the whole
            # gateway (2026-11-14: one 429 on workbuddy held all ~169 Magpie models for an
            # hour). Any other connection is one account, whatever its model ids look like.
            if routing_group_id(model_id):
                # Group refusals without member attribution belong to this route only.
                group_route = True
                group_candidates = {b["binding_id"]: b for b in candidates if _th()._upstream_namespace(b) == namespace}
                candidates = []
            else:
                from .resource_allowances import account_windows_gate, model_entitlement
                providers = getattr(self, "_magpie_provider_accounts", {})
                refs = binding_accounts(model_id, providers)
                group_candidates = {b["binding_id"]: b for b in candidates if routing_group_id(b.get("model_id"))}
                candidates = [b for b in candidates if b["binding_id"] not in group_candidates and
                              (_th()._upstream_namespace(b) == namespace or
                               (refs and binding_accounts(b.get("model_id"), providers) == refs))]
                isolated_model = not account_windows_gate(
                    model_entitlement(model_id, self._resource_allowances(), now=time.time()))
                if isolated_model:
                    candidates = [b for b in candidates if b.get("model_id") == model_id]
        bindings = [b["binding_id"] for b in candidates] + list(group_candidates)
        if not bindings:
            return member_limit
        now = time.time()
        # Stated resets are bounded to seven days from the recorded failure,
        # never from a later admission check. Keep those older failures discoverable.
        since = datetime.fromtimestamp(now - 7 * 86400, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = self._task_store._conn.execute(
            "SELECT binding_ref, failure_classification, failure_detail, failure_reset_at, failure_at, updated_at "
            "FROM tasks "
            "WHERE status IN ('FAILED', 'BLOCKED') "
            "AND updated_at >= ? AND binding_ref IN ({}) ORDER BY updated_at DESC".format(",".join("?" * len(bindings))),
            (since, *bindings)).fetchall()
        quota = None
        holds = [] if member_limit is None else [member_limit]
        for row in rows:
            source = group_candidates.get(row["binding_ref"])
            attributed = ()
            if source is not None:
                attributed = self._group_failure_members(source, row["failure_detail"], groups)
                if group_route:
                    if attributed:
                        continue  # Already checked in member_limit, where failover is possible.
                elif isolated_model and set(attributed) != {model_id}:
                    continue
                elif not attributed or any(
                        _th()._upstream_namespace({"model_id": m}) != namespace and
                        (not refs or binding_accounts(m, providers) != refs) for m in attributed):
                    continue
            # Host refusals are not fresh account evidence.
            hold = account_refusal_hold(row["failure_classification"] or "", row["failure_detail"] or "")
            if hold is None:
                continue
            hit_at = datetime.fromisoformat((row["failure_at"] or row["updated_at"]).replace("Z", "+00:00")).timestamp()
            if hit_at > now:
                continue
            if quota is None:
                # Only the fresh observation may extend a hold; stale diagnostics never do.
                quota = self._account_quota(connection)
            stated = None
            try:
                reset = datetime.fromisoformat(row["failure_reset_at"].replace("Z", "+00:00"))
                if reset.utcoffset() is not None and hit_at < reset.timestamp() <= hit_at + 7 * 86400:
                    stated = reset.timestamp()
            except (ValueError, TypeError, OverflowError):
                pass
            if stated is not None and stated <= now:
                continue  # An expired stated failure cannot renew on a later quota window.
            if attributed:
                released = all(self._account_reset_released(
                    self._reset_account(connection, {"model_id": member}), member, hit_at, stated)
                    for member in attributed)
            else:
                released = self._quota_reset_released(row["binding_ref"], hit_at, stated)
            if released:
                continue  # The account's own readings show it reset after this refusal.
            if stated is not None:
                # Only exhausted windows may extend a stated account hold.
                from .quota_guard import parse_time
                resets = [stated]
                for window in quota.get("windows", ()):
                    used = window.get("used_percent")
                    remaining = window.get("remaining_percent")
                    if not ((type(used) in (int, float) and used >= 100)
                            or (type(remaining) in (int, float) and remaining == 0)):
                        continue
                    value = window.get("resets_at")
                    reset = float(value) if type(value) in (int, float) else parse_time(value)
                    if reset is not None and reset > hit_at:
                        resets.append(reset)
                holds.append(max(resets))
            elif hit_at >= now - 86400:
                holds.append(limit_hit_until(hit_at, quota, hold))
        until = max(holds, default=0)
        return until if until > now else None

    def _runnable_bindings(self) -> set[str]:
        """Bindings that could dispatch now: enabled, credential usable, executor ready (resolver rules)."""
        from ..model_access.resources import build_resource_view
        view = build_resource_view(self._store, dict)
        return {row["binding_id"] for item in view["resources"] if item["credential"]["configured"]
                for row in item["bindings"] if row["usable"]}

    def _record_quota_decision(self, entry: dict[str, Any]) -> None:
        log = getattr(self, "_quota_guard_log", None)
        if log is None:
            log = self._quota_guard_log = _th().collections.deque(maxlen=20)
        key = (entry.get("binding_id"), entry.get("decision"), entry.get("reason"))
        last = log[0] if log else None
        if last and (last.get("binding_id"), last.get("decision"), last.get("reason")) == key \
                and time.monotonic() - last.get("_logged", 0) < 120:
            return  # the same verdict from role resolution and from the run itself
        log.appendleft({"at": _th()._utc_now(), "_logged": time.monotonic(), **entry})

    def _quota_guarded(self, role: str, executor_id: str, binding_id: str,
                       roster: Mapping[str, Mapping[str, Any]], standins: Sequence[str] = ()) -> tuple[str, str]:
        """Move a role off an account whose quota cannot take the next task, before dispatch."""
        from .quota_guard import CONFIRMED_EXHAUSTION_REASONS, alternatives
        bindings = self._store.list_bindings_public()
        chosen = next((b for b in bindings if b["binding_id"] == binding_id), None)
        decision = self._quota_check(chosen) if chosen else None
        if not decision or decision["decision"] in {"ok", "error"}:
            return executor_id, binding_id  # no shortfall known: never move on a failed estimate
        entry = {"role": role, "binding_id": binding_id, "decision": decision["decision"],
                 "reason": decision["reason"], "window": decision.get("window"), "switched_to": None}
        if decision["decision"] == "switch":
            usable = {item["executor_id"] for item in self._store.list_executors_public() if item.get("operational")}
            usable &= self.ROLE_EXECUTORS.get(role, usable)
            runnable = self._runnable_bindings()
            for candidate in alternatives(role, chosen, bindings=bindings, roster=roster, usable_executors=usable,
                                          standins=standins):
                if candidate["binding_id"] not in runnable:
                    continue  # a stand-in that cannot run is worse than a warned run
                verdict = self._quota_check(candidate)
                # API keys have no window (None); a failed check is not "fits".
                if verdict is None or verdict["decision"] in {"ok", "warn"}:
                    self._record_quota_decision(entry | {"switched_to": candidate["binding_id"]})
                    return candidate["executor_id"], candidate["binding_id"]
            if decision["reason"] in CONFIRMED_EXHAUSTION_REASONS or decision["reason"] in {"predicted_insufficient", "quota_capacity", "account_quarantined"}:
                entry["decision"], entry["reason"] = "refuse", f"{decision['reason']}:no_alternative"
                self._record_quota_decision(entry)
                # Do not advertise an exhausted role as an executable route.
                prefix = "quota_exhausted" if decision["reason"] in CONFIRMED_EXHAUSTION_REASONS else "QUOTA_WAIT"
                raise _th().TaskStoreError(f"{prefix}:{decision['reason']}:no_alternative")
            entry["decision"], entry["reason"] = "warn", f"{decision['reason']}:no_alternative"
        self._record_quota_decision(entry)
        return executor_id, binding_id

    def _quota_guard_entries(self) -> list[dict[str, Any]]:
        return [{k: v for k, v in entry.items() if not k.startswith("_")}
                for entry in getattr(self, "_quota_guard_log", ())]

    # Roles whose work only some executors can do; a measured swap never leaves this set.
    ROLE_EXECUTORS = {"planner": frozenset({"claude_code", "codex", "opencode"})}

    def _usage_profiles(self) -> dict[str, dict[str, Any]]:
        """What each Binding was observed doing, for the unified resource view."""
        from .model_profiles import cached_agent_profiles
        return cached_agent_profiles(self._task_store)

    def _token_usage(self) -> dict[str, Any]:
        """Per-binding token counters normalized across OpenCode, Codex and Claude Code."""
        from .usage_ledger import binding_token_totals, task_token_records
        return _th()._cached(self, "_token_usage_cache", lambda: binding_token_totals(task_token_records(self._task_store)))

    def _subscription_quotas(self) -> dict[str, Any]:
        """Account windows as the official CLIs last reported them, keyed by native provider.

        With Magpie enabled the map also holds the reserved account and local-CLI
        keys from :meth:`_merge_magpie_quotas`; provider lookups are unchanged.
        """
        if os.environ.get("REVERSE_AGENT_SUBSCRIPTION_QUOTA") == "0":
            self._magpie_allowances = None  # quota reading off: no allowance is assumed either
            return {}
        from ..model_access.subscription_quota import claude_quota, codex_quota
        from .usage_ledger import latest_rate_limits

        def read() -> dict[str, Any]:
            bindings = self._store.list_bindings_public()
            connections = {item["connection_id"]: item for item in self._store.list_connections_public()}
            # Only runs on the Claude account itself; a relay run's notices are not about the subscription.
            account = [b["binding_id"] for b in bindings if b["executor_id"] == "claude_code"
                       and connections.get(b["connection_id"], {}).get("auth_method") == "external_cli_session"]
            # Official numbers first; the local CLI logs fill in what they do not say.
            local = {"codex": codex_quota(),
                     "claude-code": claude_quota(latest_rate_limits(self._task_store, account))}
            return self._merge_magpie_quotas(local)
        return _th()._cached(self, "_subscription_quota_cache", read)

    def _should_refresh_magpie_quotas(self, snapshot: Mapping[str, Any], *, now: float) -> bool:
        accounts = snapshot.get("accounts") if snapshot.get("status") == "available" else None
        if not isinstance(accounts, list) or not accounts:
            return False
        try:
            paced = set(self._weekly_pace_policy().get("providers", ()))
        except (AttributeError, OSError, ValueError):
            paced = {"codex", "claude"}
        if not paced:
            return False
        from ..model_access.quota_forecast import parse_time
        for item in accounts:
            if not isinstance(item, Mapping) or item.get("provider") not in paced:
                continue
            obs = parse_time(item.get("observed_at"))
            if item.get("state") in {"STALE", "UNDATED"} or obs is None or (now - obs) > _th().GATEWAY_PACE_MAX_AGE_SECONDS / 2:
                return True
        return False

    def _merge_magpie_quotas(self, local: dict[str, Any]) -> dict[str, Any]:
        """Magpie's fresh subscription windows win over the local CLI logs, when enabled.

        Delegates the (additive) merge to
        :func:`multi_account.status.merge_account_quotas`, which keeps the legacy
        provider-keyed entries and additionally preserves every observed account
        under its own ``account_ref`` key — fixing the prior loss of a second
        real account per provider. The change is additive and never removes a key.
        """
        from ..model_access.magpie import fetch_magpie_snapshot, magpie_enabled
        from ..model_access.subscription_quota import magpie_account_quotas, magpie_quota_windows
        if not magpie_enabled(os.environ):
            self._magpie_allowances = None
            return local
        magpie_url = os.environ.get("REVERSE_AGENT_MAGPIE_URL", "http://127.0.0.1:3425")
        try:
            snapshot = fetch_magpie_snapshot(magpie_url)
        except Exception:  # noqa: BLE001 - a failed observation must not block dispatch
            self._magpie_allowances = None  # no reading now: no allowance is assumed
            return local
        now_wall = time.time()
        last_active = getattr(self, "_magpie_last_active_refresh", -1e9)
        if (time.monotonic() - last_active >= _th().MAGPIE_QUOTA_REFRESH_COOLDOWN_SECONDS
                and self._should_refresh_magpie_quotas(snapshot, now=now_wall)):
            self._magpie_last_active_refresh = time.monotonic()
            try:
                refreshed = fetch_magpie_snapshot(magpie_url, timeout=8.0, refresh=True)
                if isinstance(refreshed, Mapping) and refreshed.get("status") == "available":
                    snapshot = refreshed
            except Exception:  # noqa: BLE001 - keep the cached snapshot when active refresh fails
                pass
        try:
            from .resource_allowances import read_allowances
            self._magpie_allowances = read_allowances(snapshot, now=time.time())
        except Exception:  # noqa: BLE001 - allowances only add preferences; none is the safe default
            self._magpie_allowances = None
        self._observe_quota_resets(snapshot)
        magpie = magpie_quota_windows(snapshot)
        merged = dict(local)
        for key, quota in magpie.items():
            if isinstance(local.get(key), Mapping) and not _th()._external_quota(local[key]):
                merged[_th()._LOCAL_CLI_KEY + key] = local[key]  # the machine-local fallback stays distinct
            merged[key] = quota
        # Every identified account keeps its own windows; a repeated identity is
        # conflicting and contributes no account evidence.
        accounts = snapshot.get("accounts") if isinstance(snapshot, Mapping) else None
        if isinstance(accounts, list):
            refs = [a.get("account_ref") for a in accounts if isinstance(a, Mapping)]
            providers: dict[str, list[str]] = {}
            for item in accounts:
                if (isinstance(item, Mapping) and isinstance(item.get("provider"), str)
                        and isinstance(item.get("account_ref"), str) and item["account_ref"]):
                    providers.setdefault(item["provider"], []).append(item["account_ref"])
            self._magpie_provider_accounts = providers
            # The parsed readings themselves, for weekly pacing of a gateway upstream.
            self._magpie_account_readings = {
                item["account_ref"]: item for item in accounts
                if isinstance(item, Mapping) and isinstance(item.get("account_ref"), str) and item["account_ref"]
                and refs.count(item["account_ref"]) == 1}
            for ref, quota in magpie_account_quotas(snapshot).items():
                if refs.count(ref) == 1:
                    merged[_th()._MAGPIE_ACCOUNT_KEY + ref] = quota
        return merged

    def _resource_allowances(self, *, refresh: bool = True) -> dict[str, Any]:
        """Magpie's model allowances and expiring credits (#1471) from the latest reading.

        ``refresh`` reads through the shared quota cache (at most one Magpie call per
        cache period); a forecast only reuses what the last reading found.
        """
        if refresh:
            try:
                self._subscription_quotas()
            except Exception:  # noqa: BLE001 - no reading means no allowance, never a failure
                pass
        found = getattr(self, "_magpie_allowances", None)
        return found if isinstance(found, dict) else {}

    def _claude_reset_quota_recheck(self) -> None:
        # Read-only official CLI telemetry; never change entitlement/limits.
        # Invalidate any minute-old presentation cache after public notice.
        self._subscription_quota_cache = None
        self._subscription_quotas()

    def _claude_reset_status(self) -> dict[str, Any]:
        watcher = self._claude_reset_watcher
        if watcher is None:
            return {"provider": "claude-code", "enabled": False, "status": "UNKNOWN", "reason": "monitor_disabled"}
        return {"enabled": True, **watcher.snapshot()}

    def _prefer_measured_pairing(self, role: str, executor_id: str, binding_id: str) -> tuple[str, str]:
        """Same model, another executor: let real outcomes pick the pairing that works better."""
        from .model_profiles import best_pairing, cached_agent_profiles
        bindings = {item["binding_id"]: item for item in self._store.list_bindings_public()}
        chosen = bindings.get(binding_id)
        if chosen is None:
            return executor_id, binding_id
        ready = {item["executor_id"] for item in self._store.list_executors_public() if item.get("operational")}
        ready &= self.ROLE_EXECUTORS.get(role, ready)
        siblings = [item["binding_id"] for item in bindings.values()
                    if item["binding_id"] != binding_id and item.get("enabled") and not item.get("dispatch_block")
                    and item["connection_id"] == chosen["connection_id"] and item["model_id"] == chosen["model_id"]
                    and item["executor_id"] in ready]
        if not siblings:
            return executor_id, binding_id
        picked = best_pairing(cached_agent_profiles(self._task_store), binding_id, siblings)
        return bindings[picked]["executor_id"], picked
