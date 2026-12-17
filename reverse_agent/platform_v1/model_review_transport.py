"""Single-request tool-less review.

Two transports, one request shape and one set of answer checks:

- an API-key connection goes through an execution-scoped host relay lease, so the
  key never leaves the host;
- a keyless gateway on this machine (a loopback ``http`` base URL with
  ``auth_method: none``, such as Magpie) is called directly: there is no credential
  to lease, and its accounts stay inside the gateway.

This module accepts only prompt text and connection identity, never a workspace.
"""
import json
from urllib.parse import urlsplit
from urllib.request import Request
from urllib.error import HTTPError, URLError

from ..model_access.http_safe import urlopen_direct
from ..model_access.credential_relay import _normalize_model_id
from .run_store import TaskStoreError
from .task_runtime import ExecutorRuntimeError
from .benchmark_arm import remaining_arm_seconds

# One non-streaming request carries the whole frozen diff to a (often reasoning) model
# and waits for the full JSON verdict. 60 s timed out on every real review on
# 2026-11-17 (#1632); the durable heartbeat covers the call, so the bound only
# needs to stop a call that will never answer. Same as the default executor timeout.
TIMEOUT_SECONDS = 600
MAX_RESPONSE_BYTES = 512 * 1024
# The upstream answered that it will not serve this request on this binding. Sending the
# same request to it again cannot help; another binding may. 408, 409, 425 and 5xx stay
# transport errors and retry; a 429 is the account's own terminal rate-limit answer and
# keeps its typed class so quota holds get typed evidence. 400 and 403 can also be about
# the prompt, so the marker says only what was observed.
REFUSED_STATUSES = frozenset({400, 401, 402, 403, 404, 410, 413, 422})


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _review_timeout():
    remaining = remaining_arm_seconds()
    if remaining is None:
        return TIMEOUT_SECONDS
    if remaining <= 0:
        err = TaskStoreError("benchmark_arm_deadline_expired")
        err.pre_prompt = True
        raise err
    return min(TIMEOUT_SECONDS, remaining)


def keyless_gateway(resolution):
    """True for a keyless OpenCode connection whose base URL is plain http on this machine."""
    if (resolution.executor_id != "opencode" or resolution.auth_method != "none"
            or getattr(resolution, "relay_required", False)
            or getattr(resolution, "native_endpoint", "") != "/chat/completions"):
        return False
    base_url = getattr(resolution, "base_url", "")
    if not isinstance(base_url, str) or not base_url:
        return False
    try:
        parsed = urlsplit(base_url)
        port = parsed.port
    except ValueError:
        return False
    return (parsed.scheme == "http" and parsed.hostname in _LOOPBACK_HOSTS and port is not None
            and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment)


def validate_connection(resolution, lease_provider):
    if keyless_gateway(resolution):
        return
    if (resolution.executor_id != "opencode" or resolution.auth_method != "api_key"
            or not resolution.relay_required
            or getattr(resolution, "native_endpoint", "") != "/chat/completions"
            or not callable(lease_provider)):
        raise TaskStoreError("model_review_connection_unsupported")


def chat(lease, body):
    return _post(lease.relay_url, body, {"Authorization": "Bearer " + lease.lease_id})


def gateway_chat(base_url, body):
    """One request to a keyless loopback gateway; no credential is sent."""
    return _post(base_url, body, {})


def _post(base_url, body, headers):
    # Both destinations are loopback-only (relay URL and keyless gateway are
    # validated as such); never hand the diff or a lease token to a proxy.
    request = Request(base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={**headers, "Content-Type": "application/json"})
    with urlopen_direct(request, timeout=_review_timeout()) as response:
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise TaskStoreError("model_review_invalid_output")
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=unique)


def group_member_served(selected, served, groups):
    """A Magpie routing group answered from one of its members (Owner decision 2026-11-17).

    Magpie may echo the group id (equal to the selection, checked by the caller) or
    the member model that served. A member passes only when the selected group is
    declared and the member has that same declared identity; another group, an
    undeclared group or a different identity never passes.
    """
    from .model_router import model_identity
    from .routing_inputs import routing_group_id
    identity = model_identity(selected, groups)
    return bool(routing_group_id(selected) and identity and not routing_group_id(served)
                and model_identity(served, groups) == identity)


_KNOWN_FINISH_REASONS = frozenset({"length", "content_filter", "tool_calls", "function_call"})


def _usage_count(value):
    """Keep counters exact in the JSON integer range used by budget arithmetic."""
    return value if type(value) is int and 0 <= value <= (1 << 53) - 1 else None


def _usage_detail(details, key):
    return details.get(key) if isinstance(details, dict) else None


def _extract_usage(payload):
    """Read the raw counters from OpenAI-shaped ``usage``, without assuming a basis.

    Only a dict ``usage`` object is read. Every counter is a non-negative int or
    None: absent, non-dict, negative, boolean or non-numeric values stay unknown,
    so a malformed usage block can never fail the review or fabricate zero tokens.
    """
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return {"input_units": None, "output_units": None, "reasoning_units": None,
                "cache_read_units": None, "cache_write_units": None}
    prompt_details = usage.get("prompt_tokens_details")
    completion_details = usage.get("completion_tokens_details")
    return {
        "input_units": _usage_count(usage.get("prompt_tokens")),
        "output_units": _usage_count(usage.get("completion_tokens")),
        "reasoning_units": _usage_count(_usage_detail(completion_details, "reasoning_tokens")),
        "cache_read_units": _usage_count(_usage_detail(prompt_details, "cached_tokens")),
        "cache_write_units": _usage_count(_usage_detail(prompt_details, "cache_write_tokens")),
    }


def _additive_review_usage(payload, *, verified_openai_chat_usage):
    """Return a complete disjoint receipt, or no settlement counters at all."""
    unknown = _extract_usage({})
    if verified_openai_chat_usage is not True:
        return unknown

    raw = _extract_usage(payload)
    prompt, cached = raw["input_units"], raw["cache_read_units"]
    complete, reasoning = raw["output_units"], raw["reasoning_units"]
    usage = payload.get("usage") if isinstance(payload, dict) else None
    total = _usage_count(usage.get("total_tokens")) if isinstance(usage, dict) else None

    # PARTIAL is spendable in delegated token-only windows. An optional detail
    # may legitimately be absent, but it does not prove zero or a complete split.
    # A nonzero write may overlap other prompt counters; the allocation is unknown.
    if (None in (prompt, cached, complete, reasoning, total)
            or raw["cache_write_units"] != 0 or cached > prompt or reasoning > complete
            or prompt + complete != total):
        return unknown

    return {"input_units": prompt - cached, "output_units": complete - reasoning,
            "reasoning_units": reasoning, "cache_read_units": cached, "cache_write_units": 0}


def review(prompt, resolution, lease_provider, groups=None):
    lease = None
    prompt_dispatched = False
    try:
        validate_connection(resolution, lease_provider)
        _review_timeout()
        if keyless_gateway(resolution):
            # The binding's model id is the gateway's own id under the connection's provider prefix.
            prefix = resolution.provider_id + "/"
            model = (resolution.model_id[len(prefix):] if resolution.model_id.startswith(prefix)
                     else resolution.model_id)
            if not model or _normalize_model_id(resolution.provider_id, model) != resolution.model_id:
                raise TaskStoreError("review_not_independent")
            prompt_dispatched = True
            payload = gateway_chat(resolution.base_url, {"model": model, "stream": False, "max_tokens": 8192,
                "messages": [{"role": "user", "content": prompt}]})
        else:
            lease = lease_provider(resolution)
            lease.bind_execution_deadline(_review_timeout())
            prefix = "reverse-agent-relay/"
            if not lease.model_id.startswith(prefix):
                raise TaskStoreError("review_not_independent")
            model = lease.model_id[len(prefix):]
            if _normalize_model_id(resolution.provider_id, model) != resolution.model_id:
                raise TaskStoreError("review_not_independent")
            prompt_dispatched = True
            payload = chat(lease, {"model": model, "messages": [{"role": "user", "content": prompt}],
                "stream": False, "max_tokens": 8192})
        if not isinstance(payload, dict):
            raise TaskStoreError("model_review_invalid_output:payload_not_object")
        actual = payload.get("model")
        if not isinstance(actual, str) or not actual.strip():
            raise TaskStoreError("review_not_independent")
        served = _normalize_model_id(resolution.provider_id, actual)
        if served != resolution.model_id and not group_member_served(resolution.model_id, served, groups):
            raise TaskStoreError("review_not_independent")
        choices = payload.get("choices")
        if not isinstance(choices, list) or len(choices) != 1:
            raise TaskStoreError("model_review_invalid_output:choice_count")
        choice = choices[0]
        message = choice["message"]
        content = message.get("content") if isinstance(message, dict) else None
        if choice.get("finish_reason") != "stop":
            # Allowlisted: a provider value never reaches the persisted detail.
            raw = choice.get("finish_reason")
            reason = raw if raw in _KNOWN_FINISH_REASONS else "other"
            err = TaskStoreError("model_review_invalid_output:finish_reason_" + reason)
            if isinstance(content, str):
                err.raw_response = content
            raise err
        if (message.get("role") != "assistant"
                or message.get("tool_calls") or message.get("function_call")
                or payload.get("tool_calls") or payload.get("function_call")):
            err = TaskStoreError("model_review_invalid_output:not_plain_assistant_reply")
            if isinstance(content, str):
                err.raw_response = content
            raise err
        from .model_review import parse_response
        text = content
        try:
            parse_response(text)
        except TaskStoreError as exc:
            if isinstance(text, str):
                exc.raw_response = text
            raise
        request_id = payload.get("id")
        if not isinstance(request_id, str) or not request_id.strip():
            err = TaskStoreError("model_review_invalid_output:request_id_missing")
            if isinstance(text, str):
                err.raw_response = text
            raise err
        # A group's member echo is recorded as itself: the evidence names what served.
        return {"response": text, "actual_models": [served], "request_id": request_id,
                "usage": _additive_review_usage(
                    payload, verified_openai_chat_usage=getattr(lease, "verified_openai_chat_usage", False)
                ), "quota_observations": []}
    except (TaskStoreError, ExecutorRuntimeError) as exc:
        if not prompt_dispatched:
            exc.pre_prompt = True
        raise
    except TimeoutError as exc:
        err = TaskStoreError("timeout")
        if not prompt_dispatched:
            err.pre_prompt = True
        raise err from exc
    except HTTPError as exc:
        exc.close()
        if exc.code == 429:
            # The account terminal rate-limit answer: typed quota evidence,
            # never the provider body, URL or headers.
            err = TaskStoreError("api_error_429")
        elif exc.code in REFUSED_STATUSES:
            err = TaskStoreError(f"MODEL_UNAVAILABLE:review_http_{exc.code}")
        else:
            err = TaskStoreError("transport_error")
        if not prompt_dispatched:
            err.pre_prompt = True
        raise err from exc
    except URLError as exc:
        reason = "timeout" if isinstance(exc.reason, TimeoutError) else "transport_error"
        err = TaskStoreError(reason)
        if not prompt_dispatched:
            err.pre_prompt = True
        raise err from exc
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        if not prompt_dispatched:
            err = TaskStoreError("transport_error")
            err.pre_prompt = True
        else:
            err = TaskStoreError("model_review_invalid_output:payload_malformed")
        raise err from exc
    except Exception as exc:
        err = TaskStoreError("transport_error")
        if not prompt_dispatched:
            err.pre_prompt = True
        raise err from exc
    finally:
        if lease is not None:
            lease.release()
