"""Rare host-side availability observations; catalogs never prove entitlement."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Mapping

# "model is not supported": Copilot answers "The requested model is not supported."
UNAVAILABLE_MARKERS = ('model_not_supported', 'model is not supported', 'not allowed for user type', 'not_allowed', 'not-allowed', 'not allowed',
                       'model_not_found', 'invalid_api_key', 'authentication_error')
# A tool-less review call the upstream refused outright (model_review_transport). One
# request can be refused for its own sake, so the binding rests for an hour, not a day.
REVIEW_REFUSED_RE = re.compile(r"MODEL_UNAVAILABLE:(review_http_4\d\d)")
REVIEW_REFUSED_TTL_SECONDS = 3600
POOL_NO_MATCH_TTL_SECONDS = 1800


def native_owner_account(binding: Mapping[str, Any], connection: Mapping[str, Any]) -> bool:
    return (connection.get('auth_method') == 'external_cli_session'
            or binding.get('executor_id') in {'codex', 'claude_code'}
            or binding.get('model_id', '').lower().split('/', 1)[0] in {'codex', 'claude'})


# Provider-side overload is transient: not an entitlement problem, a quota limit
# or capability evidence. The same model or tier is retried after a backoff.
# Only capacity wording: generic "try again later" also ends usage-limit messages.
OVERLOAD_RE = re.compile(r"at capacity|overloaded|server (?:is )?busy|api_error_(?:503|529)"
                         r"|(?:http|status|error)[ _:]*529|503 service unavailable", re.I)
# Stored classes that are never re-read as overload from their detail text.
_NOT_OVERLOAD_CLASS = re.compile(r"limit|quota|rate|429|unavailable|refus|no_willing|policy", re.I)
OVERLOADED = "provider_overloaded"

# Shared rate-limit/quota/restriction refusal patterns reused by quota_guard (#1944)
# and OpenCode/probe rate-limit detection (#1937, #1942).
SHORT_WINDOW_LIMIT_PATTERN = (
    r"\b(?:rpm|tpm)(?:/(?:rpm|tpm))?\s*(?:exhausted|limit)"
    r"|inference\s+exceeds\s+(?:tpm|rpm)(?:/(?:tpm|rpm))?\s+limit"
    r"|请求频率超限|频率超限|超出频率限制|调用频率超限|并发(?:数)?超限"
)
PERIODIC_QUOTA_PATTERN = (
    r"\b(?:free\s+)?usage\s+limit\s+reached\b|\bout\s+of\s+its\s+allowance\b"
    r"|\brequests?\s+(?:have\s+|has\s+)?exceeded\s+(?:the\s+|your\s+)?quota\b"
)
ACCOUNT_RESTRICTED_PATTERN = r"调用功能已暂时受限|账号存在异常调用"

# Recognize an account's rate-limit reply in an executor error or an OpenCode
# retry event, including Magpie's generic exit diagnostics and bilingual CN/EN RPM/TPM limits.
_PROVIDER_RATE_LIMIT_REPLY_RE = re.compile(
    r"^(?:too many requests\b|rate[ _-]limit(?:ed)?\b|(?:(?:http|status)[ :=]+)?429\b)"
    r"|status=429\b|\(429\b|\(http\s+429\b"
    # Wordings seen behind 35-min "stalls" on prod (#1937): OpenCode retried them
    # silently because none matched. Trae CN quota, the gateway's "(HTTP 429, ...)"
    # suffix, and a provider's temporary account restriction.
    + "|" + SHORT_WINDOW_LIMIT_PATTERN
    + "|" + PERIODIC_QUOTA_PATTERN
    + "|" + ACCOUNT_RESTRICTED_PATTERN,
    re.IGNORECASE,
)


# Windows reports these for a child killed from outside: TerminateProcess during
# shutdown or logoff (DBG_TERMINATE_PROCESS) and a closed console or Ctrl+C
# (STATUS_CONTROL_C_EXIT). The agent did not fail; the machine stopped it.
EXTERNAL_TERMINATION_EXIT_CODES = frozenset({0x40010004, 0xC000013A})
EXECUTOR_TERMINATED = "executor_terminated"
# A redeploy changed the host's code under an in-flight run: its durable resume
# refuses the old authority/planning identity (#1515). A host fault, not the model's.
HOST_VERSION_CHANGED = "host_version_changed"
OWNER_WINDOW_POOL_MISROUTE = "owner_window_binding_outside_confirmed_pool"
# Owner decision 2026-11-12 B: failures the host classifies as not the model's fault
# (a stall with no output, an external kill, a redeploy under the run). Goal retries
# and measured agent profiles both read this one definition.
# The connection to the provider broke, or a gateway in front of it answered 502/504
# (or a 52x edge error). Nothing judged the model: #1505 stopped for good on an
# ECONNRESET and spent max_retries on a 502 (2026-11-23).
UPSTREAM_CONNECTION = "network_provider_failure"
HOST_RETRY_CLASSES = frozenset({"executor_stalled", "server_stream_stalled", EXECUTOR_TERMINATED, HOST_VERSION_CHANGED,
                                UPSTREAM_CONNECTION})
_GATEWAY_STATUS = r"(?:502|504|52[0-7])"
# Only the host's own diagnostic head (the structured status, or the "(502: you can
# retry your request)" suffix a relay adds), never a status quoted in free prose.
_GATEWAY_DETAIL_RE = re.compile(
    rf"^opencode_nonzero:exit=\d+:executor_nonzero(?: name=\w+)?"
    rf"(?: status={_GATEWAY_STATUS}\b| message=.*\({_GATEWAY_STATUS}: you can retry your request\))", re.DOTALL)
_GATEWAY_CLASS_RE = re.compile(rf"(?:claude_code|codex)_turn_failed:api_error_{_GATEWAY_STATUS}")


def upstream_connection_failure(classification: str, detail: str) -> bool:
    """A broken provider connection or a gateway error: an upstream fault, not the model's."""
    cls = (classification or "").strip().lower()
    return (cls == UPSTREAM_CONNECTION or bool(_GATEWAY_CLASS_RE.fullmatch(cls))
            or (cls == "executor_nonzero" and bool(_GATEWAY_DETAIL_RE.match((detail or "").strip()))))


def external_termination(exit_code: int) -> bool:
    return (exit_code & 0xFFFFFFFF) in EXTERNAL_TERMINATION_EXIT_CODES


def provider_overloaded(value: str) -> bool:
    return bool(OVERLOAD_RE.search(value or ""))


def provider_rate_limit_reply(value: str) -> bool:
    text = (value or "").strip()
    if no_credits_error(text):
        return False
    return bool(_PROVIDER_RATE_LIMIT_REPLY_RE.search(text))


# Classifications whose failure_detail may still be inspected for provider-overload
# wording (empty/generic/executor-nonzero/legacy turn failures/host-retry classes).
# Model-judging classifications (e.g. deterministic_validation_failure, timeout,
# model_review_rejected, MODEL_REFUSED, functional check failures) are excluded so
# test or review output mentioning "overloaded" is never misread as provider overload (#1620).
_OVERLOAD_DETAIL_CLASSES = frozenset({
    "",
    "failed",
    "executor_error",
    "executor_nonzero",
    "role_failed",
    "coordinator_execution_error",
    "server_session_error",
    "codex_turn_failed",
    "claude_code_turn_failed",
    "codex_process_failed",
    "claude_code_process_failed",
    "network_provider_failure",
}) | HOST_RETRY_CLASSES
_OVERLOAD_DETAIL_PREFIXES = (
    "codex_turn_failed:",
    "claude_code_turn_failed:",
    "opencode_nonzero",
)


def executor_failure_detail(classification: str) -> bool:
    """The failure's detail is the executor's or provider's own text, not a model's.

    Model-judging classes (model_review_rejected, deterministic_validation_failure,
    MODEL_REFUSED, timeout, functional checks...) record what a model or a test wrote,
    which may quote provider errors; their detail is never read as a provider answer.
    """
    classification = classification or ""
    return classification in _OVERLOAD_DETAIL_CLASSES or classification.startswith(_OVERLOAD_DETAIL_PREFIXES)


def transient_overload(classification: str, detail: str) -> bool:
    """Return True for explicit provider overload or allowlisted generic/host failures with overload detail.

    Model-judging classifications (such as deterministic_validation_failure, timeout,
    model_review_rejected, MODEL_REFUSED, or functional check failures) as well as
    rate/quota limits, entitlement errors, and refusals are never reclassified from
    detail text.
    """
    cls = (classification or "").strip().lower()
    if cls.startswith(OVERLOADED):
        return True
    if _NOT_OVERLOAD_CLASS.search(cls):
        return False
    if cls not in _OVERLOAD_DETAIL_CLASSES and not cls.startswith(_OVERLOAD_DETAIL_PREFIXES):
        return False
    from .codex_protocol import usage_limit_hit
    return provider_overloaded(detail) and not usage_limit_hit(detail or "")


def availability_error(value: str) -> str | None:
    return next((marker for marker, token in _AVAILABILITY_TOKENS if token.search(value or "")), None)


# Markers that name the model itself, so they can be read from any failure's detail,
# whatever the executor called the failure (#1945). The broader markers above ("not
# allowed", ...) also occur in ordinary agent tool errors and stay class-gated.
MODEL_REFUSAL_MARKERS = ('model_not_supported', 'model is not supported', 'model_not_found',
                         'not allowed for user type')


# The upstream's own HTTP 4xx answer, read field by field in the formats executors
# record it (#1945); free text around a status is never searched:
#   opencode     "name=APIError message=Copilot: The requested model is not supported. status=400"
#                (``_single_error_diagnostic``: name/code/message/msg fields and status=, any order)
#   Claude Code  "API Error: 400 Copilot: The requested model is not supported."
#                "API Error: 400 {"error": {"code": "model_not_supported", ...}}"
#   Codex        "(HTTP 400, model_not_supported, request id ...)"
#   any          "HTTP 404 {"error": {"code": "model_not_found", ...}}"
# In a JSON body only the error object's code, type and message count.
_KV_FIELD = re.compile(r"(?:(?<=\s)|^)(name|code|message|msg|status)=")
_CLAUDE_API_ERROR = re.compile(r"\bAPI Error:\s*4\d\d\b\s*(?P<body>.*)$")
_CODEX_HTTP_CODE = re.compile(r"\(HTTP\s*4\d\d,\s*(?P<code>[A-Za-z0-9_.-]+)\s*[,)]")
_JSON_AFTER_4XX = re.compile(r"\b(?:HTTP\s*|status(?:_code)?\s*[=:]\s*)4\d\d\b\s*(?P<body>\{.*)$", re.IGNORECASE)
# Codex relays a provider error body without its status: "Terminal: {"error": {...,
# "type": "invalid_request_error"}}". Only that error type counts as a 4xx answer.
_CODEX_TERMINAL_JSON = re.compile(r"\bTerminal:\s*(?P<body>\{.*)$")


def provider_error_pattern(pattern: str) -> re.Pattern[str]:
    """Match provider errors as words, excluding filenames and Windows or POSIX path components."""
    return re.compile(r"(?<![\w./\\-])(?:" + pattern + r")(?![\w/\\-])(?!\.\w)", re.IGNORECASE)


_AVAILABILITY_TOKENS = tuple(
    (marker.replace(' ', '_'), provider_error_pattern(re.escape(marker) + "|" + re.escape(marker.replace(' ', '_'))))
    for marker in UNAVAILABLE_MARKERS)
MODEL_REFUSAL_CODES = frozenset(marker.replace(' ', '_') for marker in MODEL_REFUSAL_MARKERS)
_REFUSAL_TOKENS = tuple((code, token) for code, token in _AVAILABILITY_TOKENS if code in MODEL_REFUSAL_CODES)


def _kv_provider_fields(line: str) -> list[str]:
    """code/message/msg values of an opencode diagnostic line whose status= field is 4xx."""
    found = list(_KV_FIELD.finditer(line))
    fields: list[tuple[str, str]] = []
    for index, match in enumerate(found):
        stop = found[index + 1].start() if index + 1 < len(found) else len(line)
        fields.append((match.group(1), line[match.end():stop].strip()))
    # ``_single_error_diagnostic`` may omit ``name``; its 4xx ``status=`` field marks the
    # line as a provider answer whatever the field order.
    if not any(key == 'status' and re.fullmatch(r"4\d\d", value) for key, value in fields):
        return []
    return [value for key, value in fields if key in {'code', 'message', 'msg'}]


def _json_error_fields(body: str) -> list[str]:
    """code/type/message of the error object in a JSON provider body."""
    try:
        payload, _ = json.JSONDecoder().raw_decode(body.strip())
    except ValueError:
        return []
    if not isinstance(payload, dict):
        return []
    error = payload.get('error', payload)
    if isinstance(error, str):
        return [error]
    if not isinstance(error, dict):
        return []
    return [str(error[key]) for key in ('code', 'type', 'message') if isinstance(error.get(key), str)]


def _provider_answer_fields(line: str) -> list[str]:
    fields = _kv_provider_fields(line)
    claude = _CLAUDE_API_ERROR.search(line)
    if claude:
        body = claude.group('body')
        fields += _json_error_fields(body) if body.lstrip().startswith('{') else [body]
    fields += [match.group('code') for match in _CODEX_HTTP_CODE.finditer(line)]
    for match in _JSON_AFTER_4XX.finditer(line):
        fields += _json_error_fields(match.group('body'))
    terminal = _CODEX_TERMINAL_JSON.search(line)
    if terminal:
        body = _json_error_fields(terminal.group('body'))
        if 'invalid_request_error' in body:
            fields += body
    return fields


_POOL_NO_MATCH = re.compile(r"\bResourcePoolNoMatchingBinding\b")


def provider_terminal_pool_no_match(value: str) -> bool:
    """Recognize a no-match refusal inside a structured terminal provider error."""
    fields = _json_error_fields(value or "")
    return "invalid_request_error" in fields and any(_POOL_NO_MATCH.search(field) for field in fields)


def codex_pool_no_match_classification(
    *, binding_ref: str, model_id: str, connection_id: str, base_url: str, auth_method: str,
) -> str | None:
    """Bind a refusal to one effective Codex Magpie route without exposing the connection data."""
    from .resource_allowances import gateway_connection
    from .routing_inputs import routing_group_id

    if not (binding_ref and connection_id and routing_group_id(model_id)
            and gateway_connection({"base_url": base_url})):
        return None
    route = json.dumps([binding_ref, model_id, connection_id, base_url.rstrip("/"), auth_method],
                       separators=(",", ":"))
    return "codex_turn_failed:resource_pool_no_matching_binding:" + hashlib.sha256(route.encode()).hexdigest()


def model_refusal_error(value: str) -> str | None:
    """The marker of an upstream refusing the model itself, else None (#1945).

    Only a model-naming marker in a field of a provider 4xx answer counts (see the
    formats above); text an agent printed around a status never does.
    """
    for line in (value or '').splitlines():
        for field in _provider_answer_fields(line):
            for marker, token in _REFUSAL_TOKENS:
                if token.search(field):
                    return marker
    return None


_LOGIN_REQUIRED = provider_error_pattern(
    r"not (?:logged|signed) in|login required|please (?:log|sign) in|run (?:codex login|/login)")
_AUTH_FAILED = provider_error_pattern(
    r"(?:http|status(?:code)?|api error)[ :=]+401|401 unauthorized|authentication_error|invalid_api_key|invalid_auth_token")


def provider_access_failure(error: Any, *, native: str = "") -> str:
    """Read only an adapter's error fields. Never infer access from tool output or a transcript."""
    if isinstance(error, str):
        error = {"message": error}
    if not isinstance(error, Mapping):
        return ""
    for part in (error, error.get("data")):
        if not isinstance(part, Mapping):
            continue
        if any(str(part.get(k)) == "401" for k in ("status", "statusCode", "status_code")):
            return "auth_provider_route_failure"
        for key in ("code", "type", "message", "msg"):
            text = part.get(key)
            if not isinstance(text, str):
                continue
            if _LOGIN_REQUIRED.search(text):
                return f"{native}_managed_login_unavailable" if native else "auth_provider_route_failure"
            if _AUTH_FAILED.search(text) or text.lower() == "unauthorized":
                return "auth_provider_route_failure"
            if text.strip().lower() == "unsupported_model":
                return "MODEL_UNAVAILABLE:model_not_supported"
            for marker, token in _REFUSAL_TOKENS:
                if token.search(text):
                    return "MODEL_UNAVAILABLE:" + marker
    return ""


def assistant_access_issue(classification: str, detail: str = "") -> str:
    """Stable categories shared by retry decisions and the desktop recovery offer."""
    code = classification or ""
    if code == "blocked" and (detail or "").startswith("worktree_preparation_failed:"):
        code = detail
    if code == "MODEL_UNAVAILABLE" and detail in MODEL_REFUSAL_CODES | {"authentication_error", "invalid_api_key"}:
        code += ":" + detail
    code = code.removeprefix("worktree_preparation_failed:")
    if code in {"codex_managed_login_unavailable", "claude_code_managed_login_unavailable",
                "binding_resolution_failed:external_session_unavailable"}:
        return "login"
    if code in {"auth_provider_route_failure", "claude_code_turn_failed:api_error_401",
                "MODEL_UNAVAILABLE:authentication_error", "MODEL_UNAVAILABLE:invalid_api_key"}:
        return "access"
    if code in {"binding_resolution_failed:executor_not_operational", "assistant_binding_unavailable"}:
        return "unavailable"
    if code.startswith("MODEL_UNAVAILABLE:") and code.split(":", 1)[1] in MODEL_REFUSAL_CODES:
        return "model"
    # Older Codex/OpenCode runs stored a generic class and the structured provider response.
    if executor_failure_detail(code) and model_refusal_error((detail or "").split("Earlier diagnostic:", 1)[0]):
        return "model"
    return ""


# A billing answer that says the account has no credits to spend is not a
# transient state: the upstream stays unpaid until somebody buys credits. The
# binding is UNAVAILABLE for a week, so routing stops offering that upstream's
# paid models instead of re-paying for the same refusal every few hours
# (#1525).
NO_CREDITS = 'no_credits'
NO_CREDITS_TTL_SECONDS = 7 * 86400
GROUP_NO_CREDITS_TTL_SECONDS = 3600


def canonical_group_model(model_id: object) -> str:
    """Normalize a Magpie model id across executors (strip ``openai-compatible/`` prefix)."""
    text = str(model_id or "").strip()
    if text.startswith("openai-compatible/"):
        text = text[len("openai-compatible/"):]
    return text


def no_credits_ttl(model_id: object) -> int:
    """How long a no-credits answer rests a binding.

    A single upstream stays unpaid until credits are bought (a week). A routing
    group (``group/...``) fails over across members, so one member out of
    credits rests the group for an hour only.
    """
    return GROUP_NO_CREDITS_TTL_SECONDS if canonical_group_model(model_id).startswith("group/") else NO_CREDITS_TTL_SECONDS
# Wording that names an absent or spent credit balance and asks for a purchase.
_NO_CREDITS_RE = re.compile(
    r"\b(?:insufficient|exhausted|depleted|spent|exceeded|empty|lacking)\s+credits?\b"
    r"|\bcredits?\s+(?:are\s+|is\s+|have\s+been\s+|has\s+been\s+)?(?:exhausted|depleted|exceeded|used\s+up|spent|gone|empty)\b"
    r"|\b(?:no|without)\s+credits?\s+(?:remaining|left|available)\b"
    r"|\b(?:out\s+of|ran\s+out\s+of|not\s+enough)\s+credits?\b"
    r"|\bnever\s+purchased\s+credits?\b"
    r"|\b(?:insufficient|exhausted|depleted)\s+balance\b"
    r"|\bbalance\s+(?:is\s+|has\s+been\s+)?(?:insufficient|exhausted|depleted|too\s+low)\b"
    r"|\bpurchase\s+(?:add[-\s]?on\s+)?(?:packs?|credits?)\b"
    # Chinese gateways (e.g. SenseTime Raccoon via Magpie, 2026-11-30, as HTTP 400):
    # "积分余额不足，请充值后重试" / "余额不足" / "额度不足" / "请充值".
    r"|(?:积分|余额|额度|点数)(?:余额)?不足"
    r"|请(?:先)?充值",
    re.IGNORECASE,
)


def no_credits_error(value: str) -> str | None:
    """``NO_CREDITS`` when a provider answer says the account has no credits left.

    This is a billing state, not a rate limit and not an entitlement probe: the
    same upstream answers again until credits are bought, so the binding is held
    UNAVAILABLE instead of being retried on every dispatch.
    """
    text = value or ''
    return NO_CREDITS if _NO_CREDITS_RE.search(text) else None


def probe_failure_observation(*, now: float, status_code: int | None = None,
                              error: str = '') -> dict[str, Any]:
    """Classify a failed background probe so 402/404/403/400 stop tight re-probing."""
    if status_code == 402 or no_credits_error(error):
        return observation(now=now, state='UNAVAILABLE', reason=NO_CREDITS,
                           ttl_seconds=NO_CREDITS_TTL_SECONDS)
    marker = availability_error(error)
    if marker:
        return observation(now=now, state='UNAVAILABLE', reason=marker, ttl_seconds=86400)
    lowered = (error or '').lower()
    if status_code == 404 or 'not_found_error' in lowered:
        return observation(now=now, state='UNAVAILABLE', reason='model_not_found', ttl_seconds=86400)
    if status_code in (401, 403) or 'cloudflare' in lowered or 'error-1010' in lowered:
        reason = f'http_{status_code}' if isinstance(status_code, int) else 'http_403'
        return observation(now=now, state='UNAVAILABLE', reason=reason, ttl_seconds=86400)
    if status_code == 400 or 'invalid_request_error' in lowered:
        return observation(now=now, state='UNAVAILABLE', reason='probe_invalid_request', ttl_seconds=86400)
    if status_code == 429 or provider_rate_limit_reply(error):
        return observation(now=now, state='TRANSIENT', reason='rate_limited', ttl_seconds=1800)
    return observation(now=now, success=False, error=error)


def observation(*, now: float, success: bool = False, error: str = '',
                state: str | None = None, reason: str | None = None,
                ttl_seconds: float | None = None) -> dict[str, Any]:
    marker = None if success else availability_error(error)
    if success:
        resolved_state, resolved_reason = 'AVAILABLE', 'verified_request'
    elif state is not None:
        resolved_state = state
        resolved_reason = reason or 'transient_error'
    else:
        resolved_state = 'UNAVAILABLE' if marker else 'TRANSIENT'
        resolved_reason = marker or 'transient_error'
    if ttl_seconds is None:
        # A verified request and a durable unavailability last a day; an
        # unexplained failure lasts minutes.
        ttl_seconds = 86400 if success or marker else 300
    return {'state': resolved_state, 'reason': resolved_reason,
            'observed_at': now, 'expires_at': now + ttl_seconds}


QUOTA_WINDOW_RECOVERABLE_REASONS = frozenset({'quota_exhausted'})
CREDIT_RECOVERABLE_REASONS = frozenset({NO_CREDITS})
INVALIDATION_REASONS = frozenset({'quota_recovered', 'config_changed'})


def _stamp_config(result: Mapping[str, Any], config_version: str | None) -> dict[str, Any]:
    stamped = dict(result)
    if config_version is not None:
        stamped['config_version'] = config_version
    return stamped


class AvailabilityCache:
    """Sanitized daily cache, keyed by public pairing + endpoint configuration.

    A global per-host minute limit bounds first-time catalog exploration. The
    callback receives public metadata and must use the host relay/executor; no
    keys or upstream response text enter this cache.
    """
    def __init__(self, path: Path | None = None):
        self.path = path
        self.entries: dict[str, Any] = {}
        self.next_probe = 0.
        self.lock = threading.RLock()
        if path:
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
                if isinstance(data, dict):
                    self.entries = {key: value for key, value in data.items()
                                    if isinstance(value, dict) and value.get("state") in {"AVAILABLE", "UNAVAILABLE", "TRANSIENT"}
                                    and all(type(value.get(field)) in (int, float) and math.isfinite(value[field])
                                            for field in ("observed_at", "expires_at"))}
            except (OSError, ValueError):
                pass

    @staticmethod
    def key(binding: Mapping[str, Any], connection: Mapping[str, Any]) -> str:
        identity = [binding.get(k) for k in ('binding_id', 'model_id', 'executor_id', 'native_endpoint')]
        identity += [connection.get(k) for k in ('connection_id', 'base_url', 'auth_method')]
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def _persist_locked(self) -> None:
        if self.path:
            from ..model_access.store import _write_atomic
            _write_atomic(json.dumps(self.entries, allow_nan=False).encode('utf-8'), self.path)

    def remember(self, binding: Mapping[str, Any], connection: Mapping[str, Any], result: Mapping[str, Any],
                 *, config_version: str | None = None) -> None:
        with self.lock:
            key = self.key(binding, connection)
            result = _stamp_config(result, config_version)
            previous = self.entries.get(key, {})
            if result.get("state") == "TRANSIENT":
                if previous.get("state") == "AVAILABLE":
                    result["verified_until"] = previous.get("expires_at", 0)
                elif previous.get("state") == "TRANSIENT":
                    result["verified_until"] = previous.get("verified_until", 0)
            self.entries[key] = result
            self._persist_locked()

    def check(self, binding: Mapping[str, Any], connection: Mapping[str, Any], *,
              probe: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
              allow_probe: bool = False, now: float | None = None,
              recent_success: float | None = None,
              recovered_at: float | None = None,
              credit_recovered_at: float | None = None,
              config_version: str | None = None,
              probe_gate: Callable[[], str | None] | None = None) -> dict[str, Any]:
        """Cached availability, probing an unverified binding when allowed.

        ``probe_gate`` is asked only at the moment a probe would be sent; a reason it
        returns (e.g. the upstream's quota is known to be spent) skips the probe
        without spending the one-per-minute probe slot or recording a failure (#1948).
        """
        now = time.time() if now is None else now
        with self.lock:
            cache_key = self.key(binding, connection)
            entry = self.entries.get(cache_key, {})
            invalidation_reason: str | None = None
            if entry and entry.get('state') in {'UNAVAILABLE', 'TRANSIENT'}:
                stored_cfg = entry.get('config_version')
                reason = entry.get('reason')
                observed = entry.get('observed_at', 0)
                if config_version is not None and stored_cfg is not None and stored_cfg != config_version:
                    invalidation_reason = 'config_changed'
                elif (recovered_at is not None and recovered_at > observed
                      and reason in QUOTA_WINDOW_RECOVERABLE_REASONS):
                    invalidation_reason = 'quota_recovered'
                elif (credit_recovered_at is not None and credit_recovered_at > observed
                      and reason in CREDIT_RECOVERABLE_REASONS):
                    invalidation_reason = 'quota_recovered'
                if invalidation_reason is not None:
                    self.entries.pop(cache_key, None)
                    self._persist_locked()
                    entry = {}
            # A more recent successful task supersedes an earlier rejection.
            if recent_success is not None and 0 <= now - recent_success < 86400 and recent_success > entry.get('observed_at', 0):
                entry = _stamp_config(observation(now=recent_success, success=True), config_version)
                self.remember(binding, connection, entry)
            if entry.get('observed_at', 0) > now:
                return {'state': 'UNKNOWN', 'reason': 'clock_discontinuity'}
            if entry.get('state') == 'TRANSIENT' and entry.get('verified_until', 0) > now and entry.get('expires_at', 0) <= now:
                return dict(entry, state='AVAILABLE', penalty=0., reason='recent_success', expires_at=entry['verified_until'])
            if entry.get('expires_at', 0) > now:
                if entry.get('state') == 'TRANSIENT' and entry.get('verified_until', 0) > now:
                    return dict(entry, state='AVAILABLE', penalty=.5)
                return dict(entry)
            owner_account = native_owner_account(binding, connection)
            if not allow_probe or owner_account or probe is None or now < self.next_probe:
                return {'state': 'UNKNOWN', 'reason': invalidation_reason or 'unverified'}
            held = probe_gate() if probe_gate is not None else None
            if held:
                return {'state': 'UNKNOWN', 'reason': 'probe_held:' + held}
            self.next_probe = now + 60
            try:
                value = probe(binding)
                if value.get('ok') is True:
                    result = observation(now=now, success=True)
                else:
                    result = probe_failure_observation(
                        now=now,
                        status_code=value.get('status_code'),
                        error=str(value.get('error', '')),
                    )
            except Exception:
                result = observation(now=now, error='transient')
            self.remember(binding, connection, result, config_version=config_version)
            return _stamp_config(result, config_version)
