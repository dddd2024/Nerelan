"""Dependency-free trusted-host HTTP service for model profile control."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from ipaddress import ip_address
import json
import math
import os
import re
import threading
from time import monotonic, perf_counter
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import Request

from .exclusive_server import ExclusiveThreadingHTTPServer
from .account_auth import AccountAuthManager
from .http_safe import urlopen  # never follows redirects with the provider key
from .contracts import Connection, ModelProfile, ProbeResult, keyless_gateway_base
from .magpie import fetch_magpie_snapshot, magpie_enabled
from .os_vault import VaultUnavailableError
from .resources import RESOURCE_VIEW_MODES, _read_external, build_resource_view
from .profile_ownership import ProfileDirectoryWriter, track_profile_handler
from .store import ConnectionAlreadyExists, ModelProfileStore

ProbeTransport = Callable[[str, dict[str, str], float], tuple[int, bytes]]
_MAX_BODY_BYTES = 1_048_576
_PROBE_PAYLOAD_FORBIDDEN_FIELDS = frozenset({
    "api_key", "apiKey",
    "token",
    "base_url", "baseUrl",
    "provider",
    "auth_method", "authMethod",
    "connection_id", "connectionId",
    "name",
    "enabled",
    "model_id", "modelId",
    "api_key_env", "apiKeyEnv",
})


def _default_transport(
    url: str, headers: dict[str, str], timeout: float
) -> tuple[int, bytes]:
    request = Request(url, headers=headers, method="GET")
    with urlopen(request, timeout=timeout) as response:  # noqa: S310 - gated opt-in
        return int(response.status), response.read(_MAX_BODY_BYTES)


def _magpie_external() -> Mapping[str, Any]:
    """Callable passed as ``external`` to build_resource_view when Magpie is on."""
    return fetch_magpie_snapshot(
        os.environ.get("REVERSE_AGENT_MAGPIE_URL", "http://127.0.0.1:3425")
    )


def _resource_view_mode(path: str) -> str:
    """Read the ``?mode=`` query param for ``GET /api/resources``.

    Falls back to ``REVERSE_AGENT_RESOURCE_VIEW_MODE`` then ``"legacy"``.
    The returned mode is validated against :data:`RESOURCE_VIEW_MODES`.
    """
    params = parse_qs(urlsplit(path).query)
    mode_values = params.get("mode", [])
    mode = mode_values[0] if mode_values else os.environ.get(
        "REVERSE_AGENT_RESOURCE_VIEW_MODE", "legacy")
    if mode not in RESOURCE_VIEW_MODES:
        raise ValueError(f"unsupported resource view mode: {mode}")
    return mode


def _do_probe(
    *,
    url: str,
    headers: dict[str, str],
    live_enabled: bool,
    transport: ProbeTransport | None,
    timeout: float,
) -> ProbeResult:
    """Internal reusable ``/models`` probe primitive.

    Live network access is fail-closed. The returned result never carries any
    credential, Authorization header or upstream request body.
    """
    if not live_enabled:
        return ProbeResult(
            ok=False,
            status="live_probe_disabled",
            message="Live model probes require REVERSE_AGENT_MODEL_CONTROL_LIVE=1",
            latency_ms=None,
        )

    started = perf_counter()
    try:
        status_code, body = (transport or _default_transport)(url, headers, timeout)
        latency_ms = max(0, round((perf_counter() - started) * 1000))
        if not 200 <= status_code < 300:
            return ProbeResult(
                ok=False,
                status="upstream_http_error",
                message=f"Upstream returned HTTP {status_code}",
                latency_ms=latency_ms,
            )
        try:
            json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return ProbeResult(
                ok=False,
                status="invalid_upstream_response",
                message="Upstream returned invalid JSON",
                latency_ms=latency_ms,
            )
        return ProbeResult(
            ok=True,
            status="connected",
            message="Connection succeeded",
            latency_ms=latency_ms,
        )
    except HTTPError as error:
        return ProbeResult(
            ok=False,
            status="upstream_http_error",
            message=f"Upstream returned HTTP {error.code}",
            latency_ms=max(0, round((perf_counter() - started) * 1000)),
        )
    except TimeoutError:
        return ProbeResult(
            ok=False,
            status="timeout",
            message="Upstream request timed out",
            latency_ms=max(0, round((perf_counter() - started) * 1000)),
        )
    except URLError:
        return ProbeResult(
            ok=False,
            status="connection_error",
            message="Unable to connect to upstream model endpoint",
            latency_ms=max(0, round((perf_counter() - started) * 1000)),
        )
    except OSError:
        return ProbeResult(
            ok=False,
            status="connection_error",
            message="Unable to connect to upstream model endpoint",
            latency_ms=max(0, round((perf_counter() - started) * 1000)),
        )


def probe_openai_compatible(
    *,
    profile: ModelProfile,
    api_key: str | None,
    live_enabled: bool,
    transport: ProbeTransport | None = None,
    timeout: float = 10.0,
) -> ProbeResult:
    """Probe an OpenAI-compatible ``/models`` endpoint.

    Legacy wrapper — kept for backward compatibility with existing ModelProfile
    probe consumers.  Reuses the shared ``_do_probe`` primitive so Connection
    and ModelProfile probes cannot diverge.
    """
    url = f"{profile.base_url.rstrip('/')}/models"
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return _do_probe(
        url=url,
        headers=headers,
        live_enabled=live_enabled,
        transport=transport,
        timeout=timeout,
    )


def probe_saved_connection(
    *,
    store: ModelProfileStore,
    connection_id: str,
    payload: dict[str, Any],
    live_enabled: bool,
    transport: ProbeTransport | None = None,
    timeout: float = 10.0,
) -> ProbeResult:
    """Probe a saved Connection's ``/models`` endpoint.

    Saved-Connection only semantics:
      - The probe body must be empty or ``{}``. Any non-empty payload, including
        credential/config overrides, is rejected (fail closed).
      - The Connection metadata comes from the trusted store, not from the
        request.
      - API-key secrets are resolved server-side via ``resolve_connection_secret``.
      - No credential, environment-variable name or Authorization header is
        ever returned to the client.
      - Disabled connections, missing API-key secrets, and unsupported auth
        methods fail closed without invoking transport.
    """
    # Fail closed: reject any non-empty probe payload / config override.
    if payload:
        conflicting = sorted(k for k in payload if k in _PROBE_PAYLOAD_FORBIDDEN_FIELDS)
        if conflicting:
            raise ValueError(
                "probe payload must not contain configuration overrides"
            )
        raise ValueError("probe payload must be an empty JSON object")

    try:
        connection = Connection.from_mapping(
            store.get_connection_public(connection_id)
        )
    except KeyError:
        return ProbeResult(
            ok=False,
            status="not_found",
            message="Connection not found",
            latency_ms=None,
        )

    if not connection.enabled:
        return ProbeResult(
            ok=False,
            status="disabled",
            message="Connection is disabled",
            latency_ms=None,
        )

    if connection.auth_method == "api_key":
        try:
            secret = store.resolve_connection_secret(connection_id)
        except VaultUnavailableError:
            # Locked or unavailable OS credential store: explicit typed
            # fail-closed state; never a plaintext fallback.
            return ProbeResult(
                ok=False,
                status="credential_store_locked",
                message="Credential store is locked or unavailable",
                latency_ms=None,
            )
        if not secret:
            return ProbeResult(
                ok=False,
                status="credential_missing",
                message="API key is not configured or needs to be re-entered",
                latency_ms=None,
            )
        headers = {"Accept": "application/json", "Authorization": f"Bearer {secret}"}
    elif connection.auth_method == "none":
        headers = {"Accept": "application/json"}
    else:
        return ProbeResult(
            ok=False,
            status="unsupported_auth_method",
            message="Probing this authentication method is not yet supported",
            latency_ms=None,
        )

    url = f"{connection.base_url.rstrip('/')}/models"
    return _do_probe(
        url=url,
        headers=headers,
        live_enabled=live_enabled,
        transport=transport,
        timeout=timeout,
    )


# Account CLIs expose a fixed set of model aliases instead of a /models listing.
NATIVE_MODEL_CATALOG: dict[str, tuple[str, ...]] = {"claude-code": ("opus", "sonnet", "haiku")}
_MAX_DISCOVERED_MODELS = 300
_MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}")
_FREE_NAME_RE = re.compile(r"(?:^|[-_/:.])free(?:$|[-_/:.])", re.IGNORECASE)
_AUTO_SYNC_INTERVAL_SECONDS = 300.0
_VALID_FREE_STATUSES = frozenset({"free", "unconfirmed_free", "paid", "unknown"})


def _parse_non_negative_price(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value) if isinstance(value, (int, float, str)) else None
    except ValueError:
        return None
    if parsed is None or not math.isfinite(parsed) or parsed < 0:
        return None
    return parsed


def classify_model_free_status(raw: Mapping[str, Any]) -> str:
    """Conservatively classify whether an upstream model listing row is free.

    Returns one of ``"free"``, ``"paid"``, ``"unconfirmed_free"``, or ``"unknown"``.
    Never guesses ``"free"`` from a model name alone or missing pricing fields.
    """
    free_flag = raw.get("free")
    if free_flag is True:
        return "free"
    if free_flag is False:
        return "paid"

    rate = _parse_non_negative_price(raw.get("rate"))
    if rate is not None:
        return "free" if rate == 0 else "paid"

    pricing = raw.get("pricing")
    if isinstance(pricing, Mapping):
        prompt = _parse_non_negative_price(pricing.get("prompt"))
        completion = _parse_non_negative_price(pricing.get("completion"))
        cache_read = _parse_non_negative_price(pricing.get("input_cache_read"))
        if ((prompt is not None and prompt > 0)
                or (completion is not None and completion > 0)
                or (cache_read is not None and cache_read > 0)):
            return "paid"
        if prompt == 0 and completion == 0:
            return "free"

    model_id = raw.get("id") or raw.get("model_id") or ""
    display_name = raw.get("display_name") or ""
    if ((isinstance(model_id, str) and _FREE_NAME_RE.search(model_id))
            or (isinstance(display_name, str) and _FREE_NAME_RE.search(display_name))):
        return "unconfirmed_free"
    return "unknown"


def discover_connection_models(
    *,
    store: ModelProfileStore,
    connection_id: str,
    live_enabled: bool,
    transport: ProbeTransport | None = None,
    timeout: float = 10.0,
    native_codex_listing: Callable[[], list[str] | None] | None = None,
) -> dict[str, Any]:
    """List every model a saved Connection can reach, and which are already bound.

    API-key and keyless connections read the provider's OpenAI-compatible ``/models``
    listing server-side (the secret never leaves the host; no inference, no quota).
    Native Codex reads its managed account catalog. Other account CLIs use
    their fixed alias catalog. Nothing is bound here.
    """
    try:
        connection = Connection.from_mapping(store.get_connection_public(connection_id))
    except KeyError:
        return _discovery("not_found", "Connection not found")
    if not connection.enabled:
        return _discovery("disabled", "Connection is disabled")
    model_ids: list[str] = []
    metadata = {}
    if connection.executor_provider_id == "codex" and connection.auth_method == "external_cli_session":
        if not live_enabled:
            return _discovery("live_probe_disabled", "Live model listing requires REVERSE_AGENT_MODEL_CONTROL_LIVE=1")
        authority = store.native_codex_catalog_authority(connection)
        if authority is None:
            return _ambiguous_codex_account()
        from .codex_catalog import list_chatgpt_models
        listed = (
            native_codex_listing()
            if native_codex_listing is not None
            else list_chatgpt_models(timeout=timeout, prefer_default=True)
        )
        if listed is None:
            return _discovery("native_catalog_unavailable", "Codex ChatGPT account did not return a model catalog")
        # Listing can take seconds; it runs before either lock. Keep the
        # normal configuration -> profile order through recheck and publish
        # so a standalone editor cannot deadlock the catalog's nested write.
        with store.configuration_write(), store._lock:
            if store.native_codex_catalog_authority(connection) != authority:
                return _ambiguous_codex_account()
            return _record_discovery(store, connection_id, listed, {}, native_codex_authority=authority)
    elif connection.executor_provider_id in NATIVE_MODEL_CATALOG:
        model_ids = list(NATIVE_MODEL_CATALOG[connection.executor_provider_id])
    elif connection.auth_method in {"api_key", "none"}:
        headers = {"Accept": "application/json"}
        if connection.auth_method == "api_key":
            try:
                secret = store.resolve_connection_secret(connection_id)
            except VaultUnavailableError:
                return _discovery("credential_store_locked", "Credential store is locked or unavailable")
            if not secret:
                return _discovery("credential_missing", "API key is not configured or needs to be re-entered")
            headers["Authorization"] = f"Bearer {secret}"
        if not live_enabled:
            return _discovery("live_probe_disabled", "Live model listing requires REVERSE_AGENT_MODEL_CONTROL_LIVE=1")
        # Anthropic-style APIs list models at {base}/v1/models (base has no /v1); OpenAI-style at {base}/models.
        suffix = "/v1/models" if connection.protocol_family == "anthropic" else "/models"
        url = f"{connection.base_url.rstrip('/')}{suffix}"
        try:
            status_code, body = (transport or _default_transport)(url, headers, timeout)
            payload = json.loads(body.decode("utf-8")) if 200 <= status_code < 300 else None
        except (HTTPError, URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return _discovery("invalid_upstream_response", "Upstream did not return a model list")
        for row in rows[:_MAX_DISCOVERED_MODELS]:
            value = row.get("id") if isinstance(row, dict) else None
            if isinstance(value, str) and _MODEL_ID_RE.fullmatch(value) and value not in model_ids:
                model_ids.append(value)
                from .magpie import parse_models
                parsed = parse_models({"object": "list", "data": [row]})
                entry_meta = dict(parsed[0]) if parsed else {}
                entry_meta["free_status"] = classify_model_free_status(row)
                metadata[value] = entry_meta
    else:
        return _discovery("unsupported_auth_method", "Listing models is not supported for this connection")
    return _record_discovery(store, connection_id, model_ids, metadata)


def _ambiguous_codex_account() -> dict[str, Any]:
    return _discovery("native_account_ambiguous", "Codex account discovery requires the same sole managed connection")


def _record_discovery(store: ModelProfileStore, connection_id: str,
                      model_ids: list[str], metadata: Mapping[str, Any], *,
                      native_codex_authority: str | None = None) -> dict[str, Any]:
    bound: dict[str, list[dict[str, str]]] = {}
    for binding in store.list_bindings_public():
        if binding.get("connection_id") == connection_id:
            bound.setdefault(binding.get("model_id", ""), []).append(
                {"binding_id": binding.get("binding_id", ""), "executor_id": binding.get("executor_id", "")})
    store.record_model_catalog(connection_id, model_ids, metadata, native_codex_authority=native_codex_authority)
    message = f"{len(model_ids)} models listed" if native_codex_authority else f"{len(model_ids)} models available"
    free_status = {
        model_id: metadata[model_id]["free_status"]
        for model_id in model_ids
        if isinstance(metadata.get(model_id), Mapping)
        and metadata[model_id].get("free_status") in _VALID_FREE_STATUSES
    }
    return {**_discovery("discovered", message, ok=True), "models": model_ids,
            "bound": {model_id: bound[model_id] for model_id in model_ids if model_id in bound},
            "free_status": free_status}


def sync_connection_models(
    *,
    store: ModelProfileStore,
    connection_id: str,
    live_enabled: bool,
    transport: ProbeTransport | None = None,
    timeout: float = 10.0,
    native_codex_listing: Callable[[], list[str] | None] | None = None,
    auto_bind: bool = True,
) -> dict[str, Any]:
    """Discover models and incrementally bind unblocked OpenCode models without overwriting."""
    result = discover_connection_models(
        store=store,
        connection_id=connection_id,
        live_enabled=live_enabled,
        transport=transport,
        timeout=timeout,
        native_codex_listing=native_codex_listing,
    )
    if auto_bind and result.get("ok"):
        try:
            connection = store.get_connection_public(connection_id)
        except KeyError:
            connection = {}
        is_managed_codex = (
            connection.get("executor_provider_id") == "codex"
            and connection.get("auth_method") == "external_cli_session"
        )
        if is_managed_codex:
            before_ids = {
                b["binding_id"] for b in store.list_bindings_public()
                if b.get("connection_id") == connection_id and b.get("executor_id") == "codex"
            }
            store.bind_discovered_catalog(connection_id)
            after_ids = {
                b["binding_id"] for b in store.list_bindings_public()
                if b.get("connection_id") == connection_id and b.get("executor_id") == "codex"
            }
            result["auto_bound"] = {
                "created": sorted(after_ids - before_ids),
                "reused": sorted(before_ids & after_ids),
                "skipped_blocked": [],
            }
        else:
            auto_bound = store.bind_discovered_catalog(
                connection_id, opencode_only=True, skip_blocked=True,
            )
            if isinstance(auto_bound, dict):
                result["auto_bound"] = auto_bound
    return result


def _discovery(status: str, message: str, *, ok: bool = False) -> dict[str, Any]:
    return {"ok": ok, "status": status, "message": message, "latency_ms": None, "models": [], "bound": {}}


class _ModelControlHandler(BaseHTTPRequestHandler):
    store = ModelProfileStore()
    live_enabled = False
    allowed_origin = "http://localhost:5173"
    external_session_refresh: Callable[[bool, str | None], None] = staticmethod(
        lambda _force, _connection_id: None
    )
    account_auth: AccountAuthManager | None = None
    usage_profiles: Callable[[], Mapping[str, Mapping[str, Any]]] = staticmethod(lambda: {})
    token_usage: Callable[[], Mapping[str, Any]] | None = None
    subscription_quotas: Callable[[], Mapping[str, Any]] = staticmethod(lambda: {})
    quota_guard_log: Callable[[], list[Any]] = staticmethod(lambda: [])
    claude_reset_status: Callable[[], Mapping[str, Any]] = staticmethod(lambda: {"enabled": False, "provider": "claude-code", "status": "UNKNOWN"})
    _auto_sync_lock = threading.Lock()
    _auto_sync_last_at: dict[str, float] = {}
    auto_sync_interval_seconds: float = _AUTO_SYNC_INTERVAL_SECONDS

    server_version = "reverse-agent-model-control/1"

    def _maybe_auto_sync_gateways(self) -> None:
        """Debounced background sync for enabled keyless local gateways and managed Codex."""
        if not self.live_enabled:
            return
        now = monotonic()
        due: list[tuple[str, float]] = []
        try:
            connections = self.store.list_connections_public()
        except Exception:  # best-effort background hook
            return
        with self._auto_sync_lock:
            for conn in connections:
                if not conn.get("enabled"):
                    continue
                is_gateway = (
                    conn.get("auth_method") == "none"
                    and keyless_gateway_base(conn) is not None
                )
                is_managed_codex = (
                    conn.get("executor_provider_id") == "codex"
                    and conn.get("auth_method") == "external_cli_session"
                )
                if not is_gateway and not is_managed_codex:
                    continue
                cid = str(conn.get("connection_id") or "")
                if not cid:
                    continue
                last = self._auto_sync_last_at.get(cid, -float("inf"))
                if now - last >= self.auto_sync_interval_seconds:
                    self._auto_sync_last_at[cid] = now
                    due.append((cid, 15.0 if is_managed_codex else 5.0))
        if not due:
            return
        store = self.store

        def _worker() -> None:
            for cid, sync_timeout in due:
                try:
                    sync_connection_models(
                        store=store, connection_id=cid, live_enabled=True,
                        timeout=sync_timeout, auto_bind=True,
                    )
                except Exception:  # best-effort background sync
                    continue

        threading.Thread(target=_worker, name="magpie-model-auto-sync", daemon=True).start()

    def log_message(self, format: str, *args: object) -> None:
        # Do not log request bodies, headers or secrets. The method/route/status
        # are already observable by the caller and need no default stderr log.
        return

    def do_OPTIONS(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if not self._check_origin():
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, PUT, POST, DELETE")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if not self._check_origin():
            return
        try:
            segments = self._segments()
            if segments == ["api", "model-profiles"]:
                self._send_json(HTTPStatus.OK, self.store.list_public())
                return
            if segments == ["api", "connections"]:
                self.external_session_refresh(False, None)
                self._send_json(HTTPStatus.OK, self.store.list_connections_public())
                return
            if len(segments) == 3 and segments[:2] == ["api", "connections"]:
                self.external_session_refresh(False, segments[2])
                self._send_json(
                    HTTPStatus.OK,
                    self.store.get_connection_public(segments[2]),
                )
                return
            if (
                len(segments) == 4
                and segments[:2] == ["api", "connections"]
                and segments[3] == "account-auth"
            ):
                self._send_json(
                    HTTPStatus.OK,
                    self._account_auth().status(segments[2]),
                )
                return
            if segments == ["api", "executors"]:
                self._send_json(HTTPStatus.OK, self.store.list_executors_public())
                return
            if len(segments) == 3 and segments[:2] == ["api", "executors"]:
                self._send_json(
                    HTTPStatus.OK,
                    self.store.get_executor_public(segments[2]),
                )
                return
            if segments == ["api", "bindings"]:
                self._maybe_auto_sync_gateways()
                self._send_json(HTTPStatus.OK, self.store.list_bindings_public())
                return
            if segments == ["api", "magpie"]:
                self._send_json(HTTPStatus.OK, {"settings": self.store.get_magpie(), "runtime": self.store.magpie_status()})
                return
            if segments == ["api", "agent-roster"]:
                self._send_json(HTTPStatus.OK, self.store.get_agent_roster_public())
                return
            if segments == ["api", "reset-announcements"]:
                self._send_json(HTTPStatus.OK, self.claude_reset_status())
                return
            if segments == ["api", "resources"]:
                self.external_session_refresh(False, None)
                external = self._magpie_source()
                mode = _resource_view_mode(self.path)
                self._send_json(HTTPStatus.OK, build_resource_view(
                    self.store, self.usage_profiles, tokens=self.token_usage, quotas=self.subscription_quotas,
                    guard_log=self.quota_guard_log, external=external, mode=mode))
                return
            if len(segments) == 3 and segments[:2] == ["api", "bindings"]:
                self._send_json(
                    HTTPStatus.OK,
                    self.store.get_binding_public(segments[2]),
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "route not found"})
        except Exception as error:  # handler boundary
            self._send_exception(error)

    def do_PUT(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if not self._check_origin():
            return
        try:
            segments = self._segments()
            if len(segments) == 3 and segments[:2] == ["api", "model-profiles"]:
                payload = self._read_json()
                payload["id"] = segments[2]
                self._send_json(HTTPStatus.OK, self.store.upsert(payload))
                return
            if len(segments) == 3 and segments[:2] == ["api", "connections"]:
                payload = self._read_json()
                payload["connection_id"] = segments[2]
                try:
                    previous = self.store.get_connection_public(segments[2])
                except KeyError:
                    previous = None
                self.store.upsert_connection(payload)
                current = self.store.get_connection_public(segments[2])
                if _external_session_truth_changed(previous, current):
                    self.external_session_refresh(True, segments[2])
                self._send_json(
                    HTTPStatus.OK,
                    self.store.get_connection_public(segments[2]),
                )
                return
            if segments == ["api", "magpie"]:
                self._send_json(HTTPStatus.OK, self.store.put_magpie(self._read_json()))
                return
            if segments == ["api", "agent-roster"]:
                self._send_json(HTTPStatus.OK, self.store.put_agent_roster(self._read_json()))
                return
            if len(segments) == 3 and segments[:2] == ["api", "bindings"]:
                payload = self._read_json()
                payload["binding_id"] = segments[2]
                self._send_json(
                    HTTPStatus.OK,
                    self.store.upsert_binding(payload),
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "route not found"})
        except Exception as error:  # handler boundary
            self._send_exception(error)

    def do_DELETE(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if not self._check_origin():
            return
        try:
            segments = self._segments()
            if len(segments) == 3 and segments[:2] == ["api", "model-profiles"]:
                self.store.delete(segments[2])
                self._send_json(HTTPStatus.OK, {"deleted": True})
                return
            if len(segments) == 3 and segments[:2] == ["api", "connections"]:
                self.store.delete_connection(segments[2])
                self._send_json(HTTPStatus.OK, {"deleted": True})
                return
            if len(segments) == 3 and segments[:2] == ["api", "bindings"]:
                self.store.delete_binding(segments[2])
                self._send_json(HTTPStatus.OK, {"deleted": True})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "route not found"})
        except Exception as error:  # handler boundary
            self._send_exception(error)

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if not self._check_origin():
            return
        try:
            segments = self._segments()
            if segments == ["api", "connections"]:
                try:
                    created = self.store.upsert_connection(self._read_json(), create_only=True)
                except ConnectionAlreadyExists as error:
                    self._send_json(HTTPStatus.CONFLICT, {"error": str(error)})
                    return
                connection_id = created["connection_id"]
                if _external_session_truth_changed(None, created):
                    self.external_session_refresh(True, connection_id)
                self._send_json(HTTPStatus.CREATED, self.store.get_connection_public(connection_id))
                return
            if (len(segments) == 4 and segments[:2] == ["api", "connections"]
                    and segments[3] in {"link-magpie-account", "unlink-magpie-account"}):
                payload = self._read_json()
                snapshot = {}
                ref = None
                if segments[3] == "link-magpie-account":
                    if (set(payload) != {"account_ref"} or not isinstance(payload["account_ref"], str)
                            or not payload["account_ref"]):
                        raise ValueError("link-magpie-account requires only a nonempty account_ref")
                    ref = payload["account_ref"]
                    source = self._magpie_source()
                    snapshot = _read_external(source) if source else {}
                else:
                    _require_empty_payload(payload)
                self._send_json(HTTPStatus.OK, self.store.set_native_account_link(segments[2], ref, snapshot))
                return
            if (
                len(segments) == 4
                and segments[:2] == ["api", "model-profiles"]
                and segments[3] == "default"
            ):
                self._send_json(
                    HTTPStatus.OK,
                    self.store.set_default(segments[2]),
                )
                return
            if (
                len(segments) == 4
                and segments[:2] == ["api", "model-profiles"]
                and segments[3] == "test"
            ):
                payload = self._read_json(optional=True)
                secret = _optional_request_secret(payload) or self.store.resolve_secret(
                    segments[2]
                )
                result = probe_openai_compatible(
                    profile=self.store.get_profile(segments[2]),
                    api_key=secret,
                    live_enabled=self.live_enabled,
                )
                self._send_json(HTTPStatus.OK, result.to_dict())
                return
            if (
                len(segments) == 4
                and segments[:2] == ["api", "connections"]
                and segments[3] == "test"
            ):
                payload = self._read_json(optional=True)
                result = probe_saved_connection(
                    store=self.store,
                    connection_id=segments[2],
                    payload=payload,
                    live_enabled=self.live_enabled,
                )
                self._send_json(HTTPStatus.OK, result.to_dict())
                return
            if len(segments) == 4 and segments[:2] == ["api", "connections"] and segments[3] == "models":
                _require_empty_payload(self._read_json(optional=True))
                self._send_json(HTTPStatus.OK, sync_connection_models(
                    store=self.store, connection_id=segments[2], live_enabled=self.live_enabled,
                    auto_bind=True))
                return
            if len(segments) == 4 and segments[:2] == ["api", "connections"] and segments[3] == "bind-models":
                payload = self._read_json(optional=True)
                if set(payload) - {"model_ids", "executor_id"}:
                    raise ValueError("bind-models accepts only model_ids and executor_id")
                self._send_json(HTTPStatus.OK, self.store.bind_connection_models(
                    segments[2], payload.get("model_ids"), payload.get("executor_id")))
                return
            if (
                len(segments) == 5
                and segments[:2] == ["api", "connections"]
                and segments[3] == "account-auth"
            ):
                action = segments[4]
                if action == "start":
                    _require_empty_payload(self._read_json(optional=True))
                    result = self._account_auth().start(segments[2])
                elif action == "callback":
                    payload = self._read_json(optional=True)
                    if set(payload).difference({"code"}):
                        raise ValueError("account auth callback accepts only code")
                    code = payload.get("code")
                    if code is not None and not isinstance(code, str):
                        raise ValueError("authorization code must be a string")
                    result = self._account_auth().callback(segments[2], code)
                elif action == "cancel":
                    _require_empty_payload(self._read_json(optional=True))
                    result = self._account_auth().cancel(segments[2])
                elif action == "logout":
                    _require_empty_payload(self._read_json(optional=True))
                    result = self._account_auth().logout(segments[2])
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "route not found"})
                    return
                self._send_json(HTTPStatus.OK, result)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "route not found"})
        except Exception as error:  # handler boundary
            self._send_exception(error)

    def _magpie_source(self) -> Callable[[], Mapping[str, Any]] | None:
        config = self.store.get_magpie()
        return ((lambda: fetch_magpie_snapshot(config["base_url"])) if config["enabled"]
                else (_magpie_external if magpie_enabled(os.environ) else None))

    def _segments(self) -> list[str]:
        path = urlsplit(self.path).path
        return [unquote(part) for part in path.split("/") if part]

    def _account_auth(self) -> AccountAuthManager:
        manager = self.account_auth
        if manager is None:
            raise ValueError("native account login is unavailable on this host")
        return manager

    def _read_json(self, *, optional: bool = False) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            if optional:
                return {}
            raise ValueError("request body is required")
        try:
            length = int(raw_length)
        except ValueError as error:
            raise ValueError("invalid Content-Length") from error
        if length < 0 or length > _MAX_BODY_BYTES:
            raise ValueError("request body exceeds limit")
        if length == 0 and optional:
            return {}
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("request body must be valid JSON") from error
        if not isinstance(payload, dict):
            raise ValueError("request JSON must be an object")
        return payload

    def _send_exception(self, error: Exception) -> None:
        if isinstance(error, KeyError):
            message = str(error.args[0]) if error.args else "not found"
            self._send_json(HTTPStatus.NOT_FOUND, {"error": message})
        elif isinstance(error, ValueError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
        else:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "internal model control error"},
            )

    def _send_json(self, status: HTTPStatus, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_forbidden(self) -> None:
        """Send opaque 403 response — no secrets, no body echo, no stack trace."""
        body = b'{"error":"forbidden"}'
        self.send_response(HTTPStatus.FORBIDDEN)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_origin(self) -> bool:
        """Server-side Origin gate.

        Origin absent      -> allow (trusted loopback CLI / non-browser)
        Origin == allowed -> allow (normal CORS)
        Origin != allowed -> 403 (fail closed before any handler logic)
        """
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        if origin == self.allowed_origin:
            return True
        self._send_forbidden()
        return False

    def _send_cors_headers(self) -> None:
        origin = self.headers.get("Origin")
        if origin and origin == self.allowed_origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")


def _optional_request_secret(payload: dict[str, Any]) -> str | None:
    value = payload.get("api_key", payload.get("apiKey"))
    if value in {None, ""}:
        return None
    if not isinstance(value, str) or len(value) > 4096:
        raise ValueError("api_key must be a string no longer than 4096 characters")
    return value


def _require_empty_payload(payload: dict[str, Any]) -> None:
    if payload:
        raise ValueError("request body must be an empty JSON object")


def _external_session_truth_changed(
    previous: dict[str, Any] | None,
    current: dict[str, Any],
) -> bool:
    if current.get("auth_method") not in {
        "account_login",
        "external_cli_session",
    }:
        return False
    if previous is None:
        return True
    return any(
        previous.get(field) != current.get(field)
        for field in ("provider", "base_url", "auth_method", "enabled")
    )


def _handler_factory(
    store: ModelProfileStore,
    *,
    live_enabled: bool,
    allowed_origin: str,
    external_session_refresh: Callable[[bool, str | None], None] | None = None,
    account_auth: AccountAuthManager | None = None,
    usage_profiles: Callable[[], Mapping[str, Mapping[str, Any]]] | None = None,
    token_usage: Callable[[], Mapping[str, Any]] | None = None,
    subscription_quotas: Callable[[], Mapping[str, Any]] | None = None,
    quota_guard_log: Callable[[], list[Any]] | None = None,
    claude_reset_status: Callable[[], Mapping[str, Any]] | None = None,
) -> type[_ModelControlHandler]:
    class ConfiguredHandler(_ModelControlHandler):
        pass

    ConfiguredHandler.store = store
    ConfiguredHandler.live_enabled = live_enabled
    ConfiguredHandler.allowed_origin = allowed_origin
    ConfiguredHandler.external_session_refresh = staticmethod(
        external_session_refresh or (lambda _force, _connection_id: None)
    )
    ConfiguredHandler.account_auth = account_auth
    ConfiguredHandler.usage_profiles = staticmethod(usage_profiles or (lambda: {}))
    ConfiguredHandler.token_usage = staticmethod(token_usage) if token_usage is not None else None
    ConfiguredHandler.subscription_quotas = staticmethod(subscription_quotas or (lambda: {}))
    ConfiguredHandler.quota_guard_log = staticmethod(quota_guard_log or (lambda: []))
    ConfiguredHandler.claude_reset_status = staticmethod(claude_reset_status or (lambda: {"provider": "claude-code", "enabled": False, "status": "UNKNOWN"}))
    ConfiguredHandler._auto_sync_lock = threading.Lock()
    ConfiguredHandler._auto_sync_last_at = {}
    return ConfiguredHandler


def store_from_environment() -> ModelProfileStore:
    from ..agent_cli_detection import detect_agent_clis
    store = ModelProfileStore(executor_detector=detect_agent_clis)
    raw = os.environ.get("REVERSE_AGENT_MODEL_PROFILES_JSON", "").strip()
    if not raw:
        return store
    payload = json.loads(raw)
    if not isinstance(payload, list):
        raise ValueError("REVERSE_AGENT_MODEL_PROFILES_JSON must be a JSON array")
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError("each model profile must be a JSON object")
        store.upsert(item)
    return store


def validate_bind_host(host: str) -> str:
    """Fail closed unless the control service binds to a loopback interface."""

    normalized = host.strip()
    if normalized == "localhost":
        return normalized
    try:
        address = ip_address(normalized)
    except ValueError as error:
        raise ValueError(
            "model control service host must be a loopback address or localhost"
        ) from error
    if not address.is_loopback:
        raise ValueError(
            "model control service host must be a loopback address or localhost"
        )
    return normalized


def run_model_control_service(
    *,
    host: str | None = None,
    port: int | None = None,
    store: ModelProfileStore | None = None,
) -> None:
    bind_host = validate_bind_host(
        host
        or os.environ.get(
            "REVERSE_AGENT_MODEL_CONTROL_HOST",
            "127.0.0.1",
        )
    )
    bind_port = port or int(os.environ.get("REVERSE_AGENT_MODEL_CONTROL_PORT", "8765"))
    allowed_origin = os.environ.get(
        "REVERSE_AGENT_MODEL_CONTROL_ORIGIN", "http://localhost:5173"
    )
    live_enabled = os.environ.get("REVERSE_AGENT_MODEL_CONTROL_LIVE") == "1"
    profiles = store or store_from_environment()
    state_path = getattr(profiles, "_state_path", None)
    writer = ProfileDirectoryWriter(state_path) if state_path is not None else None
    try:
        if writer is not None:
            # Replace only our own drained predecessor. A CombinedTrustedHost
            # may still have background work tied to an injected store.
            previous = getattr(profiles, "_standalone_control_writer", None)
            profiles.attach_profile_writer(writer, previous=previous)
            profiles._standalone_control_writer = writer
        with ExclusiveThreadingHTTPServer(
            (bind_host, bind_port),
            track_profile_handler(
                _handler_factory(profiles, live_enabled=live_enabled, allowed_origin=allowed_origin), writer),
        ) as server:
            server.serve_forever()
    finally:
        if writer is not None:
            writer.close()


if __name__ == "__main__":
    run_model_control_service()
