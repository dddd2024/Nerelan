"""One read model of the account pool, refreshed off the dispatch path.

Perception, cooldowns, scores and the routing policy already exist; this module
joins them into the single view operators and the web client read, and runs the
alert rules on it. It has its own thread on purpose: an alert about a stuck
coordinator cannot depend on the coordinator's tick.

It is strictly read-only. A snapshot read here is diagnostic and never reaches
``platform_quota_observations``, which stays hard-admission evidence, and it
never calls a model or writes account state.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Optional

from ...model_access.codex_reset_signals import MAX_CLOCK_SKEW, MAX_FEED_AGE, _parse_time
from ...model_access.subscription_quota import magpie_route_provider
from .alerts import AlertLedger, epoch_seconds, evaluate_alerts, jsonl_sink
from .config import MultiAccountConfig
from .status import AccountHealth, AccountStatus, MultiAccountStatusMonitor

_logger = logging.getLogger(__name__)

USABLE = (AccountHealth.HEALTHY, AccountHealth.DEGRADED)
_PUBLIC_POST = re.compile(r"https://x\.com/thsottiaux/status/[0-9]{10,25}")
_PUBLIC_MODEL = re.compile(r"gpt-[0-9]+(?:\.[0-9]+)*(?:-(?:astra|sol|luna))?")
_PUBLIC_OFFER_LIMIT = 20
_PUBLIC_MODEL_LIMIT = 8


def _offer_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        return _parse_time(value)
    except ValueError:
        return None


def _public_offer(lead: Any) -> dict[str, Any] | None:
    if not isinstance(lead, Mapping):
        return None
    url, published = lead.get("source_url"), lead.get("published_at")
    kind, models = lead.get("kind"), lead.get("models_mentioned")
    if (not isinstance(url, str) or len(url) > 64 or not _PUBLIC_POST.fullmatch(url)
            or kind not in ("usage_multiplier", "price_or_credit_change")
            or _offer_timestamp(published) is None or not isinstance(models, (tuple, list))):
        return None
    models = models[:_PUBLIC_MODEL_LIMIT]
    if any(not isinstance(name, str) or len(name) > 40 or not _PUBLIC_MODEL.fullmatch(name) for name in models):
        return None
    return {"source_url": url, "published_at": published, "kind": kind, "models_mentioned": list(models)}


# Route provider (as magpie_route_provider names it) -> executor id the pacing policy names.
_PACED_EXECUTOR = {"codex": "codex", "claude-code": "claude_code"}


def pace_state(status: AccountStatus, pace: Optional[Mapping[str, Any]], now: float,
               drain_since: Optional[float] = None,
               *, drain_expected_at: Optional[float] = None,
               drain_assumed: bool = True,
               drain_consecutive: bool = False) -> Optional[dict[str, Any]]:
    """The weekly pacing line for this account, with the router's rule.

    ``held_until`` is an estimate for a typical task: routing uses each task's
    own need, the display the uncalibrated 3 points. An announced Codex reset
    (``drain_since`` is its announcement time) lifts the hold here too, unless
    this account's week already reflects that reset, using the router's rule.
    """
    from ..model_router import (WEEK_SECONDS, _window_renewed_since, active_reserve,
                                 weekly_pace_decision, weekly_pace_penalty)
    executor = _PACED_EXECUTOR.get(magpie_route_provider(status.provider) or "")
    weekly = next((w for w in status.windows if w.window in {"7 days", "weekly", "7d", "week"}
                   and w.used_percent is not None and w.resets_at is not None and not w.reset_passed), None)
    if not pace or not pace.get("enabled") or executor not in pace.get("executors", ()) or weekly is None:
        return None
    candidate = {"executor_id": executor, "cost_class": "subscription",
                 "weekly_headroom": 1 - weekly.used_percent / 100, "weekly_resets_at": weekly.resets_at}
    elapsed = min(1., max(0., (now - (weekly.resets_at - WEEK_SECONDS)) / WEEK_SECONDS))
    draining = (executor == "codex" and drain_since is not None
                and not _window_renewed_since(
                    candidate, drain_since, drain_expected_at,
                    assumed=drain_assumed, consecutive=drain_consecutive,
                ))
    hold, cause = weekly_pace_decision(candidate, now=now, pace=pace)
    soft_ahead = (not draining) and cause == "ahead_of_pace" and bool(pace.get("soft_pacing", True))
    return {"used": weekly.used_percent / 100,
            # Same reading as the Magpie panel's "配速 +20%": spend minus elapsed share of the week.
            "deviation": weekly.used_percent / 100 - elapsed,
            "line": min(1 - active_reserve(pace, resets=weekly.resets_at, now=now), elapsed + float(pace.get("slack", .1))),
            "held_until": None if (draining or soft_ahead) else hold,
            "soft_penalty": weekly_pace_penalty(candidate, now=now, pace=pace) if soft_ahead else 0.0,
            "draining": draining,
            "resets_at": weekly.resets_at}


def account_row(status: AccountStatus, *, cooldown: Optional[Mapping[str, Any]],
                score: Optional[Mapping[str, Any]], now: float,
                pace: Optional[Mapping[str, Any]] = None, drain_since: Optional[float] = None,
                drain_expected_at: Optional[float] = None, drain_assumed: bool = True,
                drain_consecutive: bool = False) -> dict[str, Any]:
    active = bool(cooldown) and float(cooldown.get("until") or 0) > now
    return {
        **status.public_view(),
        # False means the account is observed only: no route here claims its
        # provider, so its windows never reach quota admission.
        "admission_evidence": magpie_route_provider(status.provider) is not None,
        "cooldown": dict(cooldown) if active else None,
        "score": dict(score) if score else None,
        "dispatchable": status.health in USABLE and not active,
        "weekly_pace": pace_state(status, pace, now, drain_since,
                                  drain_expected_at=drain_expected_at, drain_assumed=drain_assumed,
                                  drain_consecutive=drain_consecutive),
    }


def window_renews(control_store: Any, window: Any) -> bool:
    """Whether a standing policy will succeed this window when it expires."""
    policy = control_store.standing_window(window.policy_id)
    if not policy or policy.get("status") != "ACTIVE":
        return False
    until, expires = epoch_seconds(policy.get("renew_until")), epoch_seconds(window.expires_at)
    return until is not None and expires is not None and until > expires


def _summary(rows: list[dict[str, Any]], statuses: Iterable[AccountStatus],
             cooldowns: Mapping[str, Any]) -> dict[str, Any]:
    summary = MultiAccountStatusMonitor.health_summary(statuses)
    return {
        **summary,
        "dispatchable_accounts": sum(1 for row in rows if row["dispatchable"]),
        # From the registry: a cooldown can name a ref no observed account has.
        "cooling_accounts": len(cooldowns),
    }


class PoolMonitor:
    """Latest pool view plus alert state; every source is injected."""

    def __init__(self, *, config: MultiAccountConfig,
                 fetch_snapshot: Callable[[], Optional[Mapping[str, Any]]],
                 stored_statuses: Callable[[], list[AccountStatus]],
                 runtime_status: Callable[[], Mapping[str, Any]],
                 brain: Callable[[], Any],
                 persist_alerts: bool = False,
                 weekly_pace: Callable[[], Optional[Mapping[str, Any]]] = lambda: None,
                 reset_signal: Callable[[], Optional[Mapping[str, Any]]] = lambda: None,
                 quota_resets: Callable[[], list[Mapping[str, Any]]] = lambda: [],
                 health_audit_provider: Callable[[], Optional[Mapping[str, Any]]] = lambda: None,
                 health_audit_interval_seconds: float = 3600.0,
                 clock: Callable[[], float] = time.time) -> None:
        self._config = config
        self._quota_resets = quota_resets
        self._reset_signal = reset_signal
        self._weekly_pace = weekly_pace
        self._health_audit_provider = health_audit_provider
        self._health_audit_interval_seconds = max(0.0, float(health_audit_interval_seconds))
        self._fetch_snapshot = fetch_snapshot
        self._stored_statuses = stored_statuses
        self._runtime_status = runtime_status
        self._brain = brain
        self._clock = clock
        sink = None
        if persist_alerts:
            from .notify import chain, toast_sink
            sink = chain(jsonl_sink(config.alert_log_path, max_bytes=config.alert_log_max_bytes,
                                    backups=config.alert_log_backups),
                         toast_sink() if config.alert_notify == "toast" else None)
        self._ledger = AlertLedger(sink)
        self._lock = threading.Lock()
        self._view: Optional[dict[str, Any]] = None
        self._view_at = 0.0
        self._offer_source: tuple[str, str] | None = None
        self._progress: Optional[tuple[int, float]] = None
        self._last_refresh: Optional[float] = None
        self._last_statuses: list[AccountStatus] = []
        self._last_statuses_at: Optional[float] = None
        self._last_cooldowns: dict[str, Any] = {}
        self._last_ledger: tuple[dict[str, Any], ...] = ({}, {}, {})
        self._last_runtime: dict[str, Any] = {}
        self._last_health_audit: Optional[dict[str, Any]] = None
        self._last_health_audit_at: Optional[float] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _perceive(self) -> tuple[str, list[AccountStatus]]:
        try:
            snapshot = self._fetch_snapshot()
        except Exception:  # noqa: BLE001 - transport text may carry private detail
            return "unavailable", []
        if snapshot is None:
            statuses = self._stored_statuses()
            return ("observations" if statuses else "none"), statuses
        if snapshot.get("status") != "available":
            return "unavailable", []
        return "magpie", MultiAccountStatusMonitor(self._config, clock=self._clock).diagnose(snapshot)

    def _cooldowns(self, now: float) -> tuple[dict[str, Any], bool]:
        """Active cooldowns from the in-memory registry, independent of the ledger.

        A failed read falls back to the last good one, but expiry still applies:
        a remembered quarantine must end when its time is up.
        """
        try:
            brain = self._brain()
            with getattr(brain, "_feedback_lock", nullcontext()):
                self._last_cooldowns = {ref: brain.cooldowns.get(ref).to_state()
                                        for ref in brain.cooldowns.active_map(now=now)}
            return self._last_cooldowns, True
        except Exception:  # noqa: BLE001 - feedback is optional; perception still reports
            return {ref: item for ref, item in self._last_cooldowns.items()
                    if float(item.get("until") or 0) > now}, False

    def _ledger_reads(self) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], bool]:
        """Scores, routing and policy; the last good read if the ledger is unreadable."""
        try:
            brain = self._brain()
            self._last_ledger = (brain.account_scores(), brain.routing(), brain.account_policy_view())
            fresh = True
        except Exception:  # noqa: BLE001
            fresh = False
        scores, routing, policy = self._last_ledger
        return scores, routing, policy, fresh

    def _codex_public_observations(
        self,
    ) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]], tuple[str, str] | None]:
        """Use one read of the watcher for the reset and public offer views."""
        try:
            signal = self._reset_signal() or {}
        except Exception:  # noqa: BLE001
            return None, [], None
        if not isinstance(signal, Mapping):
            return None, [], None
        offer_status = signal.get("offer_status")
        leads = signal.get("offer_leads") if offer_status != "STALE" else None
        offers = [dict(lead) for lead in leads if isinstance(lead, Mapping)] if isinstance(leads, list) else []
        checked = signal.get("offer_checked_at")
        offer_source = None
        if _offer_timestamp(checked) is not None:
            if offer_status == "STALE":
                offer_source = ("STALE", checked)
            elif offer_status == "FRESH" and isinstance(leads, list) and (not leads or offers):
                offer_source = ("FRESH", checked)
        if signal.get("state") not in {"PLAN_ONLY", "REFRESH_QUOTA"}:
            return None, offers, offer_source
        return {key: signal.get(key) for key in
                ("state", "expected_reset_at", "source_url", "assumed", "announced_at")}, offers, offer_source

    def _recent_resets(self) -> list[dict[str, Any]]:
        """Resets seen in account readings, newest first."""
        try:
            return [dict(event) for event in self._quota_resets()]
        except Exception:  # noqa: BLE001
            return []

    def _aged_statuses(self, now: float) -> list[AccountStatus]:
        """Last known rows; past the freshness budget they stop claiming health."""
        age = now - self._last_statuses_at if self._last_statuses_at is not None else 0.0
        if age <= self._config.observation_freshness_seconds:
            return self._last_statuses
        return [status.model_copy(update={"health": AccountHealth.STALE, "freshness_age": age})
                for status in self._last_statuses]

    def _stalled_seconds(self, coordinator: Mapping[str, Any], now: float) -> Optional[float]:
        """Seconds without a finished tick while the coordinator claims to run."""
        ticks = coordinator.get("ticks")
        # A long gap between observations means the host slept: nobody was
        # running, so that time says nothing about the coordinator.
        slept = (self._last_refresh is not None
                 and now - self._last_refresh > self._config.alert_interval_seconds * 3)
        self._last_refresh = now
        if coordinator.get("lifecycle") != "RUNNING" or not isinstance(ticks, int):
            self._progress = None
            return None
        if slept or self._progress is None or self._progress[0] != ticks:
            self._progress = (ticks, now)
        return now - self._progress[1]

    def refresh(self) -> dict[str, Any]:
        """Run one observation. Never raises: a monitor must outlive its sources."""
        now = self._clock()
        source, statuses = self._perceive()
        # One failed read is not news about the accounts: keep the last known
        # rows, so their alerts neither resolve nor re-raise on a transport blip.
        if source == "unavailable":
            statuses = self._aged_statuses(now)
        else:
            self._last_statuses, self._last_statuses_at = statuses, now
        cooldowns, cooldowns_fresh = self._cooldowns(now)
        scores, routing, policy, ledger_fresh = self._ledger_reads()
        try:
            pace = self._weekly_pace()
        except Exception:  # noqa: BLE001 - a bad Owner file must not blank the view
            pace = None
        codex_reset, codex_offer_leads, offer_source = self._codex_public_observations()
        resets = self._recent_resets()
        drain_since = None
        drain_expected_at = None
        drain_assumed = True
        drain_consecutive = False
        if (codex_reset and codex_reset.get("state") == "PLAN_ONLY"
                and (epoch_seconds(codex_reset.get("expected_reset_at")) or 0) > now):
            # Without an announcement time routing cannot tell a renewed week either.
            drain_since = epoch_seconds(codex_reset.get("announced_at")) or now
            drain_expected_at = epoch_seconds(codex_reset.get("expected_reset_at"))
            drain_assumed = codex_reset.get("assumed") is not False
            drain_consecutive = bool(codex_reset.get("consecutive", False))
        rows = [account_row(status, cooldown=cooldowns.get(status.account_ref), pace=pace,
                            drain_since=drain_since, drain_expected_at=drain_expected_at,
                            drain_assumed=drain_assumed, drain_consecutive=drain_consecutive,
                            score=scores.get(status.account_ref), now=now)
                for status in statuses]
        rows.sort(key=lambda row: (not row["dispatchable"], -(row["headroom_pct"] or 0), row["account_ref"]))
        pool = {"source": source, "accounts": rows, "cooldowns": cooldowns,
                "feedback_fresh": cooldowns_fresh and ledger_fresh}
        try:
            runtime = dict(self._runtime_status())
            self._last_runtime = runtime
        except Exception:  # noqa: BLE001
            runtime = {**self._last_runtime, "stale": True}
        with self._lock:
            stalled = self._stalled_seconds(runtime.get("coordinator") or {}, now)
            health_audit = self._refresh_health_audit(now)
            audit_age = (
                max(0.0, now - self._last_health_audit_at)
                if health_audit is not None and self._last_health_audit_at is not None
                else None
            )
            audit_stale = bool(
                audit_age is not None
                and self._health_audit_interval_seconds > 0
                and audit_age > self._health_audit_interval_seconds * 2.0
            )
            self._ledger.observe(evaluate_alerts(pool, runtime, self._config, now=now,
                                                 stalled_seconds=stalled,
                                                 health_audit=health_audit,
                                                 health_audit_stale=audit_stale,
                                                 health_audit_age_seconds=audit_age), now=now)
            view = {
                "observed_at": now,
                "source": source,
                "summary": _summary(rows, statuses, cooldowns),
                "accounts": rows,
                "routing": routing,
                "policy": policy,
                "budget": runtime.get("budget") or None,
                "codex_reset": codex_reset,
                "codex_offer_leads": codex_offer_leads,
                "quota_resets": resets,
                "health_audit": health_audit,
                "health_audit_age_seconds": audit_age,
                "health_audit_stale": audit_stale,
                "alerts": {"active": self._ledger.active(), "recent": self._ledger.recent()},
                "monitoring": self._thread is not None,
            }
            self._view, self._view_at = view, now
            self._offer_source = offer_source
        return view

    def _refresh_health_audit(self, now: float) -> Optional[dict[str, Any]]:
        if (self._last_health_audit_at is not None
                and now - self._last_health_audit_at < self._health_audit_interval_seconds):
            return self._last_health_audit
        try:
            report = self._health_audit_provider()
        except Exception:  # noqa: BLE001 - a failing audit read must not blank the pool view
            return self._last_health_audit
        if isinstance(report, Mapping):
            self._last_health_audit = dict(report)
            self._last_health_audit_at = now
        elif self._last_health_audit is None:
            self._last_health_audit_at = now
        return self._last_health_audit

    def cached_public_offer_watch(self) -> dict[str, Any]:
        """Project only public evidence from the cache, without refreshing it."""
        unknown = {"state": "UNKNOWN", "checked_at": None, "leads": []}
        if not self._lock.acquire(blocking=False):
            return unknown
        try:
            return self._cached_public_offer_watch_locked()
        finally:
            self._lock.release()

    def _cached_public_offer_watch_locked(self) -> dict[str, Any]:
        unknown = {"state": "UNKNOWN", "checked_at": None, "leads": []}
        if self._view is None or self._offer_source is None:
            return unknown
        offer_status, checked_at = self._offer_source
        checked = _offer_timestamp(checked_at)
        if checked is None:
            return unknown
        age = datetime.fromtimestamp(self._clock(), timezone.utc) - checked
        if age < -MAX_CLOCK_SKEW:
            return unknown
        if offer_status == "STALE" or age > MAX_FEED_AGE:
            return {"state": "STALE", "checked_at": checked_at, "leads": []}
        cached = self._view["codex_offer_leads"]
        leads = [item for lead in cached[:_PUBLIC_OFFER_LIMIT] if (item := _public_offer(lead)) is not None]
        state = "UNKNOWN" if cached and not leads else "FRESH"
        return {"state": state, "checked_at": checked_at, "leads": leads}

    def _accounts_view_locked(self) -> dict[str, Any]:
        # Monitor liveness and source freshness differ. Project the same source
        # as Supervisor under the same lock, retaining the Accounts lead fields.
        assert self._view is not None
        watch = self._cached_public_offer_watch_locked()
        leads = []
        if watch["state"] == "FRESH":
            leads = [lead for lead in self._view["codex_offer_leads"][:_PUBLIC_OFFER_LIMIT]
                     if lead.get("verification") == "unverified" and _public_offer(lead) is not None]
        return {**self._view, "codex_offer_leads": leads, "codex_offer_status": watch["state"],
                "codex_offer_checked_at": watch["checked_at"]}

    def view(self) -> dict[str, Any]:
        """Cached view; refreshed here only when no monitor thread keeps it fresh."""
        with self._lock:
            if self._view is not None and (self._thread is not None
                                          or self._clock() - self._view_at < self._config.alert_interval_seconds):
                return self._accounts_view_locked()
        self.refresh()
        with self._lock:
            return self._accounts_view_locked()

    def _run(self) -> None:
        # Wait first: the host is still starting its coordinator at thread start.
        while not self._stop.wait(self._config.alert_interval_seconds):
            try:
                self.refresh()
            except Exception:  # noqa: BLE001
                _logger.exception("multi_account_pool_refresh_failed")

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="multi-account-pool-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5)
        self._ledger.close()
