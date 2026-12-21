"""Combined trusted host for Platform V1.

A single Python process that exposes:
  - Model Control API on 127.0.0.1:8765
  - Task API on 127.0.0.1:8766

Both services share a single :class:`~reverse_agent.model_access.store.
ModelProfileStore`, and the Task API is wired to a
:class:`~reverse_agent.model_access.credential_relay.
CredentialRelayManager` so that api_key Bindings obtain execution-scoped
leases before OpenCode launch.

No DB, no management API, no plugin system, no model catalog.  Only the
existing public GET/PUT/DELETE routes on both ports, plus the private
credential relay used internally during execution.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
import collections
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time
from typing import Any, Mapping

from ..model_access.exclusive_server import ExclusiveThreadingHTTPServer
from ..model_access.contracts import NATIVE_CLI_PROVIDERS, NATIVE_CODEX_CATALOG_BLOCKED, ExecutionSnapshot
from ..model_access.credential_relay import (
    CredentialRelayManager,
    ExecutionLease,
    _normalize_model_id,
)
from ..model_access.os_vault import default_vault_adapter
from ..model_access.account_auth import AccountAuthManager, ServerFactory
from ..model_access.service import _handler_factory as _model_control_handler_factory
from ..model_access.store import ModelProfileStore
from ..agent_cli_detection import detect_agent_clis
from .github_adapter import LiveGitHubAdapter
from .opencode_executor import (
    ExecutionLeaseHandle,
    execute_opencode_auth_list_probe,
    start_opencode_account_auth_server,
)
from .run_store import TaskStore, TaskStoreError
from .task_runtime import ExecutorRouter
from .task_service import _handler_factory as _task_handler_factory
from .task_service import validate_bind_host
from .task_service import _configured_autonomy
from .task_service import _default_task_db_path, _ensure_db_path, adopt_legacy_task_store
from .durable_execution import DurableExecutionService
from .autonomy import AutonomyService
from .capability_registry import CapabilityRegistry
from .control_store import CatalogQuotaAdmission, PlatformControlStore
from .goal_service import GoalService
from .goal_source_issue import GoalSourceIssues
from .publication_controller import PublicationController
from .unattended_coordinator import UnattendedCoordinator
from .local_client_session import LocalClientSession
from .remote_jobs import configured_broker



def _upstream_namespace(binding: Mapping[str, Any] | None) -> str:
    """The upstream a gateway binding routes to: ``trae-cn`` for ``trae-cn/glm-5.2``, else "".

    Group namespaces are fallback route identifiers; member accounts decide holds.
    """
    from .routing_inputs import upstream_namespace
    return upstream_namespace((binding or {}).get("model_id"))


# Rows the availability replay reads as the binding working (see _routing_availability).
_SUCCESS_EVIDENCE_CLASSES = frozenset({"MODEL_REFUSED", "deterministic_validation_failure"})


def _provider_model_refusal(row: Mapping[str, Any]) -> str | None:
    """The upstream's refusal of the model this attempt recorded, else None (#1945).

    A ``MODEL_UNAVAILABLE:<marker>`` class says so already; any other failed attempt
    counts only when its detail is a provider 4xx naming the model. A class the replay
    reads as success evidence never counts.
    """
    from .model_availability import (MODEL_REFUSAL_CODES, availability_error, executor_failure_detail,
                                     model_refusal_error)
    classification = row["failure_classification"] or ""
    if row["status"] not in {"FAILED", "BLOCKED"} or classification in _SUCCESS_EVIDENCE_CLASSES:
        return None
    if classification == "MODEL_UNAVAILABLE" or classification.startswith("MODEL_UNAVAILABLE:"):
        # Execution stores the classified marker either in the class or, for a bare
        # MODEL_UNAVAILABLE, as the row's detail (durable_execution's availability check).
        marker = availability_error(classification) or availability_error(row["failure_detail"] or "")
        if marker in MODEL_REFUSAL_CODES:
            return marker
        return None
    # Only an execution failure's detail is the provider's answer; a review's findings or a
    # test's output may quote one (review of 537d2124).
    if row["status"] != "FAILED" or not executor_failure_detail(classification):
        return None
    return model_refusal_error(row["failure_detail"] or "")


# A planner binding that failed this many times in a row (no plan in between) for a
# reason of its own is held UNAVAILABLE for PLANNER_REPEAT_TTL_SECONDS (#1300). One
# failure may be bad luck; the planner otherwise re-picks the same cheapest binding
# every round (2026-12-10: 15 rounds on a group member answering
# ResourcePoolNoMatchingBinding). The hold expires, so the binding is tried again.
PLANNER_REPEAT_FAILURES = 2
PLANNER_REPEAT_TTL_SECONDS = 6 * 3600
PLANNER_REPEAT_REASON = "planner_repeated_failure"
# Planner failures that are the binding's own: the executor ran (or refused to run)
# the chosen model. Plan-text, Goal and repository-preparation errors never count.
_PLANNER_BINDING_PREFIXES = ("codex_", "claude_code_", "opencode_")
_PLANNER_BINDING_CODES = frozenset({"executor_nonzero", "MODEL_UNAVAILABLE", "auth_provider_route_failure",
                                    "model_provider_unavailable"})
PLANNER_HISTORY_ROWS = 500


def _planner_binding_failure(error: str) -> bool:
    from .agent_planner import is_transient_planner_error
    code = (error or "").removeprefix("agent_planner_error:").split(":", 1)[0]
    return ((code in _PLANNER_BINDING_CODES or code.startswith(_PLANNER_BINDING_PREFIXES))
            and not is_transient_planner_error(error))


def _iso_epoch(value: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _epoch_iso(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _planner_history_rows(conn: Any) -> dict[str, list[dict[str, Any]]]:
    """Planner attempts as availability evidence, oldest first per binding (#1300).

    Reads only the newest PLANNER_HISTORY_ROWS attempts. A plan counts as a
    verified request. Walking back from the newest attempt to the latest plan,
    PLANNER_REPEAT_FAILURES binding failures yield one failure row (class
    PLANNER_REPEAT_REASON); other failures (transient, plan text, Goal) neither
    count nor break the run. The run follows insertion order (row id). Each
    attempt is stamped when it ended (``settled_at``); a row written before that
    column existed uses its start, never an estimate.
    """
    try:
        rows = conn.execute(
            "SELECT * FROM (SELECT * FROM platform_goal_planning_usage ORDER BY id DESC LIMIT ?) "
            "WHERE binding_ref != '' AND status IN ('PLANNED', 'FAILED') ORDER BY id",
            (PLANNER_HISTORY_ROWS,)).fetchall()
    except sqlite3.Error:
        return {}
    attempts: dict[str, list[tuple[str, str, float]]] = {}
    for row in rows:
        stamp = _iso_epoch(row["settled_at"] if "settled_at" in row.keys() and row["settled_at"]
                           else row["created_at"])
        if stamp is None:
            continue
        attempts.setdefault(row["binding_ref"], []).append((row["status"], row["error"] or "", stamp))
    result: dict[str, list[dict[str, Any]]] = {}
    for binding_ref, items in attempts.items():
        out: list[dict[str, Any]] = []
        last_ok = max((i for i, item in enumerate(items) if item[0] == "PLANNED"), default=-1)
        if last_ok >= 0:
            out.append({"binding_ref": binding_ref, "status": "COMPLETED", "failure_classification": "",
                        "failure_detail": "", "updated_at": _epoch_iso(items[last_ok][2])})
        streak = [item for item in items[last_ok + 1:] if _planner_binding_failure(item[1])]
        if len(streak) >= PLANNER_REPEAT_FAILURES:
            out.append({"binding_ref": binding_ref, "status": "FAILED", "failure_classification": PLANNER_REPEAT_REASON,
                        "failure_detail": streak[-1][1][:200], "updated_at": _epoch_iso(streak[-1][2])})
        if out:
            result[binding_ref] = out
    return result


def _parked_attempt_classification(row: Mapping[str, Any]) -> str:
    """The failed attempt's own class behind a routing-retry-budget park (#1871).

    Parking overwrites the row's ``failure_classification`` with
    ``routing_retry_budget_exhausted``; the decision dict recorded in
    ``failure_detail`` (and the MODEL_SELECTION_FAILED event) keeps the attempt's
    own class, e.g. ``MODEL_UNAVAILABLE:model_not_supported``.
    """
    try:
        decision = json.loads(row["failure_detail"] or "")
    except (KeyError, TypeError, ValueError):
        return ""
    if not isinstance(decision, Mapping) or decision.get("reason") != "routing_retry_budget_exhausted":
        return ""
    return str(decision.get("attempt_classification") or "")


# Refusals the account itself gave (or its quarantine): even a 4-token availability
# probe would only collect another refusal until they lift (#1948).
_PROBE_HOLD_REASONS = frozenset({"account_quarantined", "limit_hit", "limit_reached"})
# A FRESH reading of a spent account is tested by one probe per upstream per hour; a
# still-valid verified answer from the account outranks the reading (Owner 2026-12-08).
READING_PROBE_INTERVAL_SECONDS = 3600.0


class CombinedTrustedHost:
    """One-process host for Model Control + Task API + credential relay."""

    # Sentinel: auto-constructed stores use the platform vault adapter
    # (``default_vault_adapter()``). Passing ``vault=None`` forces the exact
    # legacy process-local behavior; tests inject a fake adapter.
    _PLATFORM_VAULT: Any = object()

    def __init__(
        self,
        *,
        store: ModelProfileStore | None = None,
        task_store: TaskStore | None = None,
        relay_manager: CredentialRelayManager | None = None,
        model_control_host: str = "127.0.0.1",
        model_control_port: int = 8765,
        task_api_host: str = "127.0.0.1",
        task_api_port: int = 8766,
        allowed_origin: str = "http://127.0.0.1:4173",
        task_db_path: str | None = None,
        github_adapter: LiveGitHubAdapter | None = None,
        execution_authority_sha: str = "",
        planning_sha: str = "",
        auth_list_probe: Callable[[], dict[str, str]] | None = None,
        auth_refresh_ttl_seconds: float = 5.0,
        auth_refresh_clock: Callable[[], float] = time.monotonic,
        account_auth_server_factory: ServerFactory | None = None,
        codex_readiness_probe: Callable[[], str] | None = None,
        claude_code_readiness_probe: Callable[[], str] | None = None,
        executor_detector: Callable[[], Mapping[str, str]] | None = None,
        reset_signal_reader: Callable[[], Mapping[str, Any]] | None = None,
        availability_probe: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
        vault: Any = _PLATFORM_VAULT,
        local_client_session: LocalClientSession | None = None,
        magpie_factory: Callable | None = None,
        landing_owner_decisions: Callable | None = None,
    ) -> None:
        if auth_refresh_ttl_seconds < 0:
            raise ValueError("auth_refresh_ttl_seconds must be non-negative")
        self._landing_owner_decisions = landing_owner_decisions or (lambda state: ())
        reset_watch = os.environ.get("REVERSE_AGENT_CODEX_RESET_WATCH") == "1"
        offer_watch = os.environ.get("REVERSE_AGENT_CODEX_OFFER_WATCH") == "1"
        if reset_signal_reader is None and (reset_watch or offer_watch):
            from ..model_access.codex_reset_signals import CodexResetSignalReader
            raw = os.environ.get("REVERSE_AGENT_CODEX_RESET_WITHIN_HOURS", "24")
            try:
                hours = float(raw)
            except ValueError:
                hours = float("nan")
            if not 1 <= hours <= 72:  # also false for NaN
                # A typo must not keep the host down: use the documented default.
                logging.getLogger(__name__).warning(
                    "REVERSE_AGENT_CODEX_RESET_WITHIN_HOURS=%r is not 1-72 hours; using 24", raw)
                hours = 24.0
            reset_signal_reader = CodexResetSignalReader(within=timedelta(hours=hours), include_resets=reset_watch)
        self._reset_signal_reader = reset_signal_reader
        self._availability_probe = availability_probe
        task_store = task_store or _make_task_store(task_db_path)
        if store is not None:
            self._store = store
            if executor_detector is not None:
                self._store.refresh_executor_availability(executor_detector)
        else:
            state_path = _resolve_store_state_path(task_store)
            # Platforms without a supported OS vault adapter (None) keep the
            # exact legacy process-local behavior; there is no plaintext
            # fallback for durable storage.
            resolved_vault = (
                default_vault_adapter()
                if vault is CombinedTrustedHost._PLATFORM_VAULT
                else vault
            )
            self._store = ModelProfileStore(
                state_path=state_path,
                vault=resolved_vault,
                executor_detector=executor_detector,
            )
        from .magpie_launch import MagpieLaunch
        self._magpie = (magpie_factory or MagpieLaunch)(self._store.get_magpie)
        self._store.magpie_status = self._magpie.status
        self._task_store = task_store
        # Review evidence checks read the Owner's declared Magpie routing groups (2026-11-17).
        self._task_store.routing_groups = self._routing_groups
        # A continuous Owner window routes and dispatches from the live pool (#1667).
        self._task_store.live_window_pool = self._live_window_pool
        if codex_readiness_probe is not None:
            self._store.set_codex_readiness(codex_readiness_probe())
        if claude_code_readiness_probe is not None:
            self._store.set_native_readiness("claude_code", claude_code_readiness_probe())
        from .desktop_assistants import DesktopAssistants
        self._desktop_assistants = DesktopAssistants(
            self._store, codex=codex_readiness_probe, claude=claude_code_readiness_probe,
            alias_estimable=self._desktop_alias_estimable,
        )
        self._relay_manager = relay_manager or CredentialRelayManager()
        self._router = ExecutorRouter()
        self._github_adapter = github_adapter
        self._execution_authority_sha = execution_authority_sha
        self._planning_sha = planning_sha
        self._auth_list_probe = auth_list_probe
        self._auth_refresh_ttl_seconds = float(auth_refresh_ttl_seconds)
        self._auth_refresh_clock = auth_refresh_clock
        self._auth_refresh_condition = threading.Condition()
        self._auth_refresh_in_progress = False
        self._auth_refresh_last_completed: float | None = None
        self._live_pool_lock = threading.Lock()
        self._live_pool_dispatches: list[tuple[float, str, int]] = []
        self._account_auth = AccountAuthManager(
            store=self._store,
            server_factory=account_auth_server_factory,
            refresh=self._refresh_external_session_auth,
        )
        self._control_store = PlatformControlStore(
            self._task_store, catalog_hold_current=getattr(self._store, "native_codex_hold_current", None))
        self._capability_registry = CapabilityRegistry(
            pack_dir=os.environ.get("REVERSE_AGENT_CAPABILITY_PACK_DIR") or None
        )
        self._autonomy_service = _configured_autonomy(
            self._task_store, self._control_store, self._capability_registry
        )
        self._goal_service = GoalService(
            store=self._task_store,
            control_store=self._control_store,
            roster_resolver=self._resolve_agent_role,
            task_resolver=self._resolve_task_model,
            quota_forecaster=self._goal_quota_fit,
            account_status_provider=self._goal_account_status_provider,
            binding_account_resolver=self._binding_account_resolver,
            source_issues=GoalSourceIssues(),
            quota_reset_released=self._quota_reset_released,
        )
        self._publication_controller: PublicationController | None = None
        self._coordinator: UnattendedCoordinator | None = None
        self._claude_reset_watcher: Any | None = None

        self._model_control_host = validate_bind_host(model_control_host)
        self._model_control_port = model_control_port
        self._task_api_host = validate_bind_host(task_api_host)
        self._task_api_port = task_api_port
        self._allowed_origin = allowed_origin

        self._model_server: ThreadingHTTPServer | None = None
        self._task_server: ThreadingHTTPServer | None = None
        self._relay_server: CredentialRelayServer | None = None
        self._relay_server_inner: ThreadingHTTPServer | None = None
        self._threads: list[threading.Thread] = []
        self._started_servers: list[ThreadingHTTPServer] = []
        # Private lifecycle identity foundation. HTTP admission is unchanged
        # until the separately governed guard and native bootstrap are wired.
        self._local_client_session = local_client_session or LocalClientSession()
        self._trusted_client = None
        self._remote_job_broker = None
        self._research_loop = None
        self._radar = None
        self._workspace_reclaimer = None
        self._owned_project_registry_env: str | None = None

        from .native_goal_admission import NativeGoalAdmission
        self._native_goal_admission = NativeGoalAdmission(self)
        from .owner_window import OwnerWindowAdmission
        self._owner_window_admission = OwnerWindowAdmission(self)
        from .supervisor_requests import SupervisorRequests
        self._supervisor_requests = SupervisorRequests(self)
        from .pool_verifier import PoolVerifier
        self._pool_verifier = PoolVerifier(self)

        self.model_control_url = ""
        self.task_api_url = ""
        self.relay_url = ""

    # --- Seam C helpers: account-aware reroute guard data --------------------
    # Both are passed to GoalService and are best-effort. They are only consulted
    # when REVERSE_AGENT_MULTI_ACCOUNT_ENABLED=1; any failure returns an empty/
    # None result so the legacy reroute is never blocked.
    def _goal_account_status_provider(self) -> list:
        """Perceive AccountStatus for every account with a stored observation."""
        try:
            import json
            from .multi_account import MultiAccountConfig, MultiAccountStatusMonitor
            rows = self._task_store._conn.execute(
                "SELECT account_ref, evidence_json FROM platform_quota_observations").fetchall()
            observations: dict[str, dict] = {}
            for row in rows:
                try:
                    observations[row["account_ref"]] = json.loads(row["evidence_json"])
                except Exception:
                    continue
            if not observations:
                return []
            monitor = MultiAccountStatusMonitor(
                MultiAccountConfig.from_env(),
                fetch_quotas=lambda _snapshot: observations)
            return monitor.perceive()
        except Exception:  # noqa: BLE001 - perception failure must not break reroute
            return []

    def _pool_snapshot(self) -> "Mapping[str, Any] | None":
        """Magpie snapshot for the pool view, or ``None`` when Magpie is not in use."""
        from ..model_access.magpie import fetch_magpie_snapshot, magpie_enabled
        try:
            self._refresh_native_codex_catalog()
        except (OSError, ValueError):
            logging.getLogger(__name__).warning("native_codex_catalog_observation_failed")
        settings = self._store.get_magpie()
        if not (settings.get("enabled") or magpie_enabled(os.environ)):
            return None
        snapshot = fetch_magpie_snapshot(
            os.environ.get("REVERSE_AGENT_MAGPIE_URL", settings.get("base_url") or "http://127.0.0.1:3425"))
        self._observe_quota_resets(snapshot)
        return snapshot

    def _refresh_native_codex_catalog(self) -> None:
        """Refresh the managed CLI model list from the existing periodic pool poll."""
        if os.environ.get("REVERSE_AGENT_CODEX_ENABLED") != "1":
            return
        now = time.monotonic()
        with self._auth_refresh_condition:
            if now - getattr(self, "_native_codex_catalog_checked_at", -float("inf")) < 900:
                return
            self._native_codex_catalog_checked_at = now
        from ..model_access.service import discover_connection_models
        connections = [c for c in self._store.list_connections_public()
                       if c.get("enabled") and c.get("executor_provider_id") == "codex"
                       and c.get("auth_method") == "external_cli_session"]
        if len(connections) == 1:
            discover_connection_models(store=self._store, connection_id=connections[0]["connection_id"],
                                       live_enabled=True, timeout=8)

    def _observe_quota_resets(self, snapshot: Any) -> None:
        """Record resets the account readings show and re-evaluate held work at once.

        Never raises: a failed observation only leaves the holds as they were.
        """
        try:
            now = time.time()
            store = self._control_store.quota_resets
            since = getattr(self, "_quota_resets_checked_at", now)
            self._quota_resets_checked_at = now
            if not store.observe(snapshot, now=now) and not store.passed(since=since, now=now):
                return
            # A minute-old view predates the reset. A read in progress stores its own result after this.
            self.__dict__.pop("_subscription_quota_cache", None)
            coordinator = getattr(self, "_coordinator", None)
            if coordinator is not None:
                coordinator.request_reevaluation()
            pool_verifier = getattr(self, "_pool_verifier", None)
            if pool_verifier is not None and hasattr(pool_verifier, "clear_tried"):
                pool_verifier.clear_tried()
        except Exception:  # noqa: BLE001 - detection is optional evidence
            return

    def _recent_quota_resets(self) -> list[dict[str, Any]]:
        from .quota_resets import public_event
        since = time.time() - 7 * 86400
        return [public_event(event) for event in self._control_store.quota_resets.recent(since=since)]

    def _reset_account(self, connection: Mapping[str, Any], binding: Mapping[str, Any]) -> "str | None":
        """The account a binding spends: its linked one, or the gateway's only one of that upstream."""
        if connection.get("account_ref"):
            return connection["account_ref"]
        from .resource_allowances import gateway_connection
        namespace = _upstream_namespace(binding)
        if not namespace or not gateway_connection(connection):
            return None
        refs = getattr(self, "_magpie_provider_accounts", {}).get(namespace, ())
        return refs[0] if len(refs) == 1 else None  # with more than one, which refused is unknown

    def _binding_reset_account(self, binding_ref: str) -> "tuple[str | None, str]":
        binding = next((b for b in self._bindings_snapshot() if b["binding_id"] == binding_ref), None)
        if binding is None:
            return None, ""
        connection = self._store.get_connection_public(binding["connection_id"])
        return self._reset_account(connection, binding), binding["model_id"]

    def _bindings_snapshot(self) -> list[dict[str, Any]]:
        """The public binding list, reused for a few seconds by per-binding quota checks.

        Building it evaluates every binding's dispatch block; per-binding checks that
        each rebuilt it made one routing call O(bindings^2) (round 12: a two-task route
        preview spent 20 s of 40 s here). A binding change is seen within seconds.
        """
        return _cached(self, "_bindings_snapshot_cache", self._store.list_bindings_public,
                       seconds=BINDINGS_SNAPSHOT_SECONDS)

    def _quota_reset_released(self, binding_ref: str, failed_at: float,
                              stated_reset: "float | None" = None) -> bool:
        """Whether the account a failed attempt ran on reset since, with room again."""
        try:
            account, model = self._binding_reset_account(binding_ref)
            return self._account_reset_released(account, model, failed_at, stated_reset)
        except Exception:  # an unavailable binding cannot prove a reset
            return False

    def _account_reset_released(self, account, model, failed_at, stated_reset):
        try:
            return account is not None and self._control_store.quota_resets.released(
                account, model, hit_at=failed_at, now=time.time(), stated_reset=stated_reset)
        except Exception:  # noqa: BLE001 - without evidence the ordinary backoff stands
            return False

    def _goal_quota_resets(self, goal: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Resets of the accounts this goal's attempts run on, since its first attempt."""
        from .quota_resets import public_event
        from ..model_access.quota_forecast import parse_time
        refs, began = set(), []
        for link in goal.get("task_links") or ():
            for attempt in (*(link.get("attempts") or ()), link):
                try:
                    task = self._task_store.get_task(str(attempt.get("task_id") or ""), event_limit=0)
                except TaskStoreError:
                    continue
                refs.add(task.binding_ref)
                began.append(parse_time(task.created_at))
        accounts = {account for ref in refs if ref
                    for account in (self._binding_reset_account(ref)[0],) if account}
        since = min((at for at in began if at is not None), default=None)
        if not accounts or since is None:
            return []
        return [public_event(event) for event in self._control_store.quota_resets.recent(accounts, since=since)]

    def _pool_runtime_status(self) -> dict[str, Any]:
        """Coordinator and active-window facts the alert rules read."""
        coordinator = self._coordinator.status() if self._coordinator else {}
        window = self._control_store.active_window()
        if window is None:
            return {"coordinator": coordinator, "window": None, "budget": None}
        from .autonomy import window_to_dict
        from .multi_account.pool_monitor import window_renews
        return {"coordinator": coordinator, "window": window_to_dict(window),
                "window_renews": window_renews(self._control_store, window),
                "budget": self._control_store.window_budget_summary(window.id)}

    def _magpie_usage_cache_path(self) -> Path:
        from . import magpie_usage_ingest
        env_cache = os.environ.get("REVERSE_AGENT_MAGPIE_CACHE")
        if env_cache:
            return Path(env_cache)
        db_path = getattr(getattr(self, "_task_store", None), "db_path", None)
        if isinstance(db_path, (str, Path)) and str(db_path) not in {"", ":memory:"}:
            db_cache = Path(db_path).parent / "magpie_usage_cache.jsonl"
            if db_cache.is_file() or not os.environ.get("REVERSE_AGENT_RUNTIME_DIR"):
                return db_cache
        return magpie_usage_ingest.default_cache_path()

    def _magpie_cli_executable(self) -> Path | None:
        from . import magpie_usage_ingest
        exe = magpie_usage_ingest.magpie_executable()
        if exe is not None:
            return exe
        try:
            settings = self._store.get_magpie() if getattr(self, "_store", None) else {}
        except Exception:  # noqa: BLE001
            settings = {}
        raw_exe = str(settings.get("executable") or "").strip() if isinstance(settings, Mapping) and settings.get("enabled") else ""
        if raw_exe:
            candidate = Path(raw_exe)
            if candidate.is_absolute() and candidate.is_file():
                return candidate
        return None

    def _refresh_magpie_usage_cache(
        self,
        *,
        max_age_seconds: float = 10.0,
        last: str = "6h",
        timeout: float = 3.0,
    ) -> Path:
        from . import magpie_usage_ingest
        cache_path = self._magpie_usage_cache_path()
        now_mono = time.monotonic()
        last_refresh = getattr(self, "_magpie_usage_refresh_at", -1e9)
        if max_age_seconds > 0 and (now_mono - last_refresh) < max_age_seconds:
            return cache_path
        exe = self._magpie_cli_executable()
        if exe is not None:
            self._magpie_usage_refresh_at = now_mono
            try:
                rows = magpie_usage_ingest.read_usage(exe, last=last, timeout=timeout)
                if rows:
                    magpie_usage_ingest.merge_into_cache(rows, path=cache_path)
            except Exception:  # noqa: BLE001 - best-effort read-only Magpie usage refresh
                pass
        return cache_path

    def _run_health_audit(self) -> dict[str, Any] | None:
        db_path = getattr(self._task_store, "db_path", None)
        if not isinstance(db_path, (str, Path)) or str(db_path) in {"", ":memory:"}:
            return None
        path = Path(db_path)
        if not path.is_file():
            return None
        try:
            from .health_audit import run_health_audit
            cache_path = self._refresh_magpie_usage_cache(max_age_seconds=0.0, last="6h", timeout=25.0)

            closed_refs: set[tuple[str, int]] | None = None
            closed_issues: set[int] | None = None
            source_issues = getattr(getattr(self, "_goal_service", None), "source_issues", None)
            ref_getter = getattr(source_issues, "cached_closed_issue_refs", None)
            if callable(ref_getter):
                cached_refs = ref_getter()
                if cached_refs:
                    closed_refs = set(cached_refs)
            else:
                getter = getattr(source_issues, "cached_closed_issues", None)
                if callable(getter):
                    cached = getter()
                    if cached:
                        closed_issues = set(cached)

            return run_health_audit(
                path,
                magpie_cache_path=cache_path if cache_path.is_file() else None,
                closed_issue_numbers=closed_issues,
                closed_issue_refs=closed_refs,
            )
        except Exception:  # noqa: BLE001 - audit failure must never interrupt pool monitoring
            return None

    def _reconcile_task_usage(self, task: Any) -> dict[str, Any]:
        """Reconcile missing/incomplete task usage against Magpie via positive identity (#1531)."""
        from .real_settlement import reconcile_task_usage_from_magpie
        return reconcile_task_usage_from_magpie(self._task_store, task, env=os.environ)

    def _build_conflict_repairer(
        self,
        *,
        workspace_root: str,
        binding_resolver: Any,
        landing_loop: Any,
    ) -> Any:
        """Build the production MergeConflictRepairer backed by DurableExecutionService."""
        from .conflict_repair import DurableConflictResolver, MergeConflictRepairer
        from .repository_workspace import RepositoryWorkspaceError, resolve_repository_workspace

        def _resolve_repo(repository: str) -> Path | None:
            try:
                return resolve_repository_workspace(repository).repo_dir
            except RepositoryWorkspaceError:
                return None

        def _durable_factory() -> DurableExecutionService:
            return DurableExecutionService(
                store=self._task_store,
                router=self._router,
                binding_resolver=binding_resolver,
                lease_provider=self._lease_provider_factory(),
                execution_authority_sha=self._execution_authority_sha,
                planning_sha=self._planning_sha,
            )

        def _branch_lookup(landing: Mapping[str, Any]) -> str | None:
            try:
                obs = landing_loop.github.observe_pr(dict(landing))
                branch = obs.get("head_branch")
                return str(branch) if isinstance(branch, str) and branch.strip() else None
            except Exception:
                return None

        def _validation_commands_for(
            repository: str, conflicted_files: tuple[str, ...]
        ) -> list[list[str]]:
            import sys
            cmds: list[list[str]] = []
            py_files = [p for p in conflicted_files if p.endswith(".py")]
            if py_files:
                cmds.append([sys.executable, "-m", "py_compile", *py_files])
            return cmds

        resolver = DurableConflictResolver(
            store=self._task_store,
            control_store=self._control_store,
            durable_service_factory=_durable_factory,
            model_resolver=self._resolve_task_model,
            account_status_provider=self._goal_account_status_provider,
            binding_account_resolver=self._binding_account_resolver,
            workspace_root=workspace_root,
            repo_dir_resolver=_resolve_repo,
            quota_preparer=self._prepare_task_quota,
            dispatch_settler=self._settle_task_dispatch,
            usage_reconciler=self._reconcile_task_usage,
        )
        return MergeConflictRepairer(
            control_store=self._control_store,
            worktree_root=Path(workspace_root) / "_conflict_repairs",
            resolver=resolver,
            repo_dir_resolver=_resolve_repo,
            validation_commands_resolver=_validation_commands_for,
            pr_branch_lookup=_branch_lookup,
            landing_loop=landing_loop,
        )

    def _build_pool_monitor(self) -> Any:
        from .multi_account import MultiAccountConfig
        from .multi_account.dispatch import get_orchestrator
        from .multi_account.pool_monitor import PoolMonitor
        config = MultiAccountConfig.from_env().model_copy(update={"alert_notify": ""})
        return PoolMonitor(
            config=config,
            fetch_snapshot=self._pool_snapshot,
            stored_statuses=self._goal_account_status_provider,
            runtime_status=self._pool_runtime_status,
            brain=get_orchestrator,
            persist_alerts=os.environ.get("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED") == "1",
            weekly_pace=self._weekly_pace_policy,
            reset_signal=self._routing_reset_signal,
            quota_resets=self._recent_quota_resets,
            health_audit_provider=self._run_health_audit,
        )

    def _weekly_pace_policy(self) -> Mapping[str, Any]:
        """The pacing policy routing applies, for display."""
        from .routing_inputs import read_overrides, weekly_pace_config
        return weekly_pace_config(read_overrides(getattr(self._store, "_state_path", None)))

    def _binding_account_resolver(self, binding_ref: str) -> "str | None":
        """Map a candidate binding to its account_ref (or connection_id fallback)."""
        try:
            bindings = {b["binding_id"]: b for b in self._store.list_bindings_public()}
            binding = bindings.get(binding_ref)
            if not binding:
                return None
            connections = {c["connection_id"]: c for c in self._store.list_connections_public()}
            connection = connections.get(binding.get("connection_id"))
            if not connection:
                return None
            return connection.get("account_ref") or connection.get("connection_id")
        except Exception:  # noqa: BLE001 - mapping failure must not break reroute
            return None

    def _report_account_feedback_to_brain(self, task: Any, success: bool) -> None:
        """Seam E: one account-level outcome per finished attempt (flag-gated).

        This is the production feeder for the multi-account self-evolution loop:
        a success clears the account's quiet time and raises its measured
        reliability, a failure cools the account down (quarantining it for
        account-level errors) and lowers that reliability. Completed claims use
        the frozen reservation's account and exact epoch, not today's binding.
        Cost is a complete-token list-price estimate, never billed cash. Task
        lifetime is not fed as attempt latency; unknown latency remains unknown.

        Entirely best-effort: an unknown binding, an unpriced model or an
        unavailable brain leaves behaviour unchanged.
        """
        if os.environ.get("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED") != "1":
            return
        binding_ref = str(getattr(task, "binding_ref", "") or "")
        if not binding_ref:
            return
        from .multi_account.dispatch import record_account_outcome
        metrics: dict[str, Any] = {"cost_units": None, "wall_seconds": None}
        try:
            from .usage_ledger import task_feedback_metrics
            metrics = task_feedback_metrics(self._task_store, str(getattr(task, "id", "") or ""))
        except Exception:  # noqa: BLE001 - telemetry is optional
            pass
        if metrics.get("scope") not in {"task", "claim_attempt"}:
            return
        account_ref = (metrics.get("account_ref") if metrics.get("scope") == "claim_attempt"
                       else self._binding_account_resolver(binding_ref))
        if not account_ref:
            return
        # Task lifetime includes queue/hold/retry time. It is not an attempt's
        # response latency, so it must not train the latency ranking term.
        wall_seconds = (metrics.get("wall_seconds")
                        if metrics.get("wall_time_basis") == "attempt_elapsed" else None)
        if success:
            record_account_outcome(
                account_ref, ok=True,
                cost_units=metrics.get("cost_units"),
                wall_seconds=wall_seconds, outcome_id=metrics.get("outcome_id"))
            return
        classification = str(getattr(task, "failure_classification", "") or "").lower()
        # Our own quarantine refusal made no provider attempt. Feeding it back
        # would renew the same quarantine indefinitely on repeated waits.
        if classification == "quota_wait:account_quarantined:no_alternative":
            return
        # Only finite provider-auth codes justify account-wide isolation. Host
        # authorization, author identity and local session failures do not.
        code, _, detail_code = classification.partition(":")
        provider_auth = code in {"auth_provider_route_failure", "authentication_error",
            "invalid_api_key", "unauthorized", "api_error_401", "api_error_403"}
        provider_auth = provider_auth or (code == "model_unavailable" and detail_code in {
            "authentication_error", "invalid_api_key"})
        if provider_auth:
            kind = "account_abnormal"
        elif code in {"timeout", "executor_timeout", "opencode_timeout", "codex_timeout", "claude_code_timeout"}:
            kind = "timeout"
        elif "quota" in classification or "limit_hit" in classification:
            kind = "quota_exhausted"
        else:
            kind = "task_failed"
        record_account_outcome(
            account_ref, ok=False,
            cost_units=metrics.get("cost_units"),
            wall_seconds=wall_seconds,
            failure_kind=kind, outcome_id=metrics.get("outcome_id"))

    def _quota_wait_target(self) -> "str | None":
        """Provider/account whose blocking ``quota wait`` may replace local polling.

        Opt-in through ``REVERSE_AGENT_MAGPIE_WAIT_TARGET`` (for example
        ``codex``). Unset — the default — keeps the coordinator polling exactly
        as before, so enabling this is a deliberate operator action.
        """
        if os.environ.get("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED") != "1":
            return None
        target = os.environ.get("REVERSE_AGENT_MAGPIE_WAIT_TARGET", "").strip()
        return target or None

    def _multi_account_idle_wait(self) -> "float | None":
        """Idle-wait hint for the coordinator: how long until an account is usable.

        Only meaningful while every account is cooling down; ``None`` elsewhere
        so the coordinator keeps its normal poll interval. Flag-gated and
        best-effort, like every other multi-account seam.
        """
        if os.environ.get("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED") != "1":
            return None
        from .multi_account.dispatch import idle_wait_seconds
        return idle_wait_seconds()

    def _native_owner_admit_goal(self, goal_id: str, *, unknown_claims_sha256=None):
        """Trusted native bootstrap only; never register on a transport/router.

        The host process must run as the interactive Owner at construction.
        This method displays native consent and atomically enqueues existing
        persisted work. It neither dispatches nor changes API authentication,
        account selection, or executor sandbox policy.
        """
        return self._native_goal_admission.admit(goal_id, unknown_claims_sha256=unknown_claims_sha256)

    def _quick_start(self) -> Any:
        """One sentence -> planned Goals; presets live beside the task store."""
        from .quick_start import QuickStart
        state_path = getattr(self._store, "_state_path", None)
        return QuickStart(self._goal_service, state_dir=Path(state_path).parent if state_path else None)

    def _owner_admit_window(self, **request: Any):
        """Owner-confirmed window over exact Goals. Terminal entry only; never on a router."""
        return self._owner_window_admission.admit(request.pop("goal_ids"), **request)

    def _admit_research_goal(self, goal_id: str, window_id: str, *, expected_revision: int | None = None) -> Any:
        """A research round's Goal joins the Owner's continuous run over its repository (#1939).

        The same one-request admission a supervising agent asks for: Owner
        settings must enable supervisor activation (latched at host start and
        still on), the Goal must be PLANNED,
        preflight runs, the window keeps its bounds, and the receipt names the
        research loop. Only an existing continuous run is joined; none is opened.
        """
        from .quick_start import presets, window_request
        # The switch as latched at host start, as for a supervisor's request file: a
        # later edit of the settings file cannot turn admission on without a restart.
        if not self._supervisor_requests.enabled_at_start():
            raise TaskStoreError("owner_window_supervisor_activation_disabled")
        window = self._control_store.get_window(window_id)
        if window.status != "ACTIVE" or not window.continuous:
            raise TaskStoreError("research_window_not_continuous")
        admission = self._owner_window_admission
        # An append must match the run's own settings; take the preset that gives them.
        settings = (window.max_concurrent_tasks, window.max_retries, tuple(window.capabilities),
                    window.max_cost_micro_units)

        def gives(values: dict[str, Any]) -> tuple[Any, ...]:
            request = window_request(values, [], tasks=1)
            return (request["max_concurrent"], request["max_retries"], tuple(request["capabilities"]),
                    request["max_cost_micro_units"])

        preset = next((name for name, values in presets(admission._state_dir()).items()
                       if values.get("continuous") is True and gives(values) == settings), None)
        if preset is None:
            raise TaskStoreError("research_window_settings_match_no_preset")
        return admission.admit_once_from_supervisor(
            [goal_id], preset=preset, requested_by="research_loop", append_to_window=window_id,
            expected_revisions={goal_id: expected_revision} if expected_revision is not None else None)

    @property
    def store(self) -> ModelProfileStore:
        return self._store

    def _refresh_external_session_auth(
        self,
        force: bool = False,
        connection_id: str | None = None,
    ) -> None:
        probe = self._auth_list_probe
        if probe is None:
            return
        if not self._connection_needs_external_session_refresh(connection_id):
            return

        with self._auth_refresh_condition:
            now = self._auth_refresh_clock()
            last_completed = self._auth_refresh_last_completed
            if (
                not force
                and last_completed is not None
                and now - last_completed < self._auth_refresh_ttl_seconds
            ):
                return
            if self._auth_refresh_in_progress:
                while self._auth_refresh_in_progress:
                    self._auth_refresh_condition.wait()
                return
            self._auth_refresh_in_progress = True

        provider_metadata: dict[str, str] = {}
        try:
            result = probe()
            if isinstance(result, dict):
                provider_metadata = result
        except Exception:
            provider_metadata = {}
        finally:
            try:
                self._store.refresh_external_session_status(provider_metadata)
            finally:
                with self._auth_refresh_condition:
                    self._auth_refresh_last_completed = self._auth_refresh_clock()
                    self._auth_refresh_in_progress = False
                    self._auth_refresh_condition.notify_all()

    def _connection_needs_external_session_refresh(
        self,
        connection_id: str | None,
    ) -> bool:
        if connection_id is None:
            return self._has_external_session_connections()
        try:
            connection = self._store.get_connection_public(connection_id)
        except KeyError:
            return False
        return connection["executor_provider_id"] not in NATIVE_CLI_PROVIDERS and connection["auth_method"] in {
            "account_login",
            "external_cli_session",
        }

    def _has_external_session_connections(self) -> bool:
        return self._store.has_external_session_connections()

    @property
    def task_store(self) -> TaskStore:
        return self._task_store

    @property
    def relay_manager(self) -> CredentialRelayManager:
        return self._relay_manager

    @property
    def github_adapter(self) -> LiveGitHubAdapter | None:
        return self._github_adapter

    def _lease_provider_factory(self) -> Any:
        manager = self._relay_manager
        store = self._store
        relay_url = self.relay_url

        def _provider(resolution: Any) -> ExecutionLeaseHandle:
            snapshot = store.resolve_execution_snapshot(resolution.binding_ref)
            if snapshot.binding_id != resolution.binding_ref:
                raise RuntimeError("binding_id_drift_before_lease")
            if snapshot.connection_id != resolution.connection_id:
                raise RuntimeError("connection_id_drift_before_lease")
            if snapshot.executor_id != resolution.executor_id:
                raise RuntimeError("executor_id_drift_before_lease")
            if snapshot.provider != resolution.provider_id:
                raise RuntimeError("provider_drift_before_lease")
            if snapshot.base_url != resolution.base_url:
                raise RuntimeError("base_url_drift_before_lease")
            if snapshot.auth_method != resolution.auth_method:
                raise RuntimeError("auth_method_drift_before_lease")
            if snapshot.native_endpoint != getattr(resolution, "native_endpoint", "/chat/completions"):
                raise RuntimeError("native_endpoint_drift_before_lease")
            anthropic = snapshot.protocol_family == "anthropic" and snapshot.executor_id == "claude_code"
            expected_model = (snapshot.raw_model_id if anthropic
                              else _normalize_model_id(snapshot.provider, snapshot.raw_model_id))
            if expected_model != resolution.model_id:
                raise RuntimeError("model_drift_before_lease")

            lease = manager.create_lease(
                snapshot,
                relay_url=relay_url,
            )
            lease_id = lease.lease_id

            provider_facing_model = lease.model_id
            cli_model = f"reverse-agent-relay/{provider_facing_model}"

            def _release() -> None:
                manager.release_lease(lease_id)

            return ExecutionLeaseHandle(
                lease_id=lease.lease_id,
                relay_url=lease.relay_url,
                model_id=cli_model,
                _release_callback=_release,
                _deadline_callback=lambda seconds: manager.bind_execution_deadline(
                    lease_id, seconds
                ),
                # The relay forwards to the exact bound endpoint with no redirects.
                # A compatibility URL, provider/model string or reply shape alone
                # does not attest to the upstream's token accounting.
                verified_openai_chat_usage=(
                    snapshot.executor_id == "opencode"
                    and snapshot.auth_method == "api_key"
                    and snapshot.upstream_provider_id == "openai"
                    and snapshot.protocol_family == "openai"
                    and snapshot.base_url == "https://api.openai.com/v1"
                    and snapshot.native_endpoint == "/chat/completions"
                ),
            )

        return _provider

    def _task_workspace_root(self) -> str:
        from .run_store import memory_task_workspace_root
        db_path = self._task_store.db_path
        return (os.environ.get("REVERSE_AGENT_TASK_WORKSPACE_ROOT", "").strip()
                or memory_task_workspace_root(db_path)
                or os.path.join(os.path.dirname(os.path.abspath(db_path)) or ".", "task_workspaces"))

    def _agent_planner(self) -> Any:
        from .agent_planner import AgentPlanner
        from .repository_workspace import resolve_repository_workspace

        def _binding_context(binding_ref: str, executor_kind: str = "opencode") -> tuple[Any, Any]:
            if not self.model_control_url:
                return None, None
            resolution = self._binding_resolver_factory(self.model_control_url).resolve(
                binding_ref, task_executor=executor_kind
            )
            return resolution, self._lease_provider_factory()

        return AgentPlanner(
            goal_service=self._goal_service,
            roster_resolver=self._resolve_agent_role,
            planner_for_goal=self._resolve_planner_for_goal,
            binding_model=lambda binding_ref: self._store.get_binding_public(binding_ref)["model_id"],
            repo_dir_for=lambda repository: str(resolve_repository_workspace(repository).repo_dir),
            workspace_root=self._task_workspace_root(),
            binding_context=_binding_context,
        )

    def _context_recovery(self) -> Any:
        from pathlib import Path
        from .context_recovery import ContextRecoveryService
        from .context_builder import _git_head
        from .repository_workspace import resolve_repository_workspace

        def workspace(task_id: str) -> tuple[str, str]:
            task = self._task_store.get_task(task_id, event_limit=0)
            observation = self._task_store.get_latest_durable_run_observation(task_id)
            if observation is not None:
                run = self._task_store._get_durable_run(observation.run_id)
                if run.execution_id != task.execution_id:
                    raise TaskStoreError('context_execution_stale')
                path = run.worktree_path
                if not path:
                    raise TaskStoreError('context_workspace_unavailable')
            else:
                path = str(resolve_repository_workspace(task.repository).repo_dir)
            return str(path), _git_head(Path(path))

        def binding() -> tuple[str, str]:
            executor, ref = self._resolve_agent_role('planner')
            public = self._store.get_binding_public(ref)
            connection = self._store.get_connection_public(public['connection_id'])
            if (not public['enabled'] or public['executor_id'] != executor
                    or connection['auth_method'] != 'external_cli_session'):
                raise TaskStoreError('context_summary_requires_native_account_binding')
            return executor, public['model_id']

        return ContextRecoveryService(store=self._task_store, workspace_for=workspace,
                                      summary_binding=binding)

    def _agent_policy(self) -> Any:
        from .policy_configurator import PolicyConfigurator, binding_health

        def bindings() -> list[dict[str, Any]]:
            connections = {item["connection_id"]: item for item in self._store.list_connections_public()}
            result = []
            for item in self._store.list_bindings_public():
                connection = connections.get(item["connection_id"], {})
                native = connection.get("auth_method") == "external_cli_session" and item["executor_id"] != "opencode"
                result.append({**item, "connection_name": connection.get("name", ""),
                               "cost_class": "subscription account" if native else f'api ({connection.get("name", "")})'})
            return result

        def interpreter() -> tuple[str, str, str]:
            # Prefer the configured planner; otherwise the first enabled, ready native account binding.
            try:
                executor_kind, binding_id = self._resolve_agent_role("planner")
                if executor_kind in {"claude_code", "codex"}:
                    return executor_kind, binding_id, self._store.get_binding_public(binding_id)["model_id"]
            except TaskStoreError:
                pass
            ready = {item["executor_id"] for item in self._store.list_executors_public() if item.get("operational")}
            for item in sorted(self._store.list_bindings_public(), key=lambda b: b["executor_id"] != "claude_code"):
                if item["enabled"] and item["executor_id"] in {"claude_code", "codex"} and item["executor_id"] in ready:
                    return item["executor_id"], item["binding_id"], item["model_id"]
            raise TaskStoreError("agent_policy_requires_native_interpreter")

        return PolicyConfigurator(bindings=bindings, health=lambda: binding_health(self._task_store),
                                  interpreter=interpreter, apply_roster=self._store.put_agent_roster)

    def _resolve_task_model(self, task: Any, *, goal: Any = None, failed_binding: str = "",
                            author_binding: str = "", author_bindings: Sequence[str] = (),
                            author_models: Sequence[str] = (), author_executors: Sequence[str] = (), failed_tier: int | None = None,
                            refused_models: Sequence[str] = (), forecast: bool = False, quota_evidence: Mapping[str, Any] | None = None,
                            probe_availability: bool = True, avoid_bindings: Sequence[str] = (),
                            stall_tier: int | None = None, quota_held_binding: str = "",
                            quota_preferred_tier: int = 0, review_outlook: Any = None,
                            stall_floor_bindings: Sequence[str] | None = None,
                            planner_refusals: Mapping[str, float] | None = None) -> dict[str, Any]:
        """Route across the entire runnable catalog, including discovered connections."""
        if (task.kind == "review" or task.agent_role == "reviewer") and task.artifact_input is None:
            raise TaskStoreError("model_review_artifact_input_required")
        import random
        from ..model_access.contracts import NATIVE_CLI_PROVIDERS
        from . import quota_reservation
        from .model_router import capability, select_model, served_model
        from .throughput import ThroughputEstimates
        from .durable_execution import MAX_EXECUTOR_TIMEOUT_SECONDS
        from .usage_ledger import estimation_records
        from .routing_inputs import (
            credit_multiplier_for,
            effective_pool_limits,
            inherit_group_availability,
            observed_credit_multipliers,
            paced_group_provider,
            pool_key_for_upstream,
            read_overrides,
            resolve_credit_multiplier,
            weekly_pace_config,
        )
        from .routing_capabilities import read_capability_table
        from .subscription_gateway import is_native_route
        try:
            owner = read_overrides(getattr(self._store, "_state_path", None))
            capability_table = read_capability_table(getattr(self._store, "_state_path", None))
        except ValueError as exc:
            raise TaskStoreError(str(exc)) from exc
        signal = self._routing_reset_signal() if forecast else self._routing_refresh_quota_for_signal()
        if not forecast:
            self._routing_bind_discovered()
        bindings = self._store.list_bindings_public()
        by_id = {b["binding_id"]: b for b in bindings}
        connections = {c["connection_id"]: c for c in self._store.list_connections_public()}
        runnable = self._runnable_bindings()
        executors = {item["executor_id"]: item for item in self._store.list_executors_public()}
        profiles = self._usage_profiles()
        throughput = ThroughputEstimates.from_store(getattr(self, "_task_store", None))
        # OpenCode's bounded relay turn has a 1 h wall cap. Native CLI turn
        # budgets can be configured/learned separately; no inferred limit there.
        executor_timeouts = {"opencode": MAX_EXECUTOR_TIMEOUT_SECONDS}
        forecast_evidence = (self._forecast_evidence() if quota_evidence is None else quota_evidence) if forecast else {}
        role = task.agent_role or (
            "reviewer" if task.kind == "review" else "simple" if task.difficulty <= 2 else
            "coder" if task.difficulty == 3 else "complex")
        chain_models = list(author_models)
        chain_executors = list(author_executors)
        review_lease_provider = self._lease_provider_factory() if (role == "reviewer" or task.kind == "review") else None
        required = (*author_bindings, *((author_binding,) if author_binding else ()))
        if (role == "reviewer" or task.kind == "review") and task.artifact_input:
            if not chain_models and not required:
                raise TaskStoreError("review_not_independent")
            for binding_id in required:
                model = by_id.get(binding_id, {}).get("model_id")
                if not model:
                    raise TaskStoreError("review_not_independent")
                chain_models.append(model)
                chain_executors.append(by_id[binding_id]["executor_id"])
        candidates = []
        window_pool = self._routing_window_pool(goal)
        pool_refs = None
        if window_pool is not None:
            from .window_pool import pool_refs as _pool_refs
            pool_refs = _pool_refs(window_pool["pool"])
        metadata = self._routing_model_metadata()
        allow_paid = self._routing_paid_allowed(goal, owner)
        availability_history = self._routing_availability_history()
        pace = weekly_pace_config(owner)
        paced_providers = set(pace.get("providers", ()))
        from .resource_allowances import effective_cost, native_subscription_evidence
        from .routing_inputs import explicit_cost_class
        allowances = self._resource_allowances(refresh=not forecast)
        allowance_now = time.time()
        if planner_refusals:
            quota_held_binding = next(iter(planner_refusals))
        pool_limits = effective_pool_limits(owner)
        in_flight_by_upstream = None if forecast else self._in_flight_by_upstream(
            by_id, connections, exclude_task_id=getattr(task, "id", None), pool_limits=pool_limits,
        )
        observed_multipliers = self._observed_credit_multipliers()
        rpm_by_pool, tpm_by_pool = ({}, {}) if forecast else self._recent_pool_rates(pool_limits)
        reservations = getattr(getattr(self, "_control_store", None), "quota_reservations", None)
        account_inputs = {}
        records = None
        for binding in bindings:
            connection = connections.get(binding["connection_id"], {})
            if planner_refusals and (binding["binding_id"] in planner_refusals or any(
                    self._shares_spent_planner_account(
                        by_id[ref], connections.get(by_id[ref]["connection_id"], {}),
                        binding, connection, owner.get("groups", {}), hit)
                    for ref, hit in planner_refusals.items() if ref in by_id)):
                # Keep the quota retry floor, but omit the refused route before
                # model-identity matching: another provider may serve the same model.
                continue
            throughput_estimate = throughput.estimate(binding["binding_id"], task.kind, task.difficulty)
            native = connection.get("auth_method") == "external_cli_session"
            # Magpie's time-limited allowances and expiring credits (#1471) adjust the class.
            cost_class, resources = effective_cost(binding, connection, owner, allowances, now=allowance_now)
            admission = None
            if (not forecast and native and connection.get("executor_provider_id") in NATIVE_CLI_PROVIDERS
                    and callable(reservations) and binding["binding_id"] in runnable):
                account = connection.get("account_ref") or connection["connection_id"]
                if account not in account_inputs:
                    account_inputs[account] = (self._native_quota_evidence(connection), reservations(account))
                evidence, outstanding = account_inputs[account]
                if records is None:
                    records = estimation_records(self._task_store)
                need = self._native_quota_need(binding, task, evidence, records, pace)
                admission = quota_reservation.admission(evidence, quota_reservation.cap_need_to_window(need), outstanding)
            quota = None if forecast else (self._quota_check(binding, task_specific=True) if admission
                                           else self._quota_check(binding))
            # A gateway model naming a paced upstream ("claude/...") spends that account's
            # weekly allowance, so it is paced against that account's own windows.
            namespace = binding["model_id"].split("/", 1)[0] if "/" in binding["model_id"] else ""
            paced_provider = namespace if not native and namespace in paced_providers else ""
            if not native and not paced_provider:
                # A declared group failing over onto a paced account spends it too.
                paced_provider = paced_group_provider(binding["model_id"], owner.get("groups", {}), paced_providers)
            pace_input = ""
            quota_view = {}
            try:
                # Headroom comes from this connection's own account, never the provider summary,
                # and only while that observation is fresh now (persisted forecast evidence ages too).
                account = connection.get("account_ref") or connection.get("connection_id")
                if paced_provider:
                    quota_view = {} if forecast else self._gateway_account_quota(paced_provider)
                else:
                    quota_view = (_usable_quota(account, [forecast_evidence[account]] if account in forecast_evidence else [])
                                  if forecast else self._native_pace_quota(connection)) if native else {}
                windows = quota_view.get("windows", ())
                pace_input = str(quota_view.get("pace_input") or "")
            except Exception:  # noqa: BLE001 - unknown headroom is not evidence of exhaustion
                quota_view = {}
                windows = ()
                pace_input = "gateway_quota_read_failed" if paced_provider else ""
            weekly_window = next((w for w in windows if w.get("window") in {"weekly", "7d", "week"}), {})
            short_window = next((w for w in windows if w.get("window") in {"5h", "five_hour", "five_hours"}), {})
            need = (quota or {}).get("need_units")
            if forecast:
                if records is None:
                    records = estimation_records(self._task_store)
                need = quota_reservation.task_need(records,
                    binding=binding["binding_id"], kind=task.kind, difficulty=str(task.difficulty),
                    model=binding["model_id"])["units"]["p80"]
            def fraction(window: Mapping[str, Any]) -> float | None:
                capacity = (window.get("capacity_units") or {}).get("low")
                return need / capacity if type(need) in (int, float) and type(capacity) in (int, float) and capacity > 0 else None
            def reset_time(window: Mapping[str, Any]) -> float | None:
                raw_reset = window.get("resets_at")
                try:
                    return float(raw_reset) if type(raw_reset) in (int, float) else datetime.fromisoformat(
                        raw_reset.replace("Z", "+00:00")).timestamp()
                except (ValueError, TypeError, AttributeError, OverflowError):
                    return None
            short_reset = reset_time(short_window)
            remaining = [1 - w["used_percent"] / 100 for w in windows
                         if type(w.get("used_percent")) in (int, float) and not w.get("reset_passed")]
            # ``binding`` carries the host's ``dispatch_block`` verdict (subscription_gateway).
            candidate = {**binding,
                         "account_refs": sorted(self._binding_account_refs(binding, connection, owner.get("groups", {}))),
                         "account_pools": self._binding_pool_entries(binding, connections, pool_limits, owner.get("groups", {})),
                         "runnable": binding["binding_id"] in runnable, "quota": quota,
                                "native_account": native,
                                "native_subscription_evidence": (
                                    native_subscription_evidence(connection, quota_view, now=allowance_now)
                                    if native and binding["executor_id"] == "codex" and cost_class == "subscription"
                                    and not explicit_cost_class(binding, connection, owner) else {}),
                                "eta_seconds": throughput_estimate["eta_seconds"],
                                "throughput": throughput_estimate,
                                "quota_admission": admission,
                                "executor_available": executors.get(binding["executor_id"], {}).get("cli_available"),
                               "account_ref": connection.get("account_ref") or connection.get("connection_id"),
                               "review_connection": {"auth_method": connection.get("auth_method"),
                                   "protocol_family": connection.get("protocol_family"),
                                   "relay_required": connection.get("auth_method") == "api_key",
                                   "base_url": connection.get("base_url"),
                                   "native_endpoint": binding.get("native_endpoint", "")},
                               "review_lease_provider": review_lease_provider,
                               "metadata": metadata.get(binding["model_id"], {}),
                               "weekly_headroom": next((1 - w["used_percent"] / 100 for w in windows
                                   if w.get("window") in {"weekly", "7d", "week"} and type(w.get("used_percent")) in (int, float)), None),
                               "quota_headroom": min(remaining, default=None),
                               "task_weekly_fraction": fraction(weekly_window), "task_short_fraction": fraction(short_window),
                               "short_headroom": 1 - short_window["used_percent"] / 100 if type(short_window.get("used_percent")) in (int, float) else None,
                               "short_resets_at": short_reset,
                               "weekly_resets_at": reset_time(weekly_window),
                               "paced_provider": paced_provider,
                               # Where the weekly figure came from, or why there is none.
                               "weekly_pace_input": pace_input,
                               "credit_multiplier": (
                                   resolve_credit_multiplier(binding, owner, observed_multipliers=observed_multipliers)["effective"]
                                   or credit_multiplier_for(binding, owner)
                               ),
                               "credit_multiplier_info": resolve_credit_multiplier(
                                   binding, owner, observed_multipliers=observed_multipliers
                               ),
                               "cost_class": cost_class, "resources": resources,
                               **({"stall_stats": self._stall_rate_stats(
                                      binding,
                                      kind="review" if (task.kind == "review" or getattr(task, "agent_role", "") == "reviewer") else task.kind,
                                      now=allowance_now,
                                  )}
                                  if (task.kind in {"code", "review"} or getattr(task, "agent_role", "") == "reviewer")
                                  and getattr(self, "_task_store", None) is not None
                                  else {})}
            if role == "planner" and binding["executor_id"] in {"codex", "claude_code"}:
                # The native planner runs a managed session. Only OpenCode's
                # planner currently receives gateway or lease binding context.
                candidate["planner_transport_supported"] = is_native_route(binding["executor_id"], connection)
            # Evaluate the same pure hard filters before spending a probe. A
            # catalog entry excluded by scope, quota or calibration costs no call.
            task_verifiability = str(getattr(task, "verifiability", "") or "")
            task_change_risk = str(getattr(task, "change_risk", "") or getattr(goal, "risk_tier", "") or "")
            try:
                select_model([{**candidate, "availability": {"state": "AVAILABLE"}}],
                    difficulty=task.difficulty, kind=task.kind, role=role, profiles=profiles,
                    capability_table=capability_table, allow_paid=allow_paid,
                    context_need=getattr(task, "context_need", 0) + self._routing_context_tokens(task, goal),
                    needs=getattr(task, "needs", ()), overrides=owner.get("bindings", {}),
                    refused_models=refused_models, author_model=by_id.get(author_binding, {}).get("model_id", ""), author_models=chain_models, author_executors=chain_executors,
                    reset_signal=signal, reset_buffer=owner.get("reset_buffer", .03),
                    weekly_pace=pace, groups=owner.get("groups", {}),
                    window_pool=pool_refs, quota_held_binding=quota_held_binding,
                    executor_timeouts=executor_timeouts,
                    verifiability=task_verifiability, change_risk=task_change_risk)
                can_probe = True
            except ValueError:
                can_probe = False
            candidate["availability"] = self._routing_availability(binding, connection, allow_paid=allow_paid,
                cost_class=cost_class, readonly=forecast,
                probe_allowed=(probe_availability and not forecast and can_probe
                               and (admission or {}).get("decision") != "quota_wait"
                               and self._routing_probe_window_allowed(goal)),
                history=availability_history.get(binding["binding_id"], ()),
                runnable=binding["binding_id"] in runnable)
            candidates.append(candidate)
        inherit_group_availability(candidates, owner.get("groups", {}), paced_providers)
        if planner_refusals:
            # A cached unverified route or a cooling upstream is not a ready replacement.
            candidates = [c for c in candidates if c["availability"].get("state") in {"AVAILABLE", "READY"}
                          and (c.get("quota") or {}).get("reason") != "liveness_cooldown"
                          and (c.get("quota") or {}).get("decision") != "error"]
        # Legacy labels only identify optional pins; unpinned tasks use the full pool.
        entry = self._store.get_agent_roster_public()["roles"].get(role, {})
        # A Goal's pin names its authoring route; a review is never pinned to it, because the
        # reviewer must differ from the author (Owner 2026-12-09, #1956).
        reviewing = task.kind == "review" or task.agent_role == "reviewer"
        goal_pin = "" if reviewing else getattr(goal, "binding_ref", "")
        pin = goal_pin or (entry.get("binding_id", "") if entry.get("pin") else "")
        failed = by_id.get(failed_binding, {})
        tier = failed_tier if failed_tier is not None else (
            capability(served_model(failed.get("model_id", ""), owner.get("groups", {})), profiles.get(failed_binding, {}),
                       task.kind, task.difficulty)[0] if failed_binding else 0)
        floor_bindings = avoid_bindings if stall_floor_bindings is None else stall_floor_bindings
        if floor_bindings and (type(stall_tier) is not int or not 1 <= stall_tier <= 5):
            # No recorded tier for the stalled attempt: its binding's own measured tier is the floor.
            from .routing_capabilities import tier_detail
            stall_tier = max((tier_detail(served_model(by_id[ref]["model_id"], owner.get("groups", {})),
                                          profiles.get(ref, {}), task.kind, task.difficulty,
                                          capability_table, owner.get("bindings", {}).get(ref, {}))["tier"]
                              for ref in floor_bindings if ref in by_id), default=0)
        feedback = None
        if os.environ.get("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED") == "1":
            from .multi_account.dispatch import routing_feedback_snapshot
            feedback = routing_feedback_snapshot()
        task_verifiability = str(getattr(task, "verifiability", "") or "")
        task_change_risk = str(getattr(task, "change_risk", "") or getattr(goal, "risk_tier", "") or "")
        try:
            decision = select_model(candidates, difficulty=task.difficulty, kind=task.kind, role=role,
                                profiles=profiles, pin=pin, capability_table=capability_table, allow_paid=allow_paid,
                                context_need=getattr(task, "context_need", 0) + self._routing_context_tokens(task, goal),
                                needs=getattr(task, "needs", ()), overrides=owner.get("bindings", {}),
                                reset_signal=signal, reset_buffer=owner.get("reset_buffer", .03),
                                refused_models=refused_models, refusal_tier=tier if refused_models else 0,
                                author_model=by_id.get(author_binding, {}).get("model_id", ""), author_models=chain_models, author_executors=chain_executors,
                                failed_model=failed.get("model_id", ""), failed_tier=tier,
                                exploration_draw=1.0 if forecast or quota_held_binding else random.random(),
                                account_feedback=feedback, weekly_pace=pace,
                                avoid_bindings=tuple(avoid_bindings),
                                stall_tier=stall_tier if avoid_bindings and type(stall_tier) is int else 0,
                                groups=owner.get("groups", {}), window_pool=pool_refs,
                                in_flight_by_upstream=in_flight_by_upstream,
                                pool_limits=pool_limits,
                                rpm_by_pool=rpm_by_pool,
                                tpm_by_pool=tpm_by_pool, executor_timeouts=executor_timeouts,
                                quota_held_binding=quota_held_binding,
                                quota_preferred_tier=quota_preferred_tier, review_outlook=review_outlook,
                                verifiability=task_verifiability, change_risk=task_change_risk)
            decision["context_packet_reservation"] = 16384 + 256
            if window_pool is not None:
                decision["pool_source"] = window_pool["pool_source"]
                decision["pool_size"] = len(pool_refs)
            if owner.get("group_errors"):
                decision["group_errors"] = list(owner["group_errors"])
            return decision
        except ValueError as exc:
            error = TaskStoreError(str(exc))
            error.decision = getattr(exc, "decision", {"reason": str(exc)})
            if owner.get("group_errors") and isinstance(error.decision, dict):
                error.decision["group_errors"] = list(owner["group_errors"])
            if window_pool is not None and isinstance(error.decision, dict):
                error.decision["pool_source"] = window_pool["pool_source"]
                error.decision["pool_size"] = len(pool_refs)
            raise error from exc

    def _binding_account_refs(self, binding: Mapping[str, Any], connection=None, groups=None) -> frozenset[str]:
        from .routing_inputs import binding_accounts, routing_group_id
        from .resource_allowances import gateway_connection
        if connection is None:
            connection = next((c for c in self._store.list_connections_public()
                               if c["connection_id"] == binding.get("connection_id")), {})
        if not gateway_connection(connection):
            ref = connection.get("account_ref")
            return frozenset({ref}) if ref else frozenset()
        if groups is None and routing_group_id(binding.get("model_id")):
            groups = self._routing_groups()
        return binding_accounts(binding.get("model_id"),
                                getattr(self, "_magpie_provider_accounts", {}), groups)

    def _group_failure_members(self, binding, detail, groups=None):
        """Attribute only explicitly named declared members, never every group account."""
        import re
        from .routing_inputs import binding_accounts, group_members, routing_group_id, upstream_namespace
        if not routing_group_id(binding.get("model_id")):
            return ()
        members = group_members(binding.get("model_id"), self._routing_groups() if groups is None else groups)
        # Keep version dots and complete paths. Sentence punctuation must not
        # hide the last member of an ambiguous list. Account refs stay opaque.
        tokens = {token.rstrip(".") for token in re.findall(r"[\w./-]+", detail or "")}
        models = {token.casefold() for token in tokens}
        providers = getattr(self, "_magpie_provider_accounts", {})
        named = tuple(m for m in members if m.casefold() in models or upstream_namespace(m) in models
                      or binding_accounts(m, providers).intersection(tokens))
        # A list of alternatives does not identify which account refused.
        sources = {binding_accounts(m, providers) or upstream_namespace(m) for m in named}
        return named if len(sources) == 1 else ()

    def _binding_pool_entries(self, binding, connections, pool_limits, groups=None):
        from .routing_inputs import binding_accounts, binding_pools, effective_pool_limit_for, routing_group_id
        from .resource_allowances import gateway_connection
        # A provider name may itself be an Owner-configured shared pool
        # target, even without its own cap. Keep that counter for every route.
        key = self._binding_pool_key(binding, connections)
        entries = {}
        if key:
            pool, caps = effective_pool_limit_for(key, pool_limits)
            entries[pool] = caps
        connection = connections.get(binding.get("connection_id"), {})
        if not gateway_connection(connection):
            return list(entries.items())
        model_id = binding.get("model_id")
        if routing_group_id(model_id) and groups is None:
            groups = self._routing_groups()
        for namespace in binding_pools(model_id, groups):
            if not namespace:
                continue
            pool, caps = effective_pool_limit_for(namespace, pool_limits)
            refs = binding_accounts(namespace + "/_", getattr(self, "_magpie_provider_accounts", {}))
            # Count each pool and each proven account once, including when
            # two differently named providers use the same account.
            for counter in (pool, *("account:" + ref for ref in refs)):
                previous = entries.setdefault(counter, {})
                for cap, value in caps.items():
                    previous[cap] = min(previous.get(cap, value), value)
        return list(entries.items())

    @staticmethod
    def _binding_pool_key(
        binding: Mapping[str, Any],
        connections: Mapping[str, Mapping[str, Any]],
        pool_limits: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> str:
        from .routing_inputs import pool_key_for_upstream, upstream_namespace
        pool_key = upstream_namespace(binding.get("model_id"))
        if not pool_key:
            conn = connections.get(binding.get("connection_id") or "", {})
            pool_key = str(conn.get("account_ref") or conn.get("connection_id") or "").lower()
        return pool_key_for_upstream(pool_key, pool_limits) if pool_key else ""

    def _magpie_usage_rows(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        path = (
            self._refresh_magpie_usage_cache(max_age_seconds=10.0, last="5m", timeout=3.0)
            if refresh
            else self._magpie_usage_cache_path()
        )
        if not path.is_file():
            return []
        try:
            from .magpie_usage_ingest import read_cache
            return read_cache(path)
        except OSError:
            return []

    def _observed_credit_multipliers(self) -> dict[str, dict[str, Any]]:
        from .routing_inputs import observed_credit_multipliers
        rows = self._magpie_usage_rows()
        return observed_credit_multipliers(rows) if rows else {}

    def _record_live_pool_dispatch(self, pool_key: str, *, now: float | None = None, tokens: int = 0) -> None:
        if not pool_key:
            return
        ts = time.time() if now is None else float(now)
        lock = getattr(self, "_live_pool_lock", None) or nullcontext()
        with lock:
            entries = getattr(self, "_live_pool_dispatches", None)
            if entries is None:
                entries = []
                self._live_pool_dispatches = entries
            entries.append((ts, pool_key, max(0, int(tokens))))
            cutoff = ts - 300.0
            if entries and entries[0][0] < cutoff:
                self._live_pool_dispatches = [item for item in entries if item[0] >= cutoff]

    def _recent_pool_rates(
        self,
        pool_limits: Mapping[str, Mapping[str, Any]] | None,
        *,
        window_seconds: float = 60.0,
        now: float | None = None,
    ) -> tuple[dict[str, int], dict[str, int]]:
        from .routing_inputs import pool_key_for_upstream
        has_rate_caps = any(
            isinstance(cfg, Mapping) and (
                (isinstance(cfg.get("rpm_limit"), int) and cfg["rpm_limit"] > 0)
                or (isinstance(cfg.get("tpm_limit"), int) and cfg["tpm_limit"] > 0)
            )
            for cfg in (pool_limits or {}).values()
        )
        ref_now = time.time() if now is None else float(now)
        cutoff = ref_now - window_seconds
        rows = self._magpie_usage_rows(refresh=(now is None and has_rate_caps))
        rpm: dict[str, int] = {}
        tpm: dict[str, int] = {}
        for row in rows:
            raw_time = row.get("time")
            if not isinstance(raw_time, str) or not raw_time:
                continue
            try:
                ts = datetime.fromisoformat(raw_time.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            if ts < cutoff:
                continue
            served = str(
                row.get("served_model") or row.get("served")
                or row.get("asked_model") or row.get("model") or ""
            ).strip().lower()
            raw_pool = served.split("/", 1)[0] if "/" in served else ""
            key = pool_key_for_upstream(raw_pool, pool_limits) if raw_pool else ""
            if not key:
                continue
            rpm[key] = rpm.get(key, 0) + 1
            tokens = row.get("tokens") if isinstance(row.get("tokens"), Mapping) else row
            tok = 0
            for field in ("input", "in", "cache_read", "cache_write", "output", "out", "reasoning"):
                if field == "in" and "input" in tokens:
                    continue
                if field == "out" and "output" in tokens:
                    continue
                val = tokens.get(field)
                if type(val) in (int, float) and val > 0:
                    tok += int(val)
            tpm[key] = tpm.get(key, 0) + tok
        live_entries = getattr(self, "_live_pool_dispatches", None)
        if live_entries:
            lock = getattr(self, "_live_pool_lock", None) or nullcontext()
            with lock:
                snapshot = list(live_entries)
            live_rpm: dict[str, int] = {}
            live_tpm: dict[str, int] = {}
            for ts, key, est_tok in snapshot:
                if ts < cutoff:
                    continue
                norm_key = pool_key_for_upstream(key, pool_limits) or key
                live_rpm[norm_key] = live_rpm.get(norm_key, 0) + 1
                if est_tok > 0:
                    live_tpm[norm_key] = live_tpm.get(norm_key, 0) + est_tok
            for key, cnt in live_rpm.items():
                if cnt > rpm.get(key, 0):
                    rpm[key] = cnt
            for key, tok in live_tpm.items():
                if tok > tpm.get(key, 0):
                    tpm[key] = tok
        return rpm, tpm

    def _in_flight_by_upstream(
        self,
        bindings_by_id: Mapping[str, Mapping[str, Any]],
        connections: Mapping[str, Mapping[str, Any]],
        *,
        exclude_task_id: str | None = None,
        fail_closed: bool = False,
        pool_limits: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> dict[str, int]:
        """Count active RUNNING or claimed tasks grouped by physical upstream pool (#1533)."""
        task_store = getattr(self, "_task_store", None)
        conn = getattr(task_store, "_conn", None)
        if conn is None:
            return {}
        now_ms = int(time.time() * 1000)
        counts: dict[str, int] = {}
        lock = getattr(task_store, "_lock", None) or nullcontext()
        try:
            with lock:
                has_claims = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'platform_coordinator_claims'"
                ).fetchone()
                if has_claims:
                    rows = conn.execute(
                        "SELECT id, binding_ref FROM tasks WHERE status = 'RUNNING' AND binding_ref != '' "
                        "UNION "
                        "SELECT t.id, t.binding_ref FROM tasks t "
                        "JOIN platform_coordinator_claims c ON c.task_id = t.id "
                        "WHERE c.status = 'ACTIVE' AND c.expires_at_ms > ? AND t.binding_ref != ''",
                        (now_ms,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT id, binding_ref FROM tasks WHERE status = 'RUNNING' AND binding_ref != ''"
                    ).fetchall()
        except sqlite3.Error as exc:
            logging.getLogger(__name__).warning("pool concurrency count failed: %s", exc)
            if fail_closed:
                raise TaskStoreError("QUOTA_WAIT:pool_concurrency_check_failed") from exc
            return {}
        for row in rows:
            if exclude_task_id and str(row["id"] or "") == exclude_task_id:
                continue
            bref = str(row["binding_ref"] or "")
            binding = bindings_by_id.get(bref)
            if not binding:
                continue
            for pool_key, _ in self._binding_pool_entries(binding, connections, pool_limits):
                counts[pool_key] = counts.get(pool_key, 0) + 1
        return counts

    def _live_window_pool(self) -> list[dict[str, Any]]:
        """Bindings a continuous Owner window's Goals may run on now (Owner decision 2026-11-17, #1667)."""
        from .owner_window import live_pool
        return live_pool(self._store)

    def _routing_window_pool(self, goal: Any) -> dict[str, Any] | None:
        """The pool routing must stay inside: the one dispatch will check, or None outside Owner windows.

        A missing or unreadable admission receipt leaves routing unfiltered: dispatch
        refuses that Task anyway, and an admission still being written has none yet.
        """
        from .window_pool import goal_window_pool
        task_store = getattr(self, "_task_store", None)
        if task_store is None or not goal or not getattr(goal, "window_id", "") or not getattr(goal, "id", ""):
            return None
        try:
            return goal_window_pool(task_store, goal.id, goal.window_id)
        except (ValueError, AttributeError):
            return None

    def _routing_groups(self) -> Mapping[str, Any]:
        """The Owner's declared Magpie routing groups; unreadable overrides declare none."""
        from .routing_inputs import read_overrides
        try:
            return read_overrides(getattr(self._store, "_state_path", None)).get("groups", {})
        except ValueError:
            return {}

    def _routing_paid_allowed(self, goal: Any, owner: Mapping[str, Any] | None = None) -> bool:
        # Owner configuration names a specific active window; a generic setting
        # or a caller-supplied task flag cannot enable paid spend.
        if not goal or not getattr(goal, "window_id", ""):
            return False
        try:
            window = self._control_store.get_window(goal.window_id)
            if window.status != "ACTIVE":
                return False
            binding = self._control_store.window_policy_binding(goal.window_id)
            return (binding.get("authority", {}).get("allow_paid_api") is True
                    or goal.window_id in (owner or {}).get("paid_api_windows", []))
        except (AttributeError, KeyError, TaskStoreError):
            return False

    def _routing_bind_discovered(self) -> None:
        """Use sanitized, host-observed listings from every connection.

        Listing is not availability. This hook never discovers keys or performs
        inference. Explicit refs and disabled state are preserved. Automatic
        native refs are scoped to the generation that listed the model.
        """
        supplemental = getattr(self, "_routing_connection_catalogs", {})
        for connection in self._store.list_connections_public():
            connection_id = connection["connection_id"]
            self._store.bind_discovered_catalog(connection_id, supplemental.get(connection_id))

    def _routing_probe_window_allowed(self, goal: Any) -> bool:
        if getattr(self, "_availability_probe", None) is not None:
            return True  # Explicit trusted callback, also the provider-free fake seam.
        if not goal or not getattr(goal, "window_id", ""):
            return False
        try:
            window = self._control_store.get_window(goal.window_id)
            authority = self._control_store.window_policy_binding(goal.window_id).get("authority", {})
            return (window.status == "ACTIVE"
                    and authority.get("model_call_limit") != 0 and authority.get("provider_call_limit") != 0
                    and (window.continuous or datetime.fromisoformat(window.expires_at.replace("Z", "+00:00")).timestamp() > time.time()))
        except (AttributeError, KeyError, TypeError, ValueError, TaskStoreError):
            return False

    def _routing_availability_history(self) -> dict[str, list[Any]]:
        """One snapshot per selection, bounded to the latest 20 tasks per binding."""
        store = getattr(self, "_task_store", None)
        if store is None:
            return {}
        # Parking or replacing an attempt can touch updated_at after a terminal
        # refusal. Replay budget parks and typed route holds at the original
        # failure time, so bookkeeping cannot extend them or reorder evidence.
        rows = store._conn.execute(
            "SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY binding_ref "
            "ORDER BY updated_at DESC, rid DESC) AS recency FROM (SELECT rowid AS rid, id AS task_id, execution_id, binding_ref, status, "
            "failure_classification, failure_detail, CASE WHEN "
            "(status = 'BLOCKED' AND failure_classification = 'routing_retry_budget_exhausted') "
            "OR (status = 'FAILED' AND failure_classification GLOB "
            "'codex_turn_failed:resource_pool_no_matching_binding:*') "
            "THEN COALESCE(NULLIF(failure_at, ''), updated_at) "
            "ELSE updated_at END AS updated_at FROM tasks)) "
            "WHERE recency <= 20 ORDER BY binding_ref, recency DESC").fetchall()
        result: dict[str, list[Any]] = {}
        for row in rows:
            if row["status"] == "BLOCKED" and row["failure_classification"] == "routing_retry_budget_exhausted":
                # The park overwrote the attempt's own class; restore it so routing
                # reads the same evidence it would have from the unparked row (#1871).
                attempt = _parked_attempt_classification(row)
                if not attempt:
                    continue  # a park without a recorded attempt class is no failure evidence
                row = {key: row[key] for key in row.keys()}
                row["failure_classification"] = attempt
            result.setdefault(row["binding_ref"], []).append(row)
        # Planner attempts are evidence too (#1300); the replay reads rows oldest first.
        for binding_ref, planner_rows in _planner_history_rows(store._conn).items():
            merged = list(result.get(binding_ref, ())) + planner_rows
            result[binding_ref] = sorted(merged, key=lambda item: _iso_epoch(item["updated_at"]) or 0.0)
        self._share_model_refusals(result)
        return result

    def _share_model_refusals(self, history: dict[str, list[Any]]) -> None:
        """Give each binding the model refusals its siblings on the same route received (#1945).

        "Model not supported" is the upstream's answer for a (connection, model), whatever
        agent harness sent the request, so a refusal seen through Claude Code also rests the
        Codex binding of the same route. Only refusals that name the model are shared; a
        sibling's own later success still wins, because replay is in time order.
        """
        from ..model_access.contracts import anthropic_endpoint
        from .resource_allowances import gateway_connection
        try:
            bindings = self._store.list_bindings_public()
            # Every endpoint an agent may use on the connection must be the gateway: a
            # separate Anthropic URL (Claude Code's) is another upstream.
            gateways = {c["connection_id"] for c in self._store.list_connections_public()
                        if gateway_connection(c) and all(gateway_connection({"base_url": url})
                                                         for url in (anthropic_endpoint(c),) if url)}
        except Exception:  # noqa: BLE001 - sharing is advisory; each binding keeps its own evidence
            return
        # Only a gateway forwards every agent's request for a model to the same upstream,
        # so only there does one agent's refusal speak for the others; a direct connection
        # may serve different endpoints (e.g. a separate Anthropic one) per executor.
        route = {b.get("binding_id"): (b.get("model_id"), b.get("connection_id")) for b in bindings
                 if b.get("binding_id") and b.get("model_id") and b.get("connection_id") in gateways}
        members: dict[tuple[Any, Any], list[str]] = {}
        for binding_id, key in route.items():
            members.setdefault(key, []).append(binding_id)
        shared: dict[str, list[Any]] = {}
        for ref, rows in history.items():
            siblings = [other for other in members.get(route.get(ref), ()) if other != ref]
            if not siblings:
                continue
            for row in rows:
                marker = _provider_model_refusal(row)
                if marker is None:
                    continue
                copy = {key: row[key] for key in row.keys()}
                copy.update(binding_ref=None, status="FAILED", failure_classification=f"MODEL_UNAVAILABLE:{marker}")
                for other in siblings:
                    shared.setdefault(other, []).append({**copy, "binding_ref": other})
        for other, rows in shared.items():
            merged = history.setdefault(other, []) + rows
            merged.sort(key=lambda item: _iso_epoch(item["updated_at"]) or 0.0)
            history[other] = merged

    def _availability_config_version(self, binding: Mapping[str, Any], connection: Mapping[str, Any]) -> str:
        """Stable hash of public routing/endpoint fields so config edits clear stale probe holds."""
        payload = {
            "binding": {k: binding.get(k) for k in ("binding_id", "model_id", "executor_id", "native_endpoint",
                                                   "enabled", "cost_class", "updated_at")},
            "connection": {k: connection.get(k) for k in ("connection_id", "base_url", "auth_method",
                                                          "account_ref", "enabled", "updated_at")},
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]

    def _availability_catalog_digest(self) -> str:
        connections = {c["connection_id"]: c for c in self._store.list_connections_public()}
        items = [
            (b["binding_id"], self._availability_config_version(b, connections.get(b["connection_id"], {})))
            for b in sorted(self._store.list_bindings_public(), key=lambda x: str(x.get("binding_id", "")))
        ]
        return hashlib.sha256(json.dumps(items, sort_keys=True).encode("utf-8")).hexdigest()[:16]

    def _availability_invalidation(self, binding: Mapping[str, Any], connection: Mapping[str, Any], *,
                                   cached_entry: Mapping[str, Any]) -> "tuple[float | None, float | None, str]":
        from .model_availability import CREDIT_RECOVERABLE_REASONS, QUOTA_WINDOW_RECOVERABLE_REASONS
        config_version = self._availability_config_version(binding, connection)
        recovered_at: float | None = None
        credit_recovered_at: float | None = None
        if cached_entry.get("state") in {"UNAVAILABLE", "TRANSIENT"}:
            reason = cached_entry.get("reason")
            observed_at = cached_entry.get("observed_at")
            observed_ts = float(observed_at) if isinstance(observed_at, (int, float)) else None
            account = self._reset_account(connection, binding)
            model_id = str(binding.get("model_id") or "")
            if account and observed_ts is not None:
                if reason in QUOTA_WINDOW_RECOVERABLE_REASONS:
                    try:
                        if self._control_store.quota_resets.released(account, model_id, hit_at=observed_ts, now=time.time()):
                            events = self._control_store.quota_resets.recent([account], since=observed_ts)
                            recovered_at = max((float(e["observed_at"]) for e in events), default=time.time())
                    except Exception:  # noqa: BLE001
                        pass
                elif reason in CREDIT_RECOVERABLE_REASONS:
                    try:
                        events = self._control_store.quota_resets.recent([account], since=observed_ts)
                        credit_events = [e for e in events if "credit" in str(e.get("window") or "").lower()]
                        if credit_events and self._control_store.quota_resets.released(account, model_id, hit_at=observed_ts, now=time.time()):
                            credit_recovered_at = max(float(e["observed_at"]) for e in credit_events)
                    except Exception:  # noqa: BLE001
                        pass
                    if credit_recovered_at is None:
                        reading = getattr(self, "_magpie_account_readings", {}).get(account)
                        if isinstance(reading, Mapping) and reading.get("state") == "FRESH":
                            from ..model_access.quota_forecast import parse_time
                            from .quota_resets import ROOM_LIMIT, may_limit_model
                            obs_at = parse_time(reading.get("observed_at"))
                            credit_windows = [
                                w for w in (reading.get("windows") or ())
                                if isinstance(w, Mapping)
                                and "credit" in str(w.get("name") or "").lower()
                                and may_limit_model(str(w.get("name") or ""), model_id)
                            ]
                            if (obs_at is not None and obs_at > observed_ts and credit_windows
                                    and all(bool(w.get("unlimited"))
                                            or (isinstance(w.get("used_percent"), (int, float))
                                                and float(w["used_percent"]) < ROOM_LIMIT)
                                            for w in credit_windows)):
                                credit_recovered_at = obs_at
        return recovered_at, credit_recovered_at, config_version

    def _routing_availability(self, binding: Mapping[str, Any], connection: Mapping[str, Any], *,
                              allow_paid: bool, cost_class: str, probe_allowed: bool = True,
                              history: Sequence[Any] | None = None, runnable: bool | None = None, readonly: bool = False) -> dict[str, Any]:
        from .model_availability import (AvailabilityCache, NO_CREDITS, NO_CREDITS_TTL_SECONDS,
                                          POOL_NO_MATCH_TTL_SECONDS, codex_pool_no_match_classification,
                                          no_credits_ttl,
                                          REVIEW_REFUSED_RE, REVIEW_REFUSED_TTL_SECONDS,
                                          no_credits_error, observation)
        from ..model_access.contracts import NATIVE_CLI_PROVIDER_FOR_EXECUTOR
        from .subscription_gateway import is_native_route
        if "native_codex_catalog_authority" in binding:
            # A saved binding can outlive its listing, or be replaced during selection.
            if not self._store.native_codex_evidence_matches(binding, connection):
                return {"state": "UNKNOWN", "reason": "unverified"}
            if history is not None:
                history = [row for row in history if "binding_ref" in row.keys()
                           and row["binding_ref"] == binding["binding_id"]]
        cache = getattr(self, "_availability_cache", None)
        if cache is None:
            path = getattr(self._store, "_state_path", None)
            cache = AvailabilityCache(Path(path).with_name("model_availability.json") if path else None)
            if not readonly:
                self._availability_cache = cache
        if readonly:
            # Replay evidence in a disposable cache; remember() must never persist it.
            from copy import deepcopy
            snapshot = AvailabilityCache()
            with cache.lock:
                snapshot.entries = deepcopy(cache.entries)
            cache = snapshot
            probe_allowed = False
        if history is None:
            history = self._routing_availability_history().get(binding["binding_id"], ())
        pool_failure = (
            codex_pool_no_match_classification(
                binding_ref=binding["binding_id"], model_id=binding.get("model_id", ""),
                connection_id=connection.get("connection_id", ""), base_url=connection.get("base_url", ""),
                auth_method=connection.get("auth_method", ""),
            ) if binding.get("executor_id") == "codex" else None
        )
        reason_pool_no_match = "resource_pool_no_matching_binding"
        cache_key = cache.key(binding, connection)
        typed_hold_at = max((_iso_epoch(row["updated_at"]) or 0.0 for row in history
                             if pool_failure and row["failure_classification"] == pool_failure
                             and row["status"] == "FAILED"), default=0.0)
        for row in history:
            try:
                at = datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError):
                continue
            entry = cache.entries.get(cache_key, {})
            classification = row["failure_classification"] or ""
            exact_pool_failure = row["status"] == "FAILED" and pool_failure and classification == pool_failure
            observed_at = entry.get("observed_at", 0)
            typed_tie = exact_pool_failure and at == observed_at and entry.get("reason") != reason_pool_no_match
            if at <= observed_at and not typed_tie:
                continue
            successful = row["status"] in {"COMPLETED", "READY_FOR_REVIEW"} or classification in _SUCCESS_EVIDENCE_CLASSES
            hold_at = max(typed_hold_at, entry.get("observed_at", 0)
                          if entry.get("reason") == reason_pool_no_match else 0)
            protected_hold = pool_failure and hold_at and at < hold_at + POOL_NO_MATCH_TTL_SECONDS
            if protected_hold and classification != pool_failure and not successful:
                continue
            if successful:
                if protected_hold:
                    verified_at = self._codex_pool_success_at(row, pool_failure)
                    if verified_at is None or verified_at <= max(hold_at, entry.get("observed_at", 0)):
                        continue
                    at = verified_at
                cache.remember(binding, connection, observation(now=at, success=True))
            elif classification == PLANNER_REPEAT_REASON:
                cache.remember(binding, connection, observation(now=at, state="UNAVAILABLE",
                    reason=PLANNER_REPEAT_REASON, ttl_seconds=PLANNER_REPEAT_TTL_SECONDS))
            elif exact_pool_failure:
                cache.remember(binding, connection, observation(
                    now=at, state="UNAVAILABLE", reason=reason_pool_no_match,
                    ttl_seconds=POOL_NO_MATCH_TTL_SECONDS))
            # Durable executors store "MODEL_UNAVAILABLE:<marker>"; the ordinary path stores the bare class.
            elif (refused := REVIEW_REFUSED_RE.search(f"{classification} {row['failure_detail'] or ''}")):
                cache.remember(binding, connection, observation(now=at, state="UNAVAILABLE",
                    reason=refused.group(1), ttl_seconds=REVIEW_REFUSED_TTL_SECONDS))
            elif classification == "MODEL_UNAVAILABLE" or classification.startswith("MODEL_UNAVAILABLE:"):
                cache.remember(binding, connection, observation(now=at, error=row["failure_detail"] or classification))
            # The upstream refused the model itself, though the executor named the failure
            # otherwise (codex_turn_failed: "... model is not supported"; #1945).
            elif _provider_model_refusal(row):
                cache.remember(binding, connection, observation(now=at, error=row["failure_detail"]))
            # A billing refusal (402 "Insufficient credits", 429 "Credits exhausted")
            # is not a rate limit: the upstream stays unpaid until credits are
            # bought, so the binding is UNAVAILABLE for a week instead of being
            # re-offered on every dispatch (#1525).
            elif row["status"] == "FAILED" and (
                    classification == "provider_no_credits" or no_credits_error(row["failure_detail"] or "")):
                cache.remember(binding, connection, observation(
                    now=at, state="UNAVAILABLE", reason=NO_CREDITS,
                    ttl_seconds=no_credits_ttl(binding.get("model_id"))))
            elif row["status"] == "FAILED" and any(marker in classification.lower() for marker in
                    ("timeout", "network_provider", "api_error_429", "api_error_5", "rate_limit")):
                cache.remember(binding, connection, observation(now=at, error="transient"))
        recovered_at, credit_recovered_at, config_version = self._availability_invalidation(
            binding, connection, cached_entry=cache.entries.get(cache.key(binding, connection), {}),
        )
        probe = getattr(self, "_availability_probe", None)
        live = (os.environ.get("REVERSE_AGENT_MODEL_CONTROL_LIVE") == "1"
                and os.environ.get("REVERSE_AGENT_ROUTING_PROBES") == "1")
        result = cache.check(binding, connection,
                           probe=probe or self._probe_routing_binding,
                           allow_probe=probe_allowed and (probe is not None or live) and (cost_class != "paid_api" or allow_paid),
                           recovered_at=recovered_at,
                           credit_recovered_at=credit_recovered_at,
                           config_version=config_version,
                           probe_gate=lambda: self._probe_quota_hold(binding))
        if result.get("reason") in {"quota_recovered", "config_changed"} and not readonly:
            pool_verifier = getattr(self, "_pool_verifier", None)
            if pool_verifier is not None and hasattr(pool_verifier, "clear_tried"):
                pool_verifier.clear_tried(binding.get("binding_id"))
        # Probe protection also covers relay executors. A local login only
        # establishes readiness on the connection that actually uses it.
        if connection.get("auth_method") != "external_cli_session" or result["state"] not in {"UNKNOWN", "TRANSIENT"}:
            return result
        if runnable is None:
            runnable = binding["binding_id"] in self._runnable_bindings()
        if not runnable:
            return result
        executor_id = binding["executor_id"]
        if executor_id not in NATIVE_CLI_PROVIDER_FOR_EXECUTOR:
            return {"state": "READY", "reason": "external_session_ready"}
        if (is_native_route(executor_id, connection)
                and self._store.get_executor_public(executor_id).get("readiness_status") == "managed_login_ready"):
            return {"state": "READY", "reason": "managed_login_ready"}
        return result

    def _codex_pool_success_at(self, row: Mapping[str, Any], pool_route: str) -> float | None:
        store = getattr(self, "_task_store", None)
        if store is None or not {"task_id", "execution_id"} <= set(row.keys()):
            return None
        event = store._conn.execute(
            "SELECT timestamp, metadata FROM task_events WHERE task_id = ? AND type = 'EXECUTOR_COMPLETED' "
            "ORDER BY seq DESC LIMIT 1", (row["task_id"],),
        ).fetchone()
        if event is None:
            return None
        try:
            fields = json.loads(event["metadata"])
        except (TypeError, ValueError):
            return None
        if (isinstance(fields, dict) and fields.get("executor_kind") == "codex"
                and fields.get("execution_id") == row["execution_id"] and fields.get("codex_pool_route") == pool_route):
            return _iso_epoch(event["timestamp"])
        return None

    def _probe_quota_hold(self, binding: Mapping[str, Any]) -> str | None:
        """Why an availability probe must not call this binding now, else None (#1948).

        A probe is a real request to the upstream. When the account already refused a
        run, Magpie reads it as used up, or it is quarantined, a probe only adds a 429
        to an account known to be spent (894 such probe failures in Magpie's log by
        2026-12-08). Only those hard readings hold a probe: a forecast that a whole
        task would not fit (``predicted_insufficient``, ``almost_exhausted``) leaves
        room for a 4-token check, and a stall cooldown is how recovery is observed.
        Unreadable quota never holds a probe.
        """
        try:
            verdict = self._quota_check(binding)
        except Exception:  # noqa: BLE001 - the probe path keeps its old behaviour
            return None
        if isinstance(verdict, Mapping) and verdict.get("decision") == "switch":
            reason = str(verdict.get("reason") or "")
            if reason == "observed_exhausted":
                # A reading is an estimate, not a refusal: let one probe per upstream per
                # hour test it, or a reading that is wrong for this model (or never
                # resets) would hold it forever (Owner 2026-12-08).
                upstream = str(verdict.get("provider") or binding.get("model_id") or "")
                tested = self.__dict__.setdefault("_reading_probe_at", {})
                with self.__dict__.setdefault("_reading_probe_lock", threading.Lock()):
                    now = time.time()
                    if now - tested.get(upstream, float("-inf")) >= READING_PROBE_INTERVAL_SECONDS:
                        tested[upstream] = now
                        return None
                return reason
            if reason in _PROBE_HOLD_REASONS:
                return reason
        return None

    def _probe_routing_binding(self, binding: Mapping[str, Any]) -> Mapping[str, Any]:
        """One tiny request through the host relay's confined transport."""
        from ..model_access.credential_relay import forward_keyless_probe
        from ..model_access.http_safe import urlopen
        from urllib.request import Request
        from urllib.error import HTTPError
        from .model_availability import (availability_error, no_credits_error,
                                         provider_rate_limit_reply)
        def _probe_error_text(raw: bytes) -> str:
            text = raw.decode("utf-8", errors="replace")
            marker = availability_error(text) or no_credits_error(text)
            if marker:
                return marker
            if provider_rate_limit_reply(text):
                return "rate_limited"
            lowered = text.lower()
            for token in ("not_found_error", "invalid_request_error", "cloudflare", "error-1010"):
                if token in lowered:
                    return token
            return "transient"
        snapshot = self._store.resolve_execution_snapshot(binding["binding_id"])
        anthropic = snapshot.protocol_family == "anthropic" and binding["executor_id"] == "claude_code"
        endpoint = "/v1/messages" if anthropic else snapshot.native_endpoint
        body = {"model": snapshot.raw_model_id, "messages": [{"role": "user", "content": "Reply OK"}], "max_tokens": 4}
        if endpoint == "/responses":
            body = {"model": snapshot.raw_model_id, "input": "Reply OK", "max_output_tokens": 4}
        if snapshot.auth_method == "none":
            status, response, _ = forward_keyless_probe(snapshot, body=json.dumps(body).encode(), timeout=10)
            if not 200 <= status < 300:
                return {"ok": False, "status_code": status, "error": _probe_error_text(response)}
            payload = json.loads(response)
            return {"ok": isinstance(payload, dict) and bool(payload.get("choices") or payload.get("content") or payload.get("output"))}
        lease = self._relay_manager.create_lease(snapshot, relay_url=self.relay_url)
        try:
            request = Request(lease.relay_url.rstrip("/") + endpoint, data=json.dumps(body).encode(),
                headers={"Authorization": "Bearer " + lease.lease_id,
                         "Content-Type": "application/json", "User-Agent": "Nerelan/1.0"})
            try:
                with urlopen(request, timeout=10) as response:
                    payload = json.loads(response.read(65536))
                    return {"ok": isinstance(payload, dict) and bool(payload.get("choices") or payload.get("content") or payload.get("output"))}
            except HTTPError as exc:
                return {"ok": False, "status_code": exc.code, "error": _probe_error_text(exc.read(65536))}
        finally:
            self._relay_manager.release_lease(lease.lease_id)

    def _routing_refresh_quota_for_signal(self) -> Mapping[str, Any]:
        """Refresh at selection and again at the real dispatch boundary."""
        from .routing_inputs import reset_decision
        signal = self._routing_reset_signal()
        if reset_decision(signal, now=time.time())["refresh_quota"]:
            previous_quota = self.__dict__.pop("_subscription_quota_cache", None)
            try:
                self._subscription_quotas()
            except Exception:
                if previous_quota is not None:
                    self._subscription_quota_cache = previous_quota
                return {"state": "UNKNOWN", "refresh_failed": True}
        return signal

    def _routing_reset_signal(self) -> Mapping[str, Any]:
        """Injected validated observation; missing reader/fetch failure is UNKNOWN."""
        reader = getattr(self, "_reset_signal_reader", None)
        try:
            value = reader() if reader else None
            return value if isinstance(value, Mapping) else {"state": "UNKNOWN"}
        except Exception:  # noqa: BLE001 - forecasts are optional, never capacity
            return {"state": "UNKNOWN"}

    def _routing_model_metadata(self) -> dict[str, Any]:
        """Consume an already-observed Magpie snapshot, never fetch during routing."""
        snapshot = getattr(self, "_routing_magpie_snapshot", {})
        result = {m["model_id"]: m for m in snapshot.get("models", ()) if isinstance(m, Mapping) and m.get("model_id")}
        result.update(self._store.routing_catalog_metadata())
        return result

    def _routing_context_tokens(self, task: Any, goal: Any) -> int:
        """Reserve packet byte budget before materialization (one byte/token).

        Actual packets are measured at dispatch; this conservative upper bound
        prevents selecting a window that cannot hold the later packet.
        """
        prompt = " ".join(str(getattr(value, field, "") or "") for value, field in
                          ((task, "instruction"), (task, "title"), (goal, "title")))
        return 16384 + 256 + 512 + len(prompt.encode("utf-8"))

    def _resolve_planner_for_goal(self, goal: Any) -> tuple[str, str]:
        """A settled refusal belongs to this planning retry, not general task history."""
        from .goal_service import PlannedTask
        from .quota_guard import LIMIT_HIT_HOLD_SECONDS
        with self._task_store._lock:
            rows = self._task_store._conn.execute(
                "SELECT binding_ref, status, error, settled_at FROM platform_goal_planning_usage "
                "WHERE goal_id=? AND goal_revision=? AND status IN ('FAILED','PLANNED') "
                "AND settled_at<>'' ORDER BY id DESC LIMIT ?",
                (goal.id, goal.revision, PLANNER_HISTORY_ROWS)).fetchall()
        refused: dict[str, float] = {}
        now = time.time()
        for row in rows:
            if row["status"] == "PLANNED":
                break
            if row["error"] not in {"quota_exhausted", "agent_planner_error:quota_exhausted"}:
                continue
            hit_at = _iso_epoch(row["settled_at"])
            ref = row["binding_ref"]
            if (ref and ref not in refused and hit_at is not None
                    and 0 <= now - hit_at < LIMIT_HIT_HOLD_SECONDS and not self._quota_reset_released(ref, hit_at)):
                refused[ref] = hit_at
        if not refused:
            return self._resolve_agent_role("planner")
        # Keep the normal planner's unprivileged resolution. The Goal identifies
        # the attempt only and grants no paid admission or new probing authority.
        task = PlannedTask("planner", "Plan", "Plan", agent_role="planner", difficulty=4, kind="research_design")
        decision = self._resolve_task_model(task, planner_refusals=refused)
        return decision["executor_kind"], decision["binding_ref"]

    def _shares_spent_planner_account(
        self, held: Mapping[str, Any], held_connection: Mapping[str, Any],
        binding: Mapping[str, Any], connection: Mapping[str, Any], groups: Mapping[str, Any], hit_at: float,
    ) -> bool:
        """Only extend a planner refusal to a corroborated sole gateway upstream."""
        from urllib.parse import urlsplit
        from ..model_access.contracts import keyless_gateway_base
        from .resource_allowances import gateway_connection
        from .routing_inputs import group_members, routing_group_id, upstream_namespace
        if not gateway_connection(held_connection) or not gateway_connection(connection):
            return False
        if held["connection_id"] != binding["connection_id"]:
            # gateway_connection checks the configured loopback port. Across
            # IDs require the same keyless service path and account scope too.
            left, right = keyless_gateway_base(held_connection), keyless_gateway_base(connection)
            if not left or not right or held_connection.get("account_ref") != connection.get("account_ref"):
                return False
            a, b = urlsplit(left), urlsplit(right)
            if (a.scheme, a.path) != (b.scheme, b.path):
                return False

        def providers(route: Mapping[str, Any]) -> set[str]:
            model = route["model_id"]
            members = group_members(model, groups) if routing_group_id(model) else (model,)
            return {upstream_namespace(member) for member in members}

        failed = providers(held)
        if len(failed) != 1 or "" in failed or providers(binding) != failed:
            return False
        if connection.get("account_ref"):
            refs = getattr(self, "_magpie_provider_accounts", {}).get(next(iter(failed)), ())
            if tuple(refs) != (connection["account_ref"],):
                return False
        # The same provider name alone is insufficient. Check each model's
        # actual entitlement, account uniqueness, freshness and reset window.
        return bool(self._gateway_upstream_exhausted(held, held_connection, verified_after=hit_at)
                    and self._gateway_upstream_exhausted(binding, connection, verified_after=hit_at))

    def _resolve_agent_role(self, role: str) -> tuple[str, str]:
        """Legacy role resolution; planning also uses the task-aware candidate pool."""
        if role == "planner":
            from .goal_service import PlannedTask
            decision = self._resolve_task_model(PlannedTask("planner", "Plan", "Plan", agent_role="planner",
                                                           difficulty=4, kind="research_design"))
            return decision["executor_kind"], decision["binding_ref"]
        roster = self._store.get_agent_roster_public()
        entry = roster["roles"].get(role)
        if not entry or not entry["available"]:
            raise TaskStoreError(f"agent_role_unfilled:{role}")
        executor_id, binding_id = self._prefer_measured_pairing(role, entry["executor_id"], entry["binding_id"])
        if self._store.get_executor_public(executor_id).get("cli_available") is False:
            raise TaskStoreError(f"executor_unavailable:{executor_id}")
        executor_id, binding_id = self._quota_guarded(role, executor_id, binding_id, roster["roles"],
                                                      standins=roster.get("standins", {}).get(role, ()))
        if block := self._store.get_binding_public(binding_id).get("dispatch_block"):
            from .subscription_gateway import BLOCKED
            raise TaskStoreError(block if block == NATIVE_CODEX_CATALOG_BLOCKED else BLOCKED)
        return executor_id, binding_id

    def _forecast_evidence(self):
        """Only persisted account observations; never refresh or read credentials."""
        with self._task_store._lock:
            return {r["account_ref"]: json.loads(r["evidence_json"]) for r in
                    self._task_store._conn.execute("SELECT account_ref, evidence_json FROM platform_quota_observations")}

    def _account_task_need(self, binding, task, evidence, records):
        connection = self._store.get_connection_public(binding["connection_id"])
        account = connection.get("account_ref") or connection["connection_id"]
        return self._estimate_task_need(account, binding, task, evidence, records)

    def _estimate_task_need(self, account, binding, task, evidence, records):
        from . import quota_reservation
        kind, difficulty = getattr(task, "kind", "code"), getattr(task, "difficulty", "unknown")
        if difficulty == "unknown" and isinstance(self._control_store, PlatformControlStore):
            with self._task_store._lock:
                linked = self._task_store._conn.execute(
                    "SELECT l.plan_task_id, g.tasks_json FROM platform_goal_task_links l JOIN platform_goals g "
                    "ON g.id=l.goal_id AND g.revision=l.goal_revision WHERE l.task_id=?", (task.id,)).fetchone()
            if linked:
                raw = next((item for item in json.loads(linked["tasks_json"]) if item["id"] == linked["plan_task_id"]), None)
                if raw is not None:
                    from .model_router import task_traits
                    difficulty, kind = task_traits(raw)
        need = quota_reservation.task_need(records, binding=binding["binding_id"],
            kind=kind, difficulty=str(difficulty),
            model=binding["model_id"], cold_turn_split=True)
        record_fn = getattr(self._control_store, "quota_calibration_record", None)
        if callable(record_fn):
            rates, cal_evidence = record_fn(account)
        else:
            rates, cal_evidence = self._control_store.quota_calibration(account), {}
        rates = dict(rates)
        live_windows: set[str] = set()
        for window in evidence.get("windows", ()):
            capacity = (window.get("capacity_units") or {}).get("low")
            if quota_reservation._number(capacity) and capacity > 0:
                wname = quota_reservation.canonical_window(window["window"])
                rates[wname] = capacity / 100
                live_windows.add(wname)
        cal_payload = dict(cal_evidence or {})
        if live_windows:
            cal_payload["live_capacity_windows"] = sorted(live_windows)
        return quota_reservation.window_need(
            need,
            account,
            {account: rates},
            calibration_evidence={account: cal_payload},
            now=time.time(),
        )

    def _native_quota_evidence(self, connection, *, refresh: bool = False):
        from . import quota_reservation
        account = connection.get("account_ref") or connection["connection_id"]

        def read(_account):
            if refresh:
                self.__dict__.pop("_subscription_quota_cache", None)
            return self._account_quota_candidates(connection, self._subscription_quotas())

        evidence = quota_reservation.observation(account, read(account), refresh=read if refresh else None)
        if not evidence["fresh"]:
            now = time.time()
            evidence = quota_reservation.aged_evidence(
                self._aged_account_reading(connection, now=now), now=now) or evidence
        return evidence

    def _desktop_alias_estimable(self, connection, model: str) -> bool:
        """Size a proposed alias without persisting an account or enabling a binding."""
        from dataclasses import asdict
        from .goal_service import PlannedTask

        account = connection.account_ref or connection.connection_id
        evidence = self._native_quota_evidence(asdict(connection))
        # Cold start uses no history. Actual headroom is checked again at dispatch.
        proposal = {"binding_id": "", "model_id": model}
        need = self._estimate_task_need(account, proposal, PlannedTask("T001", "", ""), evidence, ())
        return all(window["p80"] is not None for window in need["windows"].values())

    def _native_quota_need(self, binding, task, evidence, records, pace):
        from . import quota_reservation
        need = self._account_task_need(binding, task, evidence, records)
        executor = binding.get("executor_id") or getattr(task, "executor_kind", "")
        if pace.get("enabled") and executor in pace.get("executors", ()):
            need = quota_reservation.release_weekly_reserve(
                need, evidence, release_hours=float(pace.get("reserve_release_hours", 0)), now=time.time())
        return need

    def _goal_quota_fit(self, goal, tasks):
        from . import quota_reservation
        from .usage_ledger import estimation_records
        evidence = self._forecast_evidence()
        bindings = {b["binding_id"]: b for b in self._store.list_bindings_public()}
        records = estimation_records(self._task_store)
        routed = []
        alternatives = []
        chosen = {}
        for task in tasks:
            try:
                if goal.orchestration_mode == "agent_team":
                    ancestry = self._goal_service._review_ancestry(task, {t.id: t for t in tasks})
                    decision = self._resolve_task_model(task, goal=goal, forecast=True,
                        author_models=tuple(chosen[a]["model_id"] for a in ancestry if a in chosen))
                    binding_id = decision["binding_ref"]
                    chosen[task.id] = decision
                else:
                    binding_id = goal.binding_ref
                    decision = {}
                binding = bindings.get(binding_id)
                if binding is None:
                    raise TaskStoreError("binding_unknown")
                if not binding.get("enabled", True) or binding_id not in self._runnable_bindings():
                    raise TaskStoreError("binding_not_runnable")
                connection = self._store.get_connection_public(binding["connection_id"])
                if connection.get("auth_method") != "external_cli_session":
                    raise TaskStoreError("quota_not_observed")
                account = connection.get("account_ref") or connection["connection_id"]
                routed.append({"task_id": task.id, "binding_ref": binding_id, "account_ref": account,
                    "need": self._account_task_need(binding, task, evidence.get(account, {}), records),
                    "routing": decision})
                # An author substitution must not invalidate a later independent reviewer.
                reviewed = any(task.id in self._goal_service._review_ancestry(t, {x.id: x for x in tasks})
                               for t in tasks)
                if not goal.binding_ref and not reviewed:
                    for candidate in decision.get("candidates", ()):
                        other = bindings.get(candidate["binding_id"])
                        if other is None or other["model_id"] == binding["model_id"]:
                            continue
                        conn = self._store.get_connection_public(other["connection_id"])
                        if conn.get("auth_method") != "external_cli_session":
                            continue
                        other_account = conn.get("account_ref") or conn["connection_id"]
                        alternatives.append({"task_id": task.id, "binding_ref": other["binding_id"],
                            "account_ref": other_account, "need": self._account_task_need(other, task,
                                evidence.get(other_account, {}), records)})
            except TaskStoreError as exc:
                routed.append({"task_id": task.id, "account_ref": None, "reason": str(exc)})
        rows = self._control_store.quota_reservations()
        return quota_reservation.goal_fit(routed, evidence, rows, alternatives=alternatives)

    def _pool_hold(self, task, binding: Mapping[str, Any], reason: str, pool_key: str, used: int, cap: int,
                   *, catalog_authority=None, catalog_account=None):
        """Refuse before claim and leave the hold where the quota rerouter reads it (#1533)."""
        self.__dict__.setdefault("_pending_pool_dispatches", {}).pop(task.id, None)
        note = getattr(getattr(self, "_control_store", None), "note_dispatch_hold", None)
        if callable(note):
            verdict = {"decision": "quota_wait", "reason": reason, "pool": pool_key, "used": used, "cap": cap}
            if catalog_authority is None:
                note(task.id, binding_ref=binding["binding_id"], verdict=verdict)
            else:
                with self._control_store._lock, catalog_authority() as current:
                    if not current:
                        raise TaskStoreError(NATIVE_CODEX_CATALOG_BLOCKED)
                    note(task.id, binding_ref=binding["binding_id"], verdict=verdict,
                         catalog_account=catalog_account)
        raise TaskStoreError(f"QUOTA_WAIT:{reason}:{pool_key}:{used}/{cap}")

    def _prepare_task_quota(self, task) -> CatalogQuotaAdmission | dict[str, str] | None:
        """Read quota outside the claim; defer catalog-scoped writes to its transaction."""
        from . import quota_reservation
        from .usage_ledger import estimation_records
        # A dispatch left pending by an earlier preparation that never settled is void.
        self.__dict__.setdefault("_pending_pool_dispatches", {}).pop(task.id, None)
        resume_route = None
        if getattr(task, "status", "") == "QUOTA_WAIT":
            from .goal_service import GoalService
            from dataclasses import replace
            link = self._task_store._conn.execute(
                "SELECT goal_id,plan_task_id,goal_revision FROM platform_goal_task_links WHERE task_id=?", (task.id,)).fetchone()
            if link:
                goal = self._control_store.get_goal(link["goal_id"])
                if goal.revision != link["goal_revision"] or goal.status != "RUNNING":
                    raise TaskStoreError("QUOTA_WAIT:goal_authority_changed")
                if goal.orchestration_mode == "agent_team" and not goal.binding_ref:
                    raw = next((t for t in goal.tasks if t["id"] == link["plan_task_id"]), None)
                    if raw is None:
                        raise TaskStoreError("QUOTA_WAIT:goal_task_missing")
                    planned = GoalService._normalize_task(raw, seq=0)
                    # Review resumes require their frozen author ancestry; never substitute one here.
                    if planned.kind == "review" or planned.agent_role == "reviewer" or planned.artifact_input:
                        raise TaskStoreError("QUOTA_WAIT:review_resume_requires_author_ancestry")
                    try:
                        self.__dict__.pop("_subscription_quota_cache", None)
                        quotas = self._subscription_quotas()
                        # Each native connection is forecast only from its own account's evidence.
                        fresh_evidence = {}
                        for connection_id in dict.fromkeys(b["connection_id"] for b in self._store.list_bindings_public()):
                            try:
                                conn = self._store.get_connection_public(connection_id)
                            except KeyError:
                                continue  # a binding without a connection has no account evidence
                            if conn.get("auth_method") == "external_cli_session":
                                account = conn.get("account_ref") or conn["connection_id"]
                                fresh_evidence[account] = quota_reservation.observation(
                                    account, self._account_quota_candidates(conn, quotas), clock=time.time)
                        decision = self._resolve_task_model(planned, goal=goal, forecast=True,
                                                           quota_evidence=fresh_evidence)
                    except TaskStoreError as exc:
                        raise TaskStoreError("QUOTA_WAIT:no_qualifying_model") from exc
                    if (decision.get("underpowered") and decision.get("reason") != "prior_only_unproven") or decision["executor_kind"] not in {"codex", "claude_code"}:
                        raise TaskStoreError("QUOTA_WAIT:qualifying_native_model_unavailable")
                    if decision["binding_ref"] != task.binding_ref:
                        resume_route = {"goal_id": goal.id, "goal_revision": goal.revision,
                            "source_binding": task.binding_ref, "binding_ref": decision["binding_ref"],
                            "executor_kind": decision["executor_kind"]}
                        task = replace(task, binding_ref=decision["binding_ref"], executor_kind=decision["executor_kind"])
        binding = next((b for b in self._store.list_bindings_public() if b["binding_id"] == task.binding_ref), None)

        def stop_once(reason: str) -> None:
            if (getattr(task, "status", "") == "QUEUED" and task.executor_kind in {"codex", "claude_code"}
                    and self._control_store.block_unstarted_single_run(task, reason)):
                raise TaskStoreError(reason)

        if binding is None:
            if task.executor_kind in {"codex", "claude_code"}:
                stop_once("assistant_binding_unavailable")
                raise TaskStoreError("QUOTA_WAIT:binding_unknown")
            return
        connection = self._store.get_connection_public(binding["connection_id"])
        if (getattr(task, "status", "") == "QUEUED" and task.executor_kind in {"codex", "claude_code"}
                and connection.get("auth_method") == "external_cli_session" and not connection.get("account_ref")
                and self._store.get_executor_public(task.executor_kind).get("readiness_status") == "managed_login_unavailable"):
            stop_once(f"{task.executor_kind}_managed_login_unavailable")
        catalog_scoped = "native_codex_catalog_authority" in binding
        catalog_authority = None
        account = connection.get("account_ref") or connection["connection_id"]
        if catalog_scoped:
            if not self._store.native_codex_evidence_matches(binding, connection):
                stop_once("assistant_binding_unavailable")
                raise TaskStoreError(NATIVE_CODEX_CATALOG_BLOCKED)

            def catalog_authority():
                return self._store.native_codex_admission_authority(binding, connection)

        pool_scope = dict(catalog_authority=catalog_authority, catalog_account=account) if catalog_scoped else {}
        from .routing_inputs import effective_pool_limit_for, effective_pool_limits, read_overrides
        try:
            owner_overrides = read_overrides(getattr(self._store, "_state_path", None))
        except ValueError:
            owner_overrides = {}
        pool_limits = effective_pool_limits(owner_overrides)
        all_bindings = self._store.list_bindings_public()
        bindings_by_id = {b["binding_id"]: b for b in all_bindings}
        list_conns = getattr(self._store, "list_connections_public", None)
        if callable(list_conns):
            conns_by_id = {c["connection_id"]: c for c in list_conns()}
        else:
            conns_by_id = {binding["connection_id"]: connection}
            for b in all_bindings:
                cid = b.get("connection_id")
                if cid and cid not in conns_by_id:
                    try:
                        conns_by_id[cid] = self._store.get_connection_public(cid)
                    except KeyError:
                        continue
        raw_pool_key = CombinedTrustedHost._binding_pool_key(binding, conns_by_id)
        pool_key, pool_cfg = effective_pool_limit_for(raw_pool_key, pool_limits) if raw_pool_key else ("", {})
        entries = (self._binding_pool_entries(binding, conns_by_id, pool_limits)
                   if hasattr(self, "_binding_pool_entries") else [(pool_key, pool_cfg)])
        limits = [(key, cfg["max_in_flight"]) for key, cfg in entries
                  if type(cfg.get("max_in_flight")) is int and cfg["max_in_flight"] > 0]
        in_flight_fn = getattr(self, "_in_flight_by_upstream", None)
        if limits and callable(in_flight_fn):
            # Serialized within the single coordinator loop before claim_task();
            # across independent host processes this check acts as a soft bound.
            in_flight = in_flight_fn(
                bindings_by_id,
                conns_by_id,
                exclude_task_id=task.id,
                fail_closed=True,
                pool_limits=pool_limits,
            )
            for key, cap in limits:
                if in_flight.get(key, 0) >= cap:
                    self._pool_hold(task, binding, "pool_concurrency_limit", key, in_flight[key], cap, **pool_scope)
        rpm_cap = pool_cfg.get("rpm_limit")
        tpm_cap = pool_cfg.get("tpm_limit")
        rate_fn = getattr(self, "_recent_pool_rates", None)
        if ((isinstance(rpm_cap, int) and rpm_cap > 0) or (isinstance(tpm_cap, int) and tpm_cap > 0)) and callable(rate_fn):
            rpm_by_pool, tpm_by_pool = rate_fn(pool_limits)
            rpm_used = rpm_by_pool.get(pool_key, 0)
            tpm_used = tpm_by_pool.get(pool_key, 0)
            if isinstance(rpm_cap, int) and rpm_cap > 0 and rpm_used >= rpm_cap:
                self._pool_hold(task, binding, "pool_rpm_limit", pool_key, rpm_used, rpm_cap, **pool_scope)
            if isinstance(tpm_cap, int) and tpm_cap > 0 and tpm_used >= tpm_cap:
                self._pool_hold(task, binding, "pool_tpm_limit", pool_key, tpm_used, tpm_cap, **pool_scope)
        feedback_identity = ({"binding_ref": binding["binding_id"],
                              "account_ref": connection.get("account_ref") or connection["connection_id"]}
                             if os.environ.get("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED") == "1" else None)
        if pool_key and ((isinstance(rpm_cap, int) and rpm_cap > 0) or (isinstance(tpm_cap, int) and tpm_cap > 0)):
            # Counted only once the claim commits (#1533): a preparation that never
            # dispatches must not use up the pool's rate window for the next task.
            self.__dict__.setdefault("_pending_pool_dispatches", {})[task.id] = pool_key
        else:
            self.__dict__.setdefault("_pending_pool_dispatches", {}).pop(task.id, None)
        if connection.get("auth_method") != "external_cli_session":
            return feedback_identity
        from ..model_access.contracts import NATIVE_CLI_PROVIDERS
        provider = connection.get("executor_provider_id")
        if provider not in NATIVE_CLI_PROVIDERS:
            return feedback_identity  # identity is useful even when this route has no quota windows
        evidence = self._native_quota_evidence(connection, refresh=True)
        if (catalog_scoped and provider == "codex" and not connection.get("account_ref")
                and not evidence.get("fresh") and os.environ.get("REVERSE_AGENT_TRUSTED_CLIENT_UI") == "1"
                and os.environ.get("REVERSE_AGENT_SUBSCRIPTION_QUOTA") != "0"
                and self._control_store.single_run_for_task(task.id)):
            # A first desktop task may have no recent session log. Only ask on
            # dispatch, never at startup. Reuse the existing admission checks.
            from ..model_access.codex_catalog import current_codex_quota
            key = (task.id, binding["native_codex_catalog_authority"])
            last = self.__dict__.get("_desktop_quota_read")
            if last is None or last[0] != key or time.monotonic() - last[1] > 60:
                last = (key, time.monotonic(), current_codex_quota())
                self._desktop_quota_read = last
            reading = last[2]
            if reading:
                evidence = quota_reservation.observation(account, [dict(reading, account_ref=account)])
        try:
            pace = self._weekly_pace_policy()
        except (OSError, ValueError):
            pace = {}  # an unreadable policy releases nothing and never stops the tick
        need = self._native_quota_need(binding, task, evidence, estimation_records(self._task_store), pace)
        if catalog_authority is not None:
            return CatalogQuotaAdmission(task.id, binding["binding_id"], account, evidence,
                                         need, resume_route, catalog_authority)
        self._control_store.prepare_quota_admission(task_id=task.id,
            binding_ref=binding["binding_id"], account_ref=account, evidence=evidence, need=need, resume_route=resume_route)
        return None

    def _settle_task_dispatch(self, task_id: str, claimed: bool) -> None:
        """Count a prepared pool dispatch only when its claim committed (#1533)."""
        pool_key = self.__dict__.setdefault("_pending_pool_dispatches", {}).pop(task_id, None)
        if claimed and pool_key:
            self._record_live_pool_dispatch(pool_key)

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
            detail = self._resolve_limit_hit(connection, binding)
            if detail is not None:
                # The account itself refused a recent run: exhausted until it resets, whatever the estimate says.
                verdict = {"decision": "switch", "reason": "limit_hit", "window": None,
                           "until": datetime.fromtimestamp(detail["until"], timezone.utc).isoformat().replace("+00:00", "Z"),
                           "limit_kind": detail["kind"]}
                if detail.get("owner_notice") or detail["kind"] == "account_restricted":
                    verdict["owner_notice"] = detail.get("owner_notice") or "account_restricted"
                return verdict
            exhausted = self._gateway_upstream_exhausted(binding, connection)
            if exhausted is not None:
                return exhausted
            need, source = None, "task_admission"
            if not task_specific:
                records = _cached(self, "_task_records_cache", lambda: task_token_records(self._task_store))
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
        ``GATEWAY_PACE_MAX_AGE_SECONDS``. Anything less certain returns None.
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
            if observed is None or not 0 <= now - observed <= GATEWAY_PACE_MAX_AGE_SECONDS:
                return None
            windows = [w for w in reading.get("windows") or () if isinstance(w, Mapping)]
            # The model's own window decides for it, whatever the account's credits say.
            # Without one, the account's gating windows decide only for a model that spends
            # them: a free model (Magpie: free / rate 0) or one with its own allowance or
            # promotion keeps serving when ordinary credits run out (Owner 2026-12-08).
            relevant = own_windows(member, windows, allowances)
            if not relevant:
                if not account_windows_gate(model_entitlement(member, allowances, now=now)):
                    return None
                relevant = account_windows(windows, allowances)
            # A promotion window that has ended is neither room nor a limit any more.
            relevant = [w for w in relevant
                        if not (w.get("free_until") and (parse_time(w["free_until"]) or now) <= now)]
            # An unlimited window is room, never exhaustion; a promotion's own end is not a reset.
            if not relevant or any(w.get("unlimited") or w.get("free_until") for w in relevant):
                return None
            if CombinedTrustedHost._upstream_verified(self, member, connection, allowances, now=now, after=verified_after):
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
        observed = _account_observations(quotas, account)
        if connection.get("account_ref"):
            return observed
        provider = connection.get("executor_provider_id") or ""
        own = quotas.get(_LOCAL_CLI_KEY + provider, quotas.get(provider))
        local = [dict(own, account_ref=account)] if isinstance(own, Mapping) and not _external_quota(own) else []
        return local + [q for q in observed if not _external_quota(q)]

    def _gateway_account_quota(self, provider: str) -> dict[str, Any]:
        """The usable observation of the one Magpie account of ``provider``.

        No account, or more than one (the gateway may use either), gives no headroom
        claim; with ``require_fresh`` pacing then holds the model. Without windows the
        view names why in ``pace_input``, so the hold can say so.

        Magpie re-reads a subscription about every 13 minutes (median, Claude Pro on
        2026-11-17; up to ~56), longer than the 600 s admission freshness. A weekly
        window read up to ``GATEWAY_PACE_MAX_AGE_SECONDS`` ago still says where the week
        stands: until the stated reset, use only grows, so an older reading can only
        understate it, by at most that interval's spend, well inside the pacing slack.
        """
        quotas = self._subscription_quotas()
        refs = getattr(self, "_magpie_provider_accounts", {}).get(provider, ())
        if len(refs) != 1:
            return {"windows": [], "pace_input": "no_gateway_account" if not refs else "gateway_account_ambiguous"}
        usable = _usable_quota(refs[0], _account_observations(quotas, refs[0]))
        if usable.get("windows"):
            return usable
        reading = getattr(self, "_magpie_account_readings", {}).get(refs[0])
        paced = _gateway_pace_reading(reading, now=time.time())
        return paced or dict(usable, windows=[], pace_input="no_fresh_gateway_quota")

    def _account_quota(self, connection: Mapping[str, Any]) -> dict[str, Any]:
        """The usable observation of this connection's own account, or {} when there is none."""
        account = connection.get("account_ref") or connection.get("connection_id")
        candidates = self._account_quota_candidates(connection, self._subscription_quotas()) if account else []
        return _usable_quota(account, candidates)

    def _aged_account_reading(self, connection: Mapping[str, Any], *, now: float) -> dict[str, Any] | None:
        """The linked Magpie account's own reading, up to GATEWAY_PACE_MAX_AGE_SECONDS old.

        Only an explicit ``account_ref`` link identifies it; an unlinked login has none.
        """
        self._subscription_quotas()
        ref = connection.get("account_ref")
        reading = getattr(self, "_magpie_account_readings", {}).get(ref) if ref else None
        return _gateway_pace_reading(reading, now=now)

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
        namespace = _upstream_namespace(binding)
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
                    attempt = _parked_attempt_classification(row)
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
        detail = self._group_member_limit_detail(connection, binding, members)
        return None if detail is None else detail["until"]

    def _group_member_limit_detail(self, connection, binding, members):
        from .quota_guard import parse_time
        holds: dict[str, dict[str, Any] | None] = {}
        for m in members:
            detail = CombinedTrustedHost._resolve_limit_hit(self, connection, dict(binding, model_id=m))
            holds[m] = dict(detail) if detail is not None else None
        entries = [d for d in holds.values() if d is not None]
        if not entries:
            return None  # The ordinary gateway check handles pure exhaustion.
        for member, detail in holds.items():
            if detail is not None:
                continue
            exhausted = self._gateway_upstream_exhausted(dict(binding, model_id=member), connection)
            if exhausted is None:
                return None
            reset = parse_time(exhausted.get("until"))
            if reset is not None:
                entries.append({"until": reset, "kind": "quota", "consecutive_hits": 1})
        return min(entries, key=lambda d: d["until"])

    def _resolve_limit_hit(self, connection: Mapping[str, Any],
                           binding: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        """Pure, thread-safe limit-hit detail; respects test overrides of ``_limit_hit_until``."""
        if ("_limit_hit_until" in self.__dict__
                or type(self)._limit_hit_until is not CombinedTrustedHost._limit_hit_until):
            until = self._limit_hit_until(connection, binding)
            return None if until is None else {"until": until, "kind": "unknown", "consecutive_hits": 1}
        return self._limit_hit_until(connection, binding, _return_detail=True)

    def _limit_hit_until(self, connection: Mapping[str, Any],
                         binding: Mapping[str, Any] | None = None, *,
                         _return_detail: bool = False) -> Any:
        """When a run on this account last failed for quota, and the account has not reset since."""
        from .quota_guard import LIVENESS_SUCCESS_STATUSES, account_refusal_hold, classify_account_refusal, limit_hit_until
        from .routing_inputs import binding_accounts, group_members, routing_group_id
        group_candidates = {}
        isolated_model = False
        group_route = False
        member_limit = None
        gateway_allowances = None
        account_windows_gate_fn = None
        model_entitlement_fn = None
        model_id = ""
        # A recorded account is shared by every connection naming it; an unbound login is only itself.
        account = connection.get("account_ref")
        connections = {c["connection_id"] for c in self._store.list_connections_public()
                       if c.get("account_ref") == account} if account else set()
        connections.add(connection.get("connection_id"))
        candidates = [b for b in self._bindings_snapshot() if b["connection_id"] in connections]
        from .resource_allowances import gateway_connection
        namespace = _upstream_namespace(binding) if binding is not None and not account else ""
        now = time.time()
        if namespace and gateway_connection(connection):
            groups = self._routing_groups()
            model_id = str(binding.get("model_id") or "")
            members = group_members(model_id, groups)
            if members and not any(routing_group_id(m) for m in members):
                member_limit = self._group_member_limit_detail(connection, binding, members)
            # The local Magpie gateway fronts many upstream accounts behind one connection.
            # One upstream's refusal holds only that upstream's models, never the whole
            # gateway (2026-11-14: one 429 on workbuddy held all ~169 Magpie models for an
            # hour). Any other connection is one account, whatever its model ids look like.
            if routing_group_id(model_id):
                # Group refusals without member attribution belong to this route only.
                group_route = True
                group_candidates = {b["binding_id"]: b for b in candidates if _upstream_namespace(b) == namespace}
                candidates = []
            else:
                from .resource_allowances import account_windows_gate, model_entitlement
                account_windows_gate_fn = account_windows_gate
                model_entitlement_fn = model_entitlement
                providers = getattr(self, "_magpie_provider_accounts", {})
                refs = binding_accounts(model_id, providers)
                group_candidates = {b["binding_id"]: b for b in candidates if routing_group_id(b.get("model_id"))}
                candidates = [b for b in candidates if b["binding_id"] not in group_candidates and
                              (_upstream_namespace(b) == namespace or
                               (refs and binding_accounts(b.get("model_id"), providers) == refs))]
                gateway_allowances = self._resource_allowances()
                isolated_model = not account_windows_gate(
                    model_entitlement(model_id, gateway_allowances, now=now))
                if isolated_model:
                    candidates = [b for b in candidates if b.get("model_id") == model_id]
        candidate_by_id = {b["binding_id"]: b for b in candidates}
        bindings = [b["binding_id"] for b in candidates] + list(group_candidates)
        if not bindings:
            active = member_limit if member_limit is not None and member_limit["until"] > now else None
            return active if _return_detail else (None if active is None else active["until"])
        # Stated resets are bounded to seven days from the recorded failure,
        # never from a later admission check. Keep those older failures discoverable.
        since = datetime.fromtimestamp(now - 7 * 86400, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = self._task_store._conn.execute(
            "SELECT status, binding_ref, failure_classification, failure_detail, failure_reset_at, failure_at, updated_at "
            "FROM tasks "
            "WHERE status IN ('FAILED', 'BLOCKED', 'READY_FOR_REVIEW') "
            "AND updated_at >= ? AND binding_ref IN ({}) ORDER BY updated_at DESC, rowid DESC".format(",".join("?" * len(bindings))),
            (since, *bindings)).fetchall()
        timed_rows: list[tuple[float, int, Any]] = []
        for idx, row in enumerate(rows):
            status = row["status"]
            raw_ts = row["updated_at"] if status in LIVENESS_SUCCESS_STATUSES else (row["failure_at"] or row["updated_at"])
            try:
                event_at = datetime.fromisoformat(raw_ts.replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError, AttributeError):
                continue
            if event_at > now:
                continue
            timed_rows.append((event_at, idx, row))
        timed_rows.sort(key=lambda item: (-item[0], item[1]))
        quota = None
        entries: list[dict[str, Any]] = [] if member_limit is None else [member_limit]
        eligible_hits: list[tuple[Any, str, float, float | None]] = []
        for event_at, _, row in timed_rows:
            status = row["status"]
            source = group_candidates.get(row["binding_ref"])
            if status in LIVENESS_SUCCESS_STATUSES:
                if source is None or group_route:
                    if (not group_route and not isolated_model and gateway_allowances
                            and account_windows_gate_fn is not None and model_entitlement_fn is not None):
                        ok_binding = candidate_by_id.get(row["binding_ref"])
                        if (ok_binding is not None and ok_binding.get("model_id") != model_id
                                and not account_windows_gate_fn(
                                    model_entitlement_fn(ok_binding.get("model_id"), gateway_allowances, now=now))):
                            continue
                    break  # a newer success on this account/route clears earlier holds and streaks (#1944)
                continue
            attributed = ()
            if source is not None:
                attributed = self._group_failure_members(source, row["failure_detail"], groups)
                if group_route:
                    if attributed:
                        continue  # Already checked in member_limit, where failover is possible.
                elif isolated_model and set(attributed) != {model_id}:
                    continue
                elif not attributed or any(
                        _upstream_namespace({"model_id": m}) != namespace and
                        (not refs or binding_accounts(m, providers) != refs) for m in attributed):
                    continue
            # Host refusals are not fresh account evidence.
            kind = classify_account_refusal(row["failure_classification"] or "", row["failure_detail"] or "")
            if kind is None:
                continue
            hit_at = event_at
            stated = None
            try:
                reset = datetime.fromisoformat(row["failure_reset_at"].replace("Z", "+00:00"))
                if reset.utcoffset() is not None and hit_at < reset.timestamp() <= hit_at + 7 * 86400:
                    stated = reset.timestamp()
            except (ValueError, TypeError, OverflowError):
                pass
            if stated is not None and stated <= now:
                continue  # An expired stated failure cannot renew on a later quota window or inflate streaks.
            if stated is None and hit_at < now - 86400:
                continue  # Expired fallback refusals older than 24h cannot renew or inflate streaks.
            if kind != "account_restricted":
                if attributed:
                    released = all(self._account_reset_released(
                        self._reset_account(connection, {"model_id": member}), member, hit_at, stated)
                        for member in attributed)
                else:
                    released = self._quota_reset_released(row["binding_ref"], hit_at, stated)
                if released:
                    continue  # The account's own readings show it reset after this refusal.
            eligible_hits.append((row, kind, hit_at, stated))
        # Walk oldest-to-newest so each hit gets its own consecutive count (1, 2, ...)
        # and an older fallback hit never retroactively borrows a newer hit's streak.
        streaks: dict[str, int] = {}
        for row, kind, hit_at, stated in reversed(eligible_hits):
            if quota is None:
                # Only the fresh observation may extend a hold; stale diagnostics never do.
                quota = self._account_quota(connection)
            streaks[kind] = streaks.get(kind, 0) + 1
            streak = streaks[kind]
            hold = account_refusal_hold(
                row["failure_classification"] or "", row["failure_detail"] or "", consecutive_hits=streak,
            )
            if hold is None:
                continue
            extra = {"owner_notice": "account_restricted"} if kind == "account_restricted" else {}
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
                entries.append({"until": max(resets), "kind": kind, "consecutive_hits": streak, **extra})
            else:
                entries.append({
                    "until": limit_hit_until(hit_at, quota, hold, limit_kind=kind),
                    "kind": kind,
                    "consecutive_hits": streak,
                    **extra,
                })
        best = max(entries, key=lambda d: d["until"], default=None)
        active = best if best is not None and best["until"] > now else None
        return active if _return_detail else (None if active is None else active["until"])

    def _runnable_bindings(self) -> set[str]:
        """Bindings that could dispatch now: enabled, credential usable, executor ready (resolver rules)."""
        from ..model_access.resources import build_resource_view
        view = build_resource_view(self._store, dict)
        return {row["binding_id"] for item in view["resources"] if item["credential"]["configured"]
                for row in item["bindings"] if row["usable"]}

    def _record_quota_decision(self, entry: dict[str, Any]) -> None:
        log = getattr(self, "_quota_guard_log", None)
        if log is None:
            log = self._quota_guard_log = collections.deque(maxlen=20)
        key = (entry.get("binding_id"), entry.get("decision"), entry.get("reason"))
        last = log[0] if log else None
        if last and (last.get("binding_id"), last.get("decision"), last.get("reason")) == key \
                and time.monotonic() - last.get("_logged", 0) < 120:
            return  # the same verdict from role resolution and from the run itself
        log.appendleft({"at": _utc_now(), "_logged": time.monotonic(), **entry})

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
        for key in ("until", "limit_kind", "owner_notice"):
            if decision.get(key):
                entry[key] = decision[key]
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
                raise TaskStoreError(f"{prefix}:{decision['reason']}:no_alternative")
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
        return _cached(self, "_token_usage_cache", lambda: binding_token_totals(task_token_records(self._task_store)))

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
        return _cached(self, "_subscription_quota_cache", read)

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
            if item.get("state") in {"STALE", "UNDATED"} or obs is None or (now - obs) > GATEWAY_PACE_MAX_AGE_SECONDS / 2:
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
        if (time.monotonic() - last_active >= MAGPIE_QUOTA_REFRESH_COOLDOWN_SECONDS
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
            if isinstance(local.get(key), Mapping) and not _external_quota(local[key]):
                merged[_LOCAL_CLI_KEY + key] = local[key]  # the machine-local fallback stays distinct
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
                    merged[_MAGPIE_ACCOUNT_KEY + ref] = quota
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

    def _binding_resolver_factory(self, base_url: str) -> Any:
        from .binding_resolver import BindingResolutionError, BindingResolver

        host = self
        delegate = BindingResolver(base_url=base_url)

        class FreshExternalSessionBindingResolver:
            def resolve_task(self, task: Any, *, task_executor: str) -> Any:
                return self.resolve(task.binding_ref, task_executor=task_executor, task_id=task.id)

            def resolve(self, binding_ref: str, *, task_executor: str, task_id: str = "") -> Any:
                binding_info = host._store.get_binding_public(binding_ref)
                if not host._store.magpie_connection_runnable(binding_info["connection_id"]):
                    raise BindingResolutionError("magpie_unreachable")
                if block := binding_info.get("dispatch_block"):
                    from .subscription_gateway import BLOCKED
                    raise BindingResolutionError(block if block == NATIVE_CODEX_CATALOG_BLOCKED else BLOCKED)
                host._routing_refresh_quota_for_signal()
                snapshot = host._store.resolve_execution_snapshot(binding_ref)
                reservation = (host._task_store.active_quota_reservation(task_id)
                               if task_id and snapshot.auth_method == "external_cli_session" else None)
                task_specific = False
                if reservation and reservation["binding_ref"] == binding_ref and reservation["windows"]:
                    connection = host._store.get_connection_public(snapshot.connection_id)
                    task_specific = reservation["account_ref"] == (connection.get("account_ref") or connection["connection_id"])
                verdict = (host._quota_check(binding_info, task_specific=True) if task_specific
                           else host._quota_check(binding_info))
                from .quota_guard import CONFIRMED_EXHAUSTION_REASONS
                if verdict and verdict.get("decision") == "switch" and verdict.get("reason") in CONFIRMED_EXHAUSTION_REASONS | {"predicted_insufficient", "quota_capacity"}:
                    # Explicit/single-Goal binding routes have the same hard
                    # quota boundary as an agent-team role: no model call.
                    host._record_quota_decision({"role": None, "binding_id": binding_ref, "decision": "refuse",
                                                 "reason": verdict["reason"], "window": verdict.get("window"),
                                                 "switched_to": None})
                    prefix = "quota_exhausted" if verdict["reason"] in CONFIRMED_EXHAUSTION_REASONS else "QUOTA_WAIT"
                    raise BindingResolutionError(f"{prefix}:{verdict['reason']}")
                if verdict and verdict["decision"] in {"warn", "switch"}:
                    # A binding the task named itself is kept; the shortfall is recorded before the run.
                    host._record_quota_decision({"role": None, "binding_id": binding_ref, "decision": "warn",
                                                 "reason": verdict["reason"], "window": verdict.get("window"),
                                                 "switched_to": None})
                if snapshot.auth_method in {
                    "account_login",
                    "external_cli_session",
                }:
                    host._refresh_external_session_auth(
                        True,
                        snapshot.connection_id,
                    )
                resolution = delegate.resolve(
                    binding_ref,
                    task_executor=task_executor,
                )
                if (
                    resolution.auth_method
                    in {"account_login", "external_cli_session"}
                    and resolution.external_session_status != "available"
                ):
                    raise BindingResolutionError("external_session_unavailable")
                return resolution

        return FreshExternalSessionBindingResolver()

    def start(
        self,
        *,
        model_control_port: int | None = None,
        task_api_port: int | None = None,
        coordinator_paused: bool = False,
    ) -> None:
        if self._started_servers:
            raise RuntimeError("trusted_host_already_started")
        if not str(os.environ.get("REVERSE_AGENT_PROJECT_REGISTRY", "")).strip():
            db_path = getattr(self._task_store, "db_path", "")
            if db_path and str(db_path) != ":memory:":
                default_reg = str(Path(str(db_path)).resolve().parent / "project_workspaces.json")
                os.environ["REVERSE_AGENT_PROJECT_REGISTRY"] = default_reg
                self._owned_project_registry_env = default_reg
        try:
            self._magpie.start()
            self._refresh_external_session_auth(True)

            # Startup reconciliation: find expired durable runs, mark stale
            # tasks INTERRUPTED with orphan_stale_lease classification.
            # Does NOT call any model/provider; reconciliation only.
            dur_svc = DurableExecutionService(
                store=self._task_store,
                router=self._router,
            )
            if not coordinator_paused:
                try:
                    dur_svc.reconcile_expired_runs()
                except Exception as exc:
                    # Do not publish a healthy host when persisted RUNNING tasks
                    # could not be reconciled. Paused/read-only startup is explicit.
                    raise RuntimeError("trusted_host_startup_reconciliation_failed") from exc
        except Exception:
            if self._owned_project_registry_env is not None:
                if os.environ.get("REVERSE_AGENT_PROJECT_REGISTRY") == self._owned_project_registry_env:
                    os.environ.pop("REVERSE_AGENT_PROJECT_REGISTRY", None)
                self._owned_project_registry_env = None
            raise

        mcp = model_control_port if model_control_port is not None else self._model_control_port
        tap = task_api_port if task_api_port is not None else self._task_api_port

        try:
            live_enabled = os.environ.get("REVERSE_AGENT_MODEL_CONTROL_LIVE") == "1"
            mc_handler = _model_control_handler_factory(
                self._store,
                live_enabled=live_enabled,
                allowed_origin=self._allowed_origin,
                external_session_refresh=self._refresh_external_session_auth,
                account_auth=self._account_auth,
                usage_profiles=self._usage_profiles,
                token_usage=self._token_usage,
                subscription_quotas=self._subscription_quotas,
                quota_guard_log=self._quota_guard_entries,
                claude_reset_status=self._claude_reset_status,
            )
            self._model_server = ExclusiveThreadingHTTPServer(
                (self._model_control_host, mcp), mc_handler
            )
            actual_mc_port = self._model_server.server_address[1]
            self.model_control_url = f"http://{self._model_control_host}:{actual_mc_port}"

            from ..model_access.credential_relay import run_credential_relay_server
            relay_srv = run_credential_relay_server(
                manager=self._relay_manager,
                host="127.0.0.1",
                port=0,
                upstream_timeout=120.0,
            )
            self._relay_server_port = relay_srv.server_address[1]
            self._relay_server_inner = relay_srv
            self.relay_url = f"http://127.0.0.1:{self._relay_server_port}"

            binding_resolver = self._binding_resolver_factory(self.model_control_url)
            live_github = self._github_adapter
            if live_github is None:
                live_github = LiveGitHubAdapter()
            self._publication_controller = PublicationController(
                landing_decisions=self._landing_owner_decisions,
                source_issue_closed=self._goal_service.stop_if_source_closed,
                store=self._task_store,
                control_store=self._control_store,
                autonomy=self._autonomy_service,
            )
            workspace_root = self._task_workspace_root()
            from .landing_loop import LandingLoopController
            from .live_landing import RoutedLandingGitHubAdapter
            landing = LandingLoopController(control_store=self._control_store,
                autonomy=self._autonomy_service,
                github=RoutedLandingGitHubAdapter(self._control_store),
                owner_decisions=self._landing_owner_decisions,
                goals=self._goal_service,
                source_issue_closed=self._goal_service.stop_if_source_closed,
                require_conflict_source_open=self._goal_service.require_source_open_for_conflict_push)
            from .workspace_reclaim import configured_disk_guard
            conflict_repairer = self._build_conflict_repairer(
                workspace_root=workspace_root,
                binding_resolver=binding_resolver,
                landing_loop=landing,
            )
            self._coordinator = UnattendedCoordinator(
                store=self._task_store,
                control_store=self._control_store,
                autonomy=self._autonomy_service,
                router=self._router,
                workspace_root=workspace_root,
                lease_provider=self._lease_provider_factory(),
                binding_resolver=binding_resolver,
                execution_authority_sha=self._execution_authority_sha,
                planning_sha=self._planning_sha,
                goal_escalator=self._goal_service.escalate_failed_tasks,
                quota_rerouter=self._goal_service.reroute_quota_held,
                quota_preparer=self._prepare_task_quota,
                dispatch_settler=self._settle_task_dispatch,
                account_feedback=self._report_account_feedback_to_brain,
                idle_wait_hint=self._multi_account_idle_wait,
                quota_wait_target=self._quota_wait_target(),
                landing_loop=landing, publication=self._publication_controller, goals=self._goal_service,
                # Only the host's own code identity, never a target checkout's HEAD:
                # the post-upgrade retry sweep runs once per real code change.
                # (The sweep needs authority == host code, so no authority: no git lookup.)
                host_code_version=_host_source_head() if self._execution_authority_sha else "",
                # Independent of REVERSE_AGENT_WORKSPACE_RECLAIM: works when reclaim is off.
                disk_guard=configured_disk_guard(workspace_root),
                usage_reconciler=self._reconcile_task_usage,
                conflict_repairer=conflict_repairer,
            )
            # Group sync binds new routing groups in this host's own store, so they
            # are routable at once and a later persist cannot drop them (#1664).
            self._coordinator.binding_store = self._store
            self._pool_monitor = self._build_pool_monitor()
            if os.environ.get("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED") == "1":
                self._pool_monitor.start()
            from .project_picker import choose_local_project, choose_version_destination
            desktop_picker = os.name == "nt" and os.environ.get("REVERSE_AGENT_TRUSTED_CLIENT_UI") == "1"
            task_handler = _task_handler_factory(
                self._task_store,
                self._router,
                desktop_assistants=(self._desktop_assistants
                                    if os.environ.get("REVERSE_AGENT_TRUSTED_CLIENT_UI") == "1" else None),
                project_picker=choose_local_project if desktop_picker else None,
                version_picker=choose_version_destination if desktop_picker else None,
                allowed_origin=self._allowed_origin,
                lease_provider=self._lease_provider_factory(),
                binding_resolver=binding_resolver,
                github_adapter=live_github,
                execution_authority_sha=self._execution_authority_sha,
                planning_sha=self._planning_sha,
                control_store=self._control_store,
                goal_service=self._goal_service,
                agent_planner=self._agent_planner(),
                context_recovery=self._context_recovery(),
                agent_policy=self._agent_policy(),
                owner_window_preflight=self._owner_window_admission.preflight,
                owner_window_activate=self._owner_window_admission.admit_from_card,
                owner_window_card_request=self._owner_window_admission.card_request,
                quick_start=self._quick_start(),
                autonomy_service=self._autonomy_service,
                capability_registry=self._capability_registry,
                publication_controller=self._publication_controller,
                coordinator=self._coordinator,
                local_client_session=self._local_client_session,
                magpie_status=self._magpie.status,
                pool_monitor=self._pool_monitor,
                goal_quota_resets=self._goal_quota_resets,
            )
            self._task_server = ExclusiveThreadingHTTPServer(
                (self._task_api_host, tap), task_handler
            )
            self._task_server.daemon_threads = True
            actual_task_port = self._task_server.server_address[1]
            self.task_api_url = f"http://{self._task_api_host}:{actual_task_port}"

            self._local_client_session.rotate()

            for server in (self._model_server, self._task_server, relay_srv):
                t = threading.Thread(target=server.serve_forever, daemon=True)
                t.start()
                self._threads.append(t)
                self._started_servers.append(server)
            if not coordinator_paused and os.environ.get("REVERSE_AGENT_AUTONOMOUS") == "1" and self._coordinator:
                self._coordinator.start()
                # Answers nothing unless the Owner's settings turn supervisor activation on.
                self._supervisor_requests.start()
                # Does nothing without an active window that permits model calls.
                self._pool_verifier.start()
            self._remote_job_broker = configured_broker()
            if self._remote_job_broker is not None:
                self._remote_job_broker.start()
            from .research_loop import configured_loop
            self._research_loop = configured_loop(
                goal_service=self._goal_service, planner=self._agent_planner(),
                broker=self._remote_job_broker, admit=self._admit_research_goal)
            if self._research_loop is not None:
                self._research_loop.start()
            # Off unless REVERSE_AGENT_RADAR names a config. Read-only collection,
            # no model calls; findings become a PLANNED Goal it never launches.
            from .radar import configured_radar
            self._radar = configured_radar(goal_service=self._goal_service)
            if self._radar is not None:
                self._radar.start()
            # Off unless REVERSE_AGENT_WORKSPACE_RECLAIM is set; never deletes
            # dirty, unpushed, recent or still-running task workspaces.
            from .workspace_reclaim import configured_reclaimer
            self._workspace_reclaimer = configured_reclaimer(
                workspace_root, self._task_store.db_path)
            if self._workspace_reclaimer is not None:
                self._workspace_reclaimer.start()
            # Optional, independent public-announcement observer. This never
            # changes a quota guard decision or starts any model execution.
            if os.environ.get("REVERSE_AGENT_CLAUDE_RESET_WATCH") == "1":
                db_path = self._task_store.db_path
                if db_path and db_path != ":memory:":
                    from ..model_access.claude_reset_signals import ClaudeResetWatcher
                    self._claude_reset_watcher = ClaudeResetWatcher(
                        os.path.dirname(os.path.abspath(db_path)) or ".",
                        on_quota_refresh=self._claude_reset_quota_recheck,
                    )
                    self._claude_reset_watcher.start()
        except BaseException:
            self._cleanup_runtime_resources(close_account_auth=True)
            raise

    def _cleanup_runtime_resources(self, *, close_account_auth: bool) -> None:
        self._magpie.stop()
        self._supervisor_requests.stop()
        verifier = getattr(self, "_pool_verifier", None)
        if verifier is not None:
            verifier.stop()
        monitor, self._pool_monitor = getattr(self, "_pool_monitor", None), None
        if monitor is not None:
            monitor.stop()
        reclaimer, self._workspace_reclaimer = getattr(self, "_workspace_reclaimer", None), None
        if reclaimer is not None:
            reclaimer.stop()
        if self._research_loop is not None:
            self._research_loop.stop()
            self._research_loop = None
        radar, self._radar = getattr(self, "_radar", None), None
        if radar is not None:
            radar.stop()
        if self._remote_job_broker is not None:
            self._remote_job_broker.stop()
            self._remote_job_broker = None
        watcher = self._claude_reset_watcher
        self._claude_reset_watcher = None
        if watcher is not None:
            try:
                watcher.stop()
            except Exception:
                pass
        self._local_client_session.revoke()
        if self._trusted_client is not None:
            try:
                self._trusted_client.stop()
            except Exception:
                pass
            finally:
                self._trusted_client = None
        if close_account_auth:
            try:
                self._account_auth.close()
            except Exception:
                pass
        if self._coordinator:
            try:
                self._coordinator.stop()
            except Exception:
                pass

        started_servers = tuple(self._started_servers)
        for server in started_servers:
            try:
                server.shutdown()
            except Exception:
                pass

        for thread in tuple(self._threads):
            try:
                thread.join(timeout=3.0)
            except Exception:
                pass

        created_servers = (
            self._model_server,
            self._task_server,
            self._relay_server_inner,
        )
        seen: set[int] = set()
        for server in created_servers:
            if server is None or id(server) in seen:
                continue
            seen.add(id(server))
            try:
                server.server_close()
            except Exception:
                pass

        self._threads.clear()
        self._started_servers.clear()
        self._model_server = None
        self._task_server = None
        self._relay_server_inner = None
        self._relay_manager.release_all()
        if self._owned_project_registry_env is not None:
            if os.environ.get("REVERSE_AGENT_PROJECT_REGISTRY") == self._owned_project_registry_env:
                os.environ.pop("REVERSE_AGENT_PROJECT_REGISTRY", None)
            self._owned_project_registry_env = None

    def stop(self) -> None:
        self._cleanup_runtime_resources(close_account_auth=True)


_CACHE_SECONDS = 60.0
BINDINGS_SNAPSHOT_SECONDS = 5.0
# Reserved keys in the mixed quota map. Provider keys stay the legacy summary;
# these never equal a provider id, so per-account and displaced local evidence
# cannot overwrite it or each other.
_MAGPIE_ACCOUNT_KEY = "magpie-account:"
_LOCAL_CLI_KEY = "local-cli:"


def _external_quota(quota: Mapping[str, Any]) -> bool:
    return quota.get("source") == "magpie" or quota.get("provenance") == "EXTERNAL_MAGPIE"


def _account_observations(quotas: Mapping[str, Any], account: str | None = None) -> list[Mapping[str, Any]]:
    """Account-attributed observations; Magpie evidence counts only under its own account key."""
    return [q for key, q in quotas.items() if isinstance(q, Mapping)
            and isinstance(q.get("account_ref"), str) and q["account_ref"]
            and (account is None or q["account_ref"] == account)
            and (not _external_quota(q) or key == _MAGPIE_ACCOUNT_KEY + q["account_ref"])]


def _usable_quota(account: str | None, candidates: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Capacity view of an account's observation under the admission freshness contract.

    Stale, undated, future-dated or unknown evidence keeps its uncertainty flags but
    contributes no windows: unknown capacity, never headroom, confirmed exhaustion or
    a hold extension.
    """
    from . import quota_reservation
    if not account or not candidates:
        return {}
    # A stored aged admission row is not capacity evidence here.
    candidates = [dict(item, aged_admission=False) for item in candidates]
    selected = quota_reservation.observation(account, candidates, clock=time.time)
    return selected if selected["fresh"] else dict(selected, windows=[])


# Weekly pacing of a Magpie gateway upstream accepts a reading up to this old (see
# _gateway_account_quota). The quota guard keeps the 600 s contract; admission accepts an
# older reading only as quota_reservation.aged_evidence, padded for unseen spend.
GATEWAY_PACE_MAX_AGE_SECONDS = 3600
MAGPIE_QUOTA_REFRESH_COOLDOWN_SECONDS = 600.0


def _gateway_pace_reading(reading: Any, *, now: float) -> dict[str, Any] | None:
    """A Magpie account reading at most GATEWAY_PACE_MAX_AGE_SECONDS old, as a quota view.

    Only windows whose stated reset is still ahead are kept: until then usage only
    grows, so every figure is a lower bound and any hold it starts is real. A reading
    Magpie marked stale keeps its windows in ``cached_windows``; nothing older,
    undated, errored or without windows is used.
    """
    if not isinstance(reading, Mapping) or reading.get("state") not in {"FRESH", "STALE"}:
        return None
    ref = reading.get("account_ref")
    windows = reading.get("windows") or reading.get("cached_windows") or []
    if not isinstance(ref, str) or not ref or not isinstance(windows, list) or not windows:
        return None
    from ..model_access.quota_forecast import parse_time
    from ..model_access.subscription_quota import magpie_account_quotas
    from . import quota_reservation
    projected = magpie_account_quotas({"status": "available", "accounts": [
        dict(reading, state="FRESH", windows=windows)]}, now=now).get(ref)
    if projected is None:
        return None
    selected = quota_reservation.observation(ref, [projected], clock=lambda: now,
                                             freshness=GATEWAY_PACE_MAX_AGE_SECONDS)
    observed = parse_time(selected.get("observed_at"))
    active = [window for window in selected["windows"] if not window.get("reset_passed")]
    if not selected["fresh"] or observed is None or not active:
        return None
    return dict(selected, windows=active, pace_input="gateway_reading_aged",
                reading_age_seconds=round(now - observed))


def _utc_now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _cached(owner: Any, attribute: str, compute: Any, seconds: float | None = None) -> Any:
    """Recompute an expensive read at most once a minute per host."""
    now = time.monotonic()
    cached = getattr(owner, attribute, None)
    if cached is None or now - cached[0] > (_CACHE_SECONDS if seconds is None else seconds):
        cached = (now, compute())
        setattr(owner, attribute, cached)
    return cached[1]


def _make_task_store(db_path: str | None) -> TaskStore:
    resolved = db_path or _default_task_db_path()
    explicit = bool(db_path) or any(
        os.environ.get(name) for name in ("REVERSE_AGENT_TASK_DB_PATH", "REVERSE_AGENT_TASK_DB_DIR")
    )
    if not explicit:
        # Only the launcher may name the pre-#1117 checkout store; adoption is
        # a one-time copy into the absent host-owned store and fails closed.
        adopt_legacy_task_store(resolved, os.environ.get("REVERSE_AGENT_LEGACY_TASK_DB_PATH", ""))
    return TaskStore(db_path=_ensure_db_path(resolved))


def _resolve_store_state_path(task_store: TaskStore) -> str:
    db_path = task_store.db_path
    if not db_path or db_path == ":memory:":
        runtime_dir = os.environ.get(
            "REVERSE_AGENT_TASK_DB_DIR",
            os.path.join(os.getcwd(), ".platform_v1_runtime"),
        )
        os.makedirs(runtime_dir, exist_ok=True)
        return os.path.join(runtime_dir, "model_setup_state.json")
    parent = os.path.dirname(os.path.abspath(db_path)) or "."
    os.makedirs(parent, exist_ok=True)
    return os.path.join(parent, "model_setup_state.json")


def _git_lines(directory: str | Path, *args: str) -> list[str]:
    try:
        result = subprocess.run(
            ["git", "rev-parse", *args],
            cwd=str(directory), capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
            timeout=10,
        )
    except Exception:
        return []
    return [line.strip() for line in result.stdout.strip().splitlines()]


def _host_source_head() -> str:
    """HEAD of the checkout this host's own code runs from, or '' if it is not one.

    Only a work tree whose top level is exactly the package's source root counts;
    an unrelated repository that merely encloses an installed package does not.
    """
    root = Path(__file__).resolve().parents[2]
    lines = _git_lines(root, "--show-toplevel", "HEAD")
    if len(lines) != 2 or Path(lines[0]).resolve() != root:
        return ""
    return lines[1]


def _resolve_source_identity(env_name: str) -> str:
    explicit = os.environ.get(env_name, "").strip()
    if explicit:
        return explicit
    repo_dir = os.environ.get("REVERSE_AGENT_REPO_DIR", "").strip()
    if not repo_dir:
        return ""
    # Pin to the host's own code, never the target checkout: a research campaign
    # integrates into REPO_DIR every round, so its HEAD would change the identity
    # on each restart and make every interrupted run unresumable (#1322).
    return _host_source_head() or next(iter(_git_lines(repo_dir, "HEAD")), "")


def _resolve_trusted_authority_sha() -> str:
    """Resolve trusted execution authority SHA from trusted runtime config.

    HTTP request bodies MUST NOT supply this value. Resolution order:
    1. REVERSE_AGENT_EXECUTION_AUTHORITY_SHA env var (explicit trusted config)
    2. With REVERSE_AGENT_REPO_DIR configured: git HEAD of the host's own source
       checkout, else (installed, non-checkout code) git HEAD of REVERSE_AGENT_REPO_DIR
    3. Empty string if none available (causes fail-closed on durable /execute)

    REVERSE_AGENT_PLANNING_SHA is NOT a valid execution authority source.
    Authority and planning SHA are independent dimensions.
    """
    return _resolve_source_identity("REVERSE_AGENT_EXECUTION_AUTHORITY_SHA")


def _resolve_trusted_planning_sha() -> str:
    """Resolve trusted planning SHA from trusted runtime config.

    HTTP request bodies MUST NOT supply this value. Resolution order:
    1. REVERSE_AGENT_PLANNING_SHA env var (explicit trusted config)
    2. With REVERSE_AGENT_REPO_DIR configured: git HEAD of the host's own source
       checkout, else (installed, non-checkout code) git HEAD of REVERSE_AGENT_REPO_DIR
    3. Empty string if none available (causes fail-closed on durable /execute)
    """
    return _resolve_source_identity("REVERSE_AGENT_PLANNING_SHA")


def _wait_for_owned_serving_threads(host: Any, *, poll_interval: float = 0.1) -> None:
    """Wait while at least one serving thread owned by ``host`` is alive.

    ``CombinedTrustedHost.start()`` owns every serving loop.  This helper only
    observes those owned threads; it never starts a second loop.  A provider-free
    test double with no owned threads returns immediately instead of waiting on
    a producer-less event.
    """
    if poll_interval <= 0:
        raise ValueError("poll_interval must be positive")
    while True:
        threads = tuple(getattr(host, "_threads", ()))
        live_threads = [thread for thread in threads if thread.is_alive()]
        if not live_threads:
            return
        for thread in live_threads:
            thread.join(timeout=poll_interval)


def run_combined_trusted_host(*, native_goal_id: str | None = None,
                              unknown_claims_sha256: str | None = None,
                              owner_window: Mapping[str, Any] | None = None) -> None:
    """Run the official lifecycle; native_goal_entry validates explicit CLI requests.

    Admission follows successful port ownership and failures use normal cleanup.
    No consent material is printed or added to host metadata.
    """
    import re
    if ((native_goal_id is not None and
         re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,255}", native_goal_id) is None)
            or (unknown_claims_sha256 is not None and
                (native_goal_id is None or re.fullmatch(r"[0-9a-f]{64}", unknown_claims_sha256) is None))):
        raise ValueError("invalid_native_admission_arguments")
    from .codex_executor import probe_codex_readiness
    from .claude_executor import probe_claude_code_readiness
    auth_sha = _resolve_trusted_authority_sha()
    planning_sha = _resolve_trusted_planning_sha()
    host = CombinedTrustedHost(
        # Only the real host process discovers installed CLIs; library and test
        # hosts keep deterministic executor defaults (#1458).
        executor_detector=detect_agent_clis,
        execution_authority_sha=auth_sha,
        planning_sha=planning_sha,
        model_control_host=os.environ.get("REVERSE_AGENT_MODEL_CONTROL_HOST", "127.0.0.1"),
        model_control_port=int(os.environ.get("REVERSE_AGENT_MODEL_CONTROL_PORT", "8765")),
        task_api_host=os.environ.get("REVERSE_AGENT_TASK_SERVICE_HOST", "127.0.0.1"),
        task_api_port=int(os.environ.get("REVERSE_AGENT_TASK_SERVICE_PORT", "8766")),
        allowed_origin=os.environ.get("REVERSE_AGENT_TASK_SERVICE_ORIGIN", "http://127.0.0.1:4173"),
        auth_list_probe=execute_opencode_auth_list_probe,
        account_auth_server_factory=start_opencode_account_auth_server,
        codex_readiness_probe=probe_codex_readiness if os.environ.get("REVERSE_AGENT_CODEX_ENABLED") == "1" else None,
        claude_code_readiness_probe=(probe_claude_code_readiness
                                     if os.environ.get("REVERSE_AGENT_CLAUDE_CODE_ENABLED") == "1" else None),
    )
    if owner_window is not None and native_goal_id is not None:
        raise ValueError("invalid_native_admission_arguments")
    try:
        if owner_window is not None:
            host.start(coordinator_paused=True)
            window = host._owner_admit_window(**dict(owner_window))
            print(f"Owner window {window.id} active until {window.expires_at}")
            if os.environ.get("REVERSE_AGENT_AUTONOMOUS") == "1" and host._coordinator:
                host._coordinator.start()
                host._pool_verifier.start()
        elif native_goal_id is None:
            host.start()
        else:
            host.start(coordinator_paused=True)
            host._native_owner_admit_goal(native_goal_id, **(
                {"unknown_claims_sha256": unknown_claims_sha256}
                if unknown_claims_sha256 is not None else {}))
            if os.environ.get("REVERSE_AGENT_AUTONOMOUS") == "1" and host._coordinator:
                host._coordinator.start()
                host._pool_verifier.start()
        if os.environ.get("REVERSE_AGENT_TRUSTED_CLIENT_UI") == "1":
            from .trusted_client import TrustedClient
            host._trusted_client = TrustedClient(
                node_executable=os.environ.get("REVERSE_AGENT_TRUSTED_CLIENT_NODE", ""),
                frontend_url=os.environ.get("REVERSE_AGENT_TASK_SERVICE_ORIGIN", "http://127.0.0.1:4173"),
                task_api_url=host.task_api_url,
            )
            host._local_client_session.deliver(host._trusted_client.start)
        metadata = {
            "model_control_url": host.model_control_url,
            "task_api_url": host.task_api_url,
            "relay_url": host.relay_url,
            "execution_authority_sha": auth_sha,
            "planning_sha": planning_sha,
            "client_ui_enabled": os.environ.get("REVERSE_AGENT_TRUSTED_CLIENT_UI") == "1",
            "client_process_pid": host._trusted_client.pid if getattr(host, "_trusted_client", None) else None,
            "client_ui_ready": False,
            "client_process_start_filetime": None,
            "client_process_executable": None,
        }
        runtime_dir = os.environ.get(
            "REVERSE_AGENT_TASK_DB_DIR",
            os.path.join(os.getcwd(), ".platform_v1_runtime"),
        )
        os.makedirs(runtime_dir, exist_ok=True)
        meta_path = os.path.join(runtime_dir, "trusted_host_meta.json")
        with open(meta_path, "w", encoding="utf-8") as fh:
            json.dump(metadata, fh, indent=2)
        client = getattr(host, "_trusted_client", None)
        if client is not None:
            metadata_lock = threading.Lock()
            def publish_client_status() -> None:
                with metadata_lock:
                    metadata["client_ui_ready"] = client.ready
                    metadata["client_process_pid"] = client.pid
                    metadata["client_process_start_filetime"] = client.start_filetime
                    metadata["client_process_executable"] = client.executable
                    try:
                        temporary = meta_path + ".client-status.tmp"
                        with open(temporary, "w", encoding="utf-8") as fh:
                            json.dump(metadata, fh, indent=2)
                        os.replace(temporary, meta_path)
                    except OSError:
                        pass
            client.observe_status(publish_client_status)

        print("Combined Trusted Host started")
        print(f"  Model Control: {host.model_control_url}")
        print(f"  Task API:      {host.task_api_url}")
        print(f"  Relay:         {host.relay_url}")
        print(f"  Authority SHA: {auth_sha or '(empty - durable execute will fail closed)'}")
        print(f"  Planning SHA:  {planning_sha or '(empty - durable execute will fail closed)'}")

        _wait_for_owned_serving_threads(host)
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        host.stop()


if __name__ == "__main__":
    run_combined_trusted_host()
