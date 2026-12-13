"""Secret-free Binding to OpenCode launch metadata resolver.

The resolver consumes only the public Task 3A GET contracts over a trusted
loopback connection.  It never asks Model Control for credential material and
rejects any secret-bearing field that appears unexpectedly.
"""

from __future__ import annotations

from dataclasses import dataclass
from http.client import HTTPConnection, HTTPSConnection
from ipaddress import ip_address
import json
from typing import Any, Callable, Mapping
from urllib.parse import quote, urlsplit

from .task_runtime import ExecutorRuntimeError


DEFAULT_MODEL_CONTROL_URL = "http://127.0.0.1:8765"
DEFAULT_TIMEOUT_SECONDS = 3.0
DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024

_SAFE_PUBLIC_STATUS_KEYS = {
    "secretstatus",
    "externalsessionstatus",
}

_SECRET_KEYS = {
    "apikey",
    "password",
    "secretkey",
    "credential",
    "credentials",
    "cookie",
    "authorization",
    "privatekey",
}

_SECRET_KEY_SUFFIXES = ("token", "secret")

Transport = Callable[[str, float, int], tuple[int, Any]]


class BindingResolutionError(ExecutorRuntimeError):
    """Finite, sanitized failure raised before OpenCode process launch."""


from ..model_access.contracts import NATIVE_CLI_PROVIDER_FOR_EXECUTOR, NATIVE_CLI_PROVIDERS, NATIVE_CODEX_CATALOG_BLOCKED

@dataclass(frozen=True, slots=True)
class OpenCodeBindingResolution:
    binding_ref: str
    connection_id: str
    executor_id: str
    provider_id: str
    model_id: str
    base_url: str
    auth_method: str
    external_session_status: str
    relay_required: bool = False
    native_endpoint: str = "/chat/completions"
    # A native CLI calling a keyless loopback gateway (Magpie) directly: no login, no relay.
    gateway_mode: bool = False


@dataclass(frozen=True, slots=True)
class CodexBindingResolution(OpenCodeBindingResolution):
    """Native identifiers and managed login; never a provider relay binding."""


class BindingResolver:
    def __init__(
        self,
        base_url: str = DEFAULT_MODEL_CONTROL_URL,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        transport: Transport | None = None,
    ) -> None:
        self._base_url = _validate_loopback_base_url(base_url)
        if not isinstance(timeout, (int, float)) or timeout <= 0 or timeout > 30:
            raise BindingResolutionError("model_control_timeout_invalid")
        if (
            not isinstance(max_response_bytes, int)
            or max_response_bytes <= 0
            or max_response_bytes > 1024 * 1024
        ):
            raise BindingResolutionError("model_control_response_limit_invalid")
        self._timeout = float(timeout)
        self._max_response_bytes = max_response_bytes
        self._transport = transport or _http_get_json

    def resolve(
        self,
        binding_ref: str,
        *,
        task_executor: str,
    ) -> OpenCodeBindingResolution | CodexBindingResolution:
        binding_id = _required_text(binding_ref, "binding_ref", maximum=200)
        if task_executor not in {"opencode", "codex", "claude_code"}:
            raise BindingResolutionError("binding_requires_opencode_executor")

        binding = self._get_object("binding", "/api/bindings", binding_id)
        if binding.get("enabled") is not True:
            raise BindingResolutionError("binding_disabled")
        if binding.get("binding_id") != binding_id:
            raise BindingResolutionError("binding_identity_mismatch")
        executor_id = _required_text(
            binding.get("executor_id"), "binding_executor_id", maximum=80
        )
        if executor_id != task_executor:
            raise BindingResolutionError("binding_executor_mismatch")
        connection_id = _required_text(
            binding.get("connection_id"), "binding_connection_id", maximum=80
        )

        connection = self._get_object(
            "connection", "/api/connections", connection_id
        )
        if connection.get("enabled") is not True:
            raise BindingResolutionError("connection_disabled")
        if connection.get("connection_id") != connection_id:
            raise BindingResolutionError("connection_identity_mismatch")

        # A paid subscription behind a gateway (#1743). The host reports its verdict, made
        # with the Owner's settings; one that reports none is judged by the defaults.
        from .subscription_gateway import BLOCKED, block_cause
        verdict = binding.get("dispatch_block")
        if verdict == NATIVE_CODEX_CATALOG_BLOCKED:
            raise BindingResolutionError(NATIVE_CODEX_CATALOG_BLOCKED)
        if verdict or not isinstance(verdict, str) and block_cause(
                binding.get("model_id"), connection, executor_id, {}):
            raise BindingResolutionError(BLOCKED)

        executor = self._get_object("executor", "/api/executors", executor_id)
        if executor.get("executor_id") != executor_id:
            raise BindingResolutionError("executor_identity_mismatch")
        provider_id = _required_text(
            connection.get("provider"), "connection_provider", maximum=80
        )
        if executor.get("operational") is not True:
            # A relay run uses the CLI with the connection's API key, never the claude.ai login,
            # so a present CLI without that login still serves Anthropic relay bindings.
            from ..model_access.contracts import is_anthropic_relay_connection
            from ..model_access.contracts import keyless_gateway_base
            public_connection = {**connection, "executor_provider_id": provider_id}
            relay_ready = (executor.get("readiness_status") == "managed_login_unavailable" and (
                (task_executor == "claude_code" and is_anthropic_relay_connection(public_connection))
                or (task_executor in {"claude_code", "codex"} and keyless_gateway_base(public_connection) is not None)))
            if not relay_ready:
                raise BindingResolutionError("executor_not_operational")
        raw_model_id = _required_text(
            binding.get("model_id"), "binding_model_id", maximum=200
        )
        if task_executor in NATIVE_CLI_PROVIDER_FOR_EXECUTOR:
            from .codex_executor import validate_codex_model
            native_provider = NATIVE_CLI_PROVIDER_FOR_EXECUTOR[task_executor]
            upstream, protocol, _ = NATIVE_CLI_PROVIDERS[native_provider]
            from ..model_access.contracts import is_anthropic_relay_connection, keyless_gateway_base
            gateway_base = keyless_gateway_base({**connection, "executor_provider_id": provider_id})
            relay_mode = gateway_base is None and task_executor == "claude_code" and is_anthropic_relay_connection(
                {**connection, "executor_provider_id": provider_id})
            if task_executor == "claude_code":
                from .claude_executor import validate_claude_model
                model_id = validate_claude_model(raw_model_id, relay_mode=relay_mode or gateway_base is not None)
            elif gateway_base is not None:
                from .codex_executor import validate_gateway_model
                model_id = validate_gateway_model(raw_model_id)
            else:
                model_id = validate_codex_model(raw_model_id)
            if not relay_mode and gateway_base is None:
                if (provider_id != native_provider or connection.get("upstream_provider_id") != upstream
                        or connection.get("protocol_family") != protocol):
                    raise BindingResolutionError("codex_requires_openai_managed_connection" if task_executor == "codex"
                                                 else f"{task_executor}_requires_managed_connection")
                if connection.get("auth_method") != "external_cli_session":
                    raise BindingResolutionError(f"{task_executor}_requires_managed_session_binding")
        else:
            model_id = _normalize_model_id(provider_id, raw_model_id)
            relay_mode = False
            gateway_base = None
        from ..model_access.contracts import anthropic_endpoint, gateway_anthropic_root
        if gateway_base is not None:
            # Claude Code appends /v1/messages itself; Codex calls <base>/responses.
            base_url = _validate_provider_base_url(
                gateway_anthropic_root(gateway_base) if task_executor == "claude_code" else gateway_base)
        else:
            base_url = _validate_provider_base_url(
                anthropic_endpoint({**connection, "executor_provider_id": provider_id}) if relay_mode
                else connection.get("base_url"))

        auth_method = _required_text(
            connection.get("auth_method"), "connection_auth_method", maximum=40
        )
        external_session_status = _required_text(
            connection.get("external_session_status"),
            "external_session_status",
            maximum=40,
        )
        if auth_method == "api_key":
            relay_required = True
        elif auth_method in {"external_cli_session", "account_login"}:
            if external_session_status not in {"executor_managed", "available"}:
                raise BindingResolutionError("external_session_unavailable")
            relay_required = False
        elif auth_method != "none":
            raise BindingResolutionError("auth_method_unsupported")
        else:
            relay_required = False

        if "native_codex_catalog_authority" in binding:
            # The connection and executor reads may straddle a remap. Check
            # the same scoped listing on the binding after those reads.
            current = self._get_object("binding", "/api/bindings", binding_id)
            identity_fields = ("binding_id", "connection_id", "executor_id", "model_id", "native_codex_catalog_authority")
            if (not binding["native_codex_catalog_authority"] or current.get("dispatch_block") != ""
                    or current.get("enabled") is not True
                    or any(current.get(field) != binding.get(field) for field in identity_fields)):
                raise BindingResolutionError(NATIVE_CODEX_CATALOG_BLOCKED)

        resolution_type = CodexBindingResolution if task_executor in NATIVE_CLI_PROVIDER_FOR_EXECUTOR else OpenCodeBindingResolution
        return resolution_type(
            binding_ref=binding_id,
            connection_id=connection_id,
            executor_id=executor_id,
            provider_id=provider_id,
            model_id=model_id,
            base_url=base_url,
            auth_method=auth_method,
            external_session_status=external_session_status,
            relay_required=relay_required,
            native_endpoint="/responses" if binding.get("native_endpoint") == "/responses" else "/chat/completions",
            gateway_mode=gateway_base is not None,
        )

    def _get_object(self, kind: str, route: str, identifier: str) -> Mapping[str, Any]:
        url = f"{self._base_url}{route}/{quote(identifier, safe='')}"
        try:
            status, payload = self._transport(
                url, self._timeout, self._max_response_bytes
            )
        except BindingResolutionError:
            raise
        except Exception as exc:
            raise BindingResolutionError("model_control_unavailable") from exc
        if status == 404:
            raise BindingResolutionError(f"{kind}_not_found")
        if status != 200:
            raise BindingResolutionError(f"{kind}_fetch_failed")
        if not isinstance(payload, Mapping):
            raise BindingResolutionError(f"{kind}_response_not_object")
        _reject_secret_material(payload)
        return payload


def _validate_loopback_base_url(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BindingResolutionError("model_control_url_invalid")
    normalized = value.strip().rstrip("/")
    parsed = urlsplit(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise BindingResolutionError("model_control_url_invalid")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise BindingResolutionError("model_control_url_invalid")
    if parsed.path not in {"", "/"}:
        raise BindingResolutionError("model_control_url_invalid")
    host = parsed.hostname.casefold()
    if host != "localhost":
        try:
            address = ip_address(host)
        except ValueError as exc:
            raise BindingResolutionError("model_control_not_loopback") from exc
        if address not in {ip_address("127.0.0.1"), ip_address("::1")}:
            raise BindingResolutionError("model_control_not_loopback")
    return normalized


def _http_get_json(url: str, timeout: float, max_response_bytes: int) -> tuple[int, Any]:
    parsed = urlsplit(url)
    if parsed.scheme == "https":
        connection: HTTPConnection = HTTPSConnection(
            parsed.hostname, parsed.port, timeout=timeout
        )
    else:
        connection = HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    path = parsed.path or "/"
    try:
        connection.request("GET", path, headers={"Accept": "application/json"})
        response = connection.getresponse()
        status = int(response.status)
        raw = response.read(max_response_bytes + 1)
    except BindingResolutionError:
        raise
    except Exception as exc:
        raise BindingResolutionError("model_control_unavailable") from exc
    finally:
        connection.close()
    if len(raw) > max_response_bytes:
        raise BindingResolutionError("model_control_response_too_large")
    if status != 200:
        return status, None
    try:
        return status, json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BindingResolutionError("model_control_invalid_json") from exc


def _reject_secret_material(value: Any) -> None:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            normalized = str(key).replace("_", "").replace("-", "").casefold()
            if normalized not in _SAFE_PUBLIC_STATUS_KEYS and (
                normalized in _SECRET_KEYS
                or normalized.endswith(_SECRET_KEY_SUFFIXES)
            ):
                raise BindingResolutionError("secret_material_rejected")
            _reject_secret_material(nested)
    elif isinstance(value, (list, tuple)):
        for nested in value:
            _reject_secret_material(nested)


def _required_text(value: Any, field: str, *, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BindingResolutionError(f"{field}_invalid")
    normalized = value.strip()
    if len(normalized) > maximum:
        raise BindingResolutionError(f"{field}_invalid")
    return normalized


def _normalize_model_id(provider_id: str, model_id: str) -> str:
    if "/" not in model_id:
        return f"{provider_id}/{model_id}"
    prefix, suffix = model_id.split("/", 1)
    if prefix != provider_id:
        # Gateway-namespaced model ids (e.g. "workbuddy/glm-5.3" on an
        # openai-compatible connection) are the upstream's own identifiers,
        # not a provider-prefix mismatch.  Treat the whole string as the
        # upstream model id so such bindings can resolve and run.
        return f"{provider_id}/{model_id}"
    if not suffix:
        raise BindingResolutionError("binding_model_id_invalid")
    return model_id


def _validate_provider_base_url(value: Any) -> str:
    normalized = _required_text(value, "connection_base_url", maximum=2048).rstrip(
        "/"
    )
    parsed = urlsplit(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise BindingResolutionError("connection_base_url_invalid")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise BindingResolutionError("connection_base_url_invalid")
    return normalized
