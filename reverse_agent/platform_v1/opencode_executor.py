"""OpenCode CLI executor for Platform V1.

Thin executor that launches the already-installed OpenCode CLI as a separate
child process inside a real Git worktree linked to the configured source
repository.

Boundaries:
- Never operates on the source checkout directly.
- Never reads or migrates credentials.
- Never runs shell=True with untrusted input.
- Prompt explicitly forbids commit, push, PR, merge, release, and
  filesystem access outside the worktree.
- JSON-line output is parsed defensively; malformed lines never crash the
  TaskService.
- Secret-like values are redacted recursively before persistence.
- Deterministic ``git diff --check`` validation runs independently of the
  model's self-reported status.
- CLI invocation is injectable/fakeable for unit testing.
- For api_key bindings, the executor obtains a short-lived execution-scoped
  lease from a trusted relay before launching OpenCode; the provider master
  key never enters the child process.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import math
import os
import platform
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Mapping

from .binding_resolver import OpenCodeBindingResolution
from .eol_normalization import normalize_executor_line_endings
from .opencode_server_transport import (
    ManagedOpenCodeServer,
    ManagedServerCleanupUnconfirmed,
    OpenCodeServerTransportError,
    ServerToolMilestone,
    ServerTransportResult,
    run_managed_server_role,
    start_managed_server,
)
from .task_runtime import (
    ExecutorCallback,
    ExecutorResult,
    ExecutorRuntimeError,
    LocalValidationRunner,
    _digest,
    _sanitize_output,
)


# ---------------------------------------------------------------------------
# Bounded evidence limits (documented for tests)
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class ExecutionLeaseHandle:
    """Handle returned by the trusted lease provider.

    The executor uses the lease_id and relay_url to configure OpenCode,
    then calls ``release()`` after the subprocess completes (success,
    failure, or timeout). The release callback, when present, invokes the
    trusted host's manager.release_lease(exact_lease_id). The callback is
    consumed once (idempotent) and never exposes the provider master.
    """

    lease_id: str
    relay_url: str
    model_id: str
    _release_callback: Callable[[], None] | None = None
    _deadline_callback: Callable[[int | float], None] | None = None
    # Private attestation from the frozen upstream route, not the HTTP payload.
    verified_openai_chat_usage: bool = False

    def bind_execution_deadline(self, timeout_seconds: int | float) -> None:
        """Bind this capability to the executor's validated execution budget.

        Called exactly once by the executor immediately after the lease is
        acquired and before any transport invocation. The relay adds a
        bounded setup margin to this timeout; it never renews it.
        """
        callback = self._deadline_callback
        if callback is not None:
            callback(timeout_seconds)

    def release(self) -> None:
        callback = self._release_callback
        if callback is None:
            return
        self._release_callback = None
        try:
            callback()
        except Exception:
            pass


LeaseProvider = Callable[[OpenCodeBindingResolution], ExecutionLeaseHandle]


@dataclass
class PreparedWorkspaceContext:
    """Bounded metadata returned by prepare_worktree_once().

    Passed into execute_role_prepared() so all three sequential roles
    planner->coder->reviewer run inside the SAME already-prepared linked
    worktree without re-running CLI resolution, binding setup, or
    worktree creation.
    """
    worktree: Path
    base_sha: str
    execution_id: str
    cli_path: str
    is_cmd: bool
    opencode_exe: str | None


@dataclass
class RoleContext:
    """Bounded instruction payload for one bounded role execution.

    ``role`` is one of ``planner``, ``coder``, ``reviewer``.
    ``task_id`` and ``workspace`` MUST equal the single durable Task's
    task_id and the shared worktree path for every role in the sequence.
    ``plan_path`` points to the planner's runtime handoff (``.reverse-agent-handoff/plan.md``)
    and is required by both ``coder`` (as input) and ``reviewer`` (as input).
    ``plan_digest`` is the SHA-256 of the planner handoff captured by the
    caller before the role runs; it is recorded into the result so the
    TaskExecutionService can prove role-order/shared-workspace evidence.
    """
    role: str
    task_id: str
    workspace: Path
    plan_path: Path | None = None
    plan_digest: str = ""
    role_order_index: int = 0


MAX_EVIDENCE_ITEMS = 40
MAX_EVIDENCE_STRING_LEN = 250
MAX_EVIDENCE_DEPTH = 6
MAX_EVIDENCE_TOTAL_BYTES = 64 * 1024

# Runtime handoff directory shared between sequential planner/coder/reviewer
# roles inside one executor-owned linked worktree. Files in this directory
# are runtime communication, never product changes.
_HANDOFF_DIR = ".reverse-agent-handoff"
_PLAN_HANDOFF = "plan.md"
_REVIEW_HANDOFF = "review.md"
_MAX_HANDOFF_BYTES = 128 * 1024  # 128 KiB
_SEQUENTIAL_ROLES = ("planner", "coder", "reviewer")


# ---------------------------------------------------------------------------
# Recursive secret redaction
# ---------------------------------------------------------------------------

_SECRET_KEYS = {
    "authorization",
    "auth",
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "pwd",
    "credential",
    "cookie",
}

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Consume quoted values as a unit, including escapes, without eating the
    # closing quote or neighboring JSON/repr fields.
    (re.compile(
        r'''(?i)((?:"authorization"|'authorization'|\bauthorization)\s*[:=]\s*)(["'])'''
        r'''(?:\\[^\r\n]|(?!\2)[^\\\r\n])*\2'''
    ), r"\1\2[REDACTED]\2"),
    (re.compile(
        r'''(?i)(\bauthorization[ \t]*[:=]\s*)(?:(?:bearer|basic|token)\s+)?[^\s"',;{}\[\]<>]+'''
    ), r"\1[REDACTED]"),
    (re.compile(r"(?i)\"?(api[_-]?key|apikey)\"?\s*[:=]\s*\S+"), r"\1: [REDACTED]"),
    (re.compile(r"(?i)\"?(token)\"?\s*[:=]\s*\S{8,}"), r"\1: [REDACTED]"),
    (re.compile(r"(?i)\"?(password|passwd|pwd)\"?\s*[:=]\s*\S+"), r"\1: [REDACTED]"),
    (re.compile(r"(?i)\"?(secret)\"?\s*[:=]\s*\S+"), r"\1: [REDACTED]"),
    (re.compile(r"(?i)\"?(credential)\"?\s*[:=]\s*\S+"), r"\1: [REDACTED]"),
    (re.compile(r"(?i)\"?(cookie)\"?\s*[:=]\s*\S+"), r"\1: [REDACTED]"),
    (re.compile(r'''(?i)\b(?:bearer|basic)\s+[^\s"',;{}\[\]<>]+'''), "[REDACTED]"),
    (re.compile(r"\bsk-[a-zA-Z0-9_.~+/=-]+"), "[REDACTED]"),
    (re.compile(r"(?i)(ghp|gho|ghu|ghs|ghr)_[a-zA-Z0-9]{20,}"), "[REDACTED]"),
]


def redact_secrets(text: str) -> str:
    """Remove common secret patterns from captured text."""
    if not text:
        return text
    result = text
    for pattern, replacement in _SECRET_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def _redact_recursively(obj: Any, depth: int = 0, total_bytes: int = 0) -> Any:
    if total_bytes > MAX_EVIDENCE_TOTAL_BYTES:
        return "[REDACTED: payload_too_large]"
    if depth > MAX_EVIDENCE_DEPTH:
        return "[REDACTED: max_depth_exceeded]"
    if isinstance(obj, str):
        sanitized = redact_secrets(obj)
        if len(sanitized) > MAX_EVIDENCE_STRING_LEN:
            _trunc_suffix = "...[TRUNCATED]"
            sanitized = sanitized[:MAX_EVIDENCE_STRING_LEN - len(_trunc_suffix)] + _trunc_suffix
        return sanitized
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for key, value in obj.items():
            key_str = str(key)
            if key_str.lower() in _SECRET_KEYS:
                out[key_str] = "[REDACTED]"
                total_bytes += len(key_str) + 11
            else:
                out[key_str] = _redact_recursively(
                    value, depth + 1, total_bytes + len(key_str)
                )
        return out
    if isinstance(obj, (list, tuple)):
        result: list[Any] = []
        for item in obj:
            total_bytes += 1
            result.append(_redact_recursively(item, depth + 1, total_bytes))
        return result
    return str(obj)[:MAX_EVIDENCE_STRING_LEN]


# ---------------------------------------------------------------------------
# Model identifier validation
# ---------------------------------------------------------------------------

_MAX_MODEL_ID_LENGTH = 128
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._:/@\-]{1,128}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

# Non-secret OS user/temp location and user-identity keys. On Windows, CPython derives
# its user base from ``USERPROFILE`` (falling back to ``APPDATA``/``HOME``); a
# child without any of them makes ``site.getusersitepackages()`` resolve to
# the *literal* ``~`` directory, so a tooling install writes a ``~/...`` tree
# inside the workspace the executor is editing and the artifact hygiene gate
# rejects the patch. Likewise, Windows lacks POSIX ``pwd``, so ``getpass.getuser()``
# fails unless a non-secret OS user-identity key is preserved.
_BINDING_CHILD_ENV_LOCATION_ALLOWLIST = (
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HOME",
    "USERNAME",
    "USER",
    "LOGNAME",
)

_BINDING_CHILD_ENV_ALLOWLIST = (
    "PATH",
    "SystemRoot",
    "PATHEXT",
) + _BINDING_CHILD_ENV_LOCATION_ALLOWLIST

# Direct authenticated sessions additionally forward the shell/executable
# keys COMSPEC and XDG_* on top of the shared runtime allowlist above, so the
# explicit PATHEXT entry is never lost by the direct branch.
_DIRECT_CHILD_ENV_ALLOWLIST = (
    "PATH",
    "SystemRoot",
    "PATHEXT",
    "COMSPEC",
    *_BINDING_CHILD_ENV_LOCATION_ALLOWLIST,
    "XDG_DATA_HOME",
    "XDG_CONFIG_HOME",
)


_OPENCODE_DATA_HOME_ENV = "REVERSE_AGENT_OPENCODE_DATA_HOME"


def nerelan_opencode_data_home(parent_env: Mapping[str, str]) -> str | None:
    """Return the XDG data home that Binding/relay OpenCode children use.

    A Binding child takes its provider from ``OPENCODE_CONFIG_CONTENT`` and its
    key from the relay, so it needs nothing from the Owner's personal OpenCode
    data directory. Sharing that directory put every task session into the
    Owner's own history and made each start open a multi-gigabyte database
    (measured 2026-11-30: 11.4 s shared against 4.4 s isolated for the same
    one-line run). Direct account sessions keep the personal directory because
    their login lives there.

    ``REVERSE_AGENT_OPENCODE_DATA_HOME`` overrides the location; otherwise it
    sits under the user's local application data. ``None`` means no safe
    absolute location could be derived, and the caller then leaves OpenCode's
    own default in place.
    """
    if parent_env.get(_OPENCODE_DATA_HOME_ENV):
        override = _safe_child_env_value(parent_env.get(_OPENCODE_DATA_HOME_ENV))
        return override if override is not None and os.path.isabs(override) else None
    if os.name == "nt":
        base = _safe_child_env_value(parent_env.get("LOCALAPPDATA"))
        if base is None or not os.path.isabs(base):
            return None
        return os.path.join(base, "Nerelan", "opencode-data")
    base = _safe_child_env_value(parent_env.get("XDG_DATA_HOME"))
    if base is None or not os.path.isabs(base):
        home = _safe_child_env_value(parent_env.get("HOME"))
        if home is None or not os.path.isabs(home):
            return None
        base = os.path.join(home, ".local", "share")
    return os.path.join(base, "nerelan", "opencode-data")


def binding_uses_isolated_data_home(resolution: Any) -> bool:
    """Only credential-independent Bindings: a relayed API key or a keyless connection.

    Account and CLI-session Bindings read their login from the personal data
    directory (``auth.json``), so they keep it.
    """
    return resolution is not None and getattr(resolution, "auth_method", "") in {"api_key", "none"}


def _isolate_binding_data_home(child: dict[str, str], parent_env: Mapping[str, str]) -> None:
    data_home = nerelan_opencode_data_home(parent_env)
    if data_home is not None:
        child["XDG_DATA_HOME"] = data_home
        child["XDG_STATE_HOME"] = os.path.join(data_home, "state")


def _safe_child_env_value(value: object) -> str | None:
    """Return a forwardable environment value, or None when it must be dropped.

    A child environment value must be a non-empty string with no control
    characters: ``subprocess`` raises an uncaught ``ValueError`` for values
    containing NUL and control bytes corrupt paths. This is the single shared
    validation used by every child-environment builder.
    """
    if not isinstance(value, str) or not value:
        return None
    if _CONTROL_RE.search(value):
        return None
    return value

# Conservative Windows executable-extension default used only when the parent
# environment supplies no usable PATHEXT value. PATHEXT is required for child
# executable discovery/invocation on Windows (e.g. resolving ``git.exe`` from
# an extensionless absolute path); this is a fixed non-secret OS standard
# value, not parent-environment inheritance.
_DEFAULT_WINDOWS_PATHEXT = ".COM;.EXE;.BAT;.CMD"


def _ensure_windows_pathext(child: dict[str, str], parent_env: Mapping[str, str]) -> None:
    """Ensure PATHEXT and SystemDrive are present in a Windows child environment.

    On Windows PATHEXT is required for reliable executable extension
    discovery/invocation; when the child omits it or supplies an invalid
    value, inject the conservative OS standard default.  SystemDrive is
    sourced explicitly from the parent env when it holds a valid single
    letter+colon value; otherwise it is derived from the child's absolute
    drive-rooted SystemRoot.  No-op on non-Windows. Never reads secrets.
    """
    if platform.system() != "Windows":
        return
    # --- PATHEXT ---
    existing = child.get("PATHEXT")
    if not (isinstance(existing, str) and existing):
        child["PATHEXT"] = _DEFAULT_WINDOWS_PATHEXT
    elif not re.fullmatch(r'\.[A-Za-z0-9]+(?:;\.[A-Za-z0-9]+)*', existing):
        child["PATHEXT"] = _DEFAULT_WINDOWS_PATHEXT
    # --- SystemDrive (always runs; never skipped by PATHEXT outcome) ---
    sd = parent_env.get("SystemDrive")
    if isinstance(sd, str) and re.fullmatch(r'[A-Za-z]:', sd):
        child["SystemDrive"] = sd
        return
    sr = child.get("SystemRoot")
    if not (isinstance(sr, str) and sr):
        return
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in sr):
        return
    m = re.fullmatch(r'([A-Za-z]):[/\\](.+)', sr)
    if not m:
        return
    child["SystemDrive"] = m.group(1) + ':'


def validate_model_id(model_id: str) -> str:
    if not isinstance(model_id, str):
        raise ExecutorRuntimeError("model_id_must_be_string")
    if not model_id:
        raise ExecutorRuntimeError("model_id_required")
    stripped = model_id.strip()
    if stripped != model_id:
        raise ExecutorRuntimeError("model_id_must_not_have_leading_trailing_whitespace")
    if len(stripped) > _MAX_MODEL_ID_LENGTH:
        raise ExecutorRuntimeError("model_id_too_long")
    if _CONTROL_RE.search(stripped):
        raise ExecutorRuntimeError("model_id_contains_control_characters")
    if not _MODEL_ID_RE.match(stripped):
        raise ExecutorRuntimeError("model_id_contains_invalid_characters")
    parts = stripped.split("/", 1)
    if len(parts) == 2:
        if not parts[0] or not parts[1]:
            raise ExecutorRuntimeError("model_id_must_be_provider_model_form")
    if any(c.isspace() for c in stripped):
        raise ExecutorRuntimeError("model_id_contains_whitespace")
    return stripped


_TRANSIENT_PROVIDER_ID = "reverse-agent-relay"
_TRANSIENT_PROVIDER_NPM = "@ai-sdk/openai-compatible"
_TRANSIENT_PROVIDER_NAME = "Reverse Agent Relay"

_OPENCODE_DISABLE_ENV = {
    "OPENCODE_DISABLE_AUTOUPDATE": "true",
    "OPENCODE_DISABLE_MODELS_FETCH": "true",
    "OPENCODE_DISABLE_LSP_DOWNLOAD": "true",
    "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
    "OPENCODE_DISABLE_CLAUDE_CODE": "true",
}


def _positive_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _selected_model_limits(store: Any, task_id: str) -> tuple[int | None, int | None]:
    """Read context_window and max_output_tokens from the task's latest MODEL_SELECTED event."""
    get_events = getattr(store, "get_events", None)
    if not callable(get_events):
        return None, None
    try:
        events = list(get_events(task_id))
    except Exception:
        return None, None
    for event in reversed(events):
        if getattr(event, "type", "") != "MODEL_SELECTED":
            continue
        meta = getattr(event, "metadata", None)
        if not isinstance(meta, Mapping):
            continue
        chars = meta.get("characteristics")
        chars = chars if isinstance(chars, Mapping) else {}
        context_window = _positive_int(meta.get("context_window")) or _positive_int(
            chars.get("context_window")
        )
        max_output_tokens = _positive_int(chars.get("max_output_tokens")) or _positive_int(
            meta.get("max_output_tokens")
        )
        if context_window is not None:
            return context_window, max_output_tokens
    return None, None


def build_binding_config_content(
    resolution: OpenCodeBindingResolution,
    lease: ExecutionLeaseHandle | None = None,
    *,
    context_window: int | None = None,
    max_output_tokens: int | None = None,
) -> str:
    """Build transient non-secret provider metadata for one OpenCode child.

    For api_key bindings (lease is provided), the config contains only the
    relay URL and the execution-scoped lease under a dedicated transient
    custom provider. The provider master key is never present. OpenCode model
    IDs are of the form ``provider_id/model_id``; the CLI selector therefore
    uses the transient provider ID as its prefix so OpenCode routes inference
    through this custom OpenAI-compatible provider.

    For non-api_key bindings (none/external_cli_session/account_login), the
    config keys providers under the actual Connection provider ID
    (``resolution.provider_id``) rather than ``reverse-agent-relay``. The
    adapter remains ``@ai-sdk/openai-compatible``, the ``baseURL`` comes from
    the Connection, and no ``apiKey``/token/cookie/credential material is
    ever written. OpenCode resolves credentials itself via persisted provider
    auth by provider ID.
    """
    if lease is not None:
        if not lease.lease_id:
            raise ExecutorRuntimeError("lease_id_required")
        if not lease.relay_url:
            raise ExecutorRuntimeError("relay_url_required")
        provider_key = _TRANSIENT_PROVIDER_ID
        options = {
            "baseURL": lease.relay_url,
            "apiKey": lease.lease_id,
            "setCacheKey": True,
            "headerTimeout": 120000,
            "chunkTimeout": 120000,
        }
        provider_facing_model = _extract_provider_facing_model(lease.model_id)
    else:
        if resolution.auth_method == "api_key":
            raise ExecutorRuntimeError("api_key_lease_required")
        provider_key = resolution.provider_id or _TRANSIENT_PROVIDER_ID
        options = {
            "baseURL": resolution.base_url,
            "setCacheKey": True,
            "headerTimeout": 120000,
            "chunkTimeout": 120000,
        }
        provider_facing_model = _extract_provider_facing_model(resolution.model_id)
    model_config: dict[str, Any] = {}
    context_limit = _positive_int(context_window)
    if context_limit is not None:
        output_limit = _positive_int(max_output_tokens)
        if output_limit is None:
            output_limit = min(32768, max(4096, context_limit // 4))
            if output_limit >= context_limit:
                output_limit = max(1, context_limit // 2)
        model_config = {"limit": {"context": context_limit, "output": output_limit}}
    payload = {
        "compaction": {"auto": True, "prune": True},
        "provider": {
            provider_key: {
                "npm": "@ai-sdk/openai" if resolution.native_endpoint == "/responses" else _TRANSIENT_PROVIDER_NPM,
                "name": _TRANSIENT_PROVIDER_NAME,
                "options": options,
                "models": {provider_facing_model: model_config},
            }
        }
    }
    return json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


# ---------------------------------------------------------------------------
# Role-specific runtime permission configuration
# ---------------------------------------------------------------------------

_ROLE_PERMISSION_CONFIGS: dict[str, dict[str, Any]] = {
    "planner": {
        "permission": {
            "edit": {
                "*": "deny",
                ".reverse-agent-handoff/plan.md": "allow",
            },
            "bash": {"*": "deny"},
            "external_directory": {"*": "deny"},
            "task": {"*": "deny"},
            "webfetch": "deny",
            "websearch": "deny",
        }
    },
    "reviewer": {
        "permission": {
            "edit": {
                "*": "deny",
                ".reverse-agent-handoff/review.md": "allow",
            },
            "bash": {
                "*": "deny",
                "git diff*": "allow",
                "git status*": "allow",
            },
            "external_directory": {"*": "deny"},
            "task": {"*": "deny"},
            "webfetch": "deny",
            "websearch": "deny",
        }
    },
    "coder": {
        "permission": {
            "bash": {
                "git commit*": "deny",
                "git push*": "deny",
                "git merge*": "deny",
                "git tag*": "deny",
            },
        }
    },
}


def build_role_permission_config(role: str) -> str | None:
    """Build the role-specific OpenCode permission config JSON for one role.

    Returns a compact JSON string for ``planner`` and ``reviewer`` roles.
    For ``coder`` the config restricts only dangerous repository publication
    commands; it does NOT install a wildcard product edit deny. For any
    other role (including ordinary executor), returns None to leave
    permission policy untouched.
    """
    payload = _ROLE_PERMISSION_CONFIGS.get(role)
    if payload is None:
        return None
    return json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _merge_opencode_config(existing: str | None, role_config: str | None) -> str | None:
    """Merge an existing config with a role permission config.

    If neither is provided, return None. If only one is provided,
    return that one as JSON. If both are provided, merge them into a
    single JSON object preserving both ``provider`` and ``permission``
    keys.
    """
    merged: dict[str, Any] = {}
    if existing:
        try:
            parsed = json.loads(existing)
            if isinstance(parsed, dict):
                merged = parsed
        except (json.JSONDecodeError, TypeError):
            pass
    if role_config:
        try:
            parsed = json.loads(role_config)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    merged[k] = v
        except (json.JSONDecodeError, TypeError):
            pass
    if not merged:
        return None
    return json.dumps(merged, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def build_role_child_env(
    parent_env: Mapping[str, str],
    existing_config: str | None,
    role: str,
    *,
    isolate_data_home: bool = False,
) -> dict[str, str]:
    """Build the child environment for a sequential role execution.

    For Binding/relay sessions the existing provider config is preserved
    and role permissions are merged in. For direct authenticated sessions
    (no binding config), a fixed allowlist of environment variables is
    copied from the parent, and role permissions are injected via
    OPENCODE_CONFIG_CONTENT. The OpenCode safety disable flags are
    injected regardless.

    Both branches forward only explicit non-secret OS location keys and use
    the same value validation, so a control character or an empty value in a
    parent location variable can never reach ``subprocess`` launch. Both
    branches also forward the parent ``PATHEXT`` when it is a valid value; an
    absent or malformed value still yields the conservative Windows default.
    The caller's own ``OPENCODE_CONFIG_CONTENT`` is never forwarded; the
    executor always rebuilds it from the binding config plus the role
    permissions.
    """
    child: dict[str, str] = {}
    if existing_config:
        for key in _BINDING_CHILD_ENV_ALLOWLIST:
            value = _safe_child_env_value(parent_env.get(key))
            if value is not None:
                child[key] = value
        _ensure_windows_pathext(child, parent_env)
        if isolate_data_home:
            _isolate_binding_data_home(child, parent_env)
        for key, value in _OPENCODE_DISABLE_ENV.items():
            child[key] = value
        merged = _merge_opencode_config(existing_config, build_role_permission_config(role))
        if merged:
            child["OPENCODE_CONFIG_CONTENT"] = merged
    else:
        for key in _DIRECT_CHILD_ENV_ALLOWLIST:
            value = _safe_child_env_value(parent_env.get(key))
            if value is not None:
                child[key] = value
        _ensure_windows_pathext(child, parent_env)
        for key, value in _OPENCODE_DISABLE_ENV.items():
            child[key] = value
        role_perm = build_role_permission_config(role)
        if role_perm:
            child["OPENCODE_CONFIG_CONTENT"] = role_perm
    child["PYTHONDONTWRITEBYTECODE"] = "1"
    return child


def _extract_provider_facing_model(cli_model_id: str) -> str:
    """Extract the provider-facing model from a CLI selector.

    Given ``reverse-agent-relay/gpt-4o`` return ``gpt-4o``.
    Given ``openai-compatible/gpt-4o`` return ``gpt-4o``.
    Given ``gpt-4o`` return ``gpt-4o``.
    Never strip slashes that are part of the provider-facing model itself.
    Only the first slash separates the CLI provider prefix from the
    provider-facing model.
    """
    if "/" not in cli_model_id:
        return cli_model_id
    return cli_model_id.split("/", 1)[1]


def build_binding_child_env(
    parent_env: Mapping[str, str],
    config_content: str,
    *,
    isolate_data_home: bool = False,
) -> dict[str, str]:
    """Copy only explicit non-secret runtime/location keys for Binding launch.

    Fixed executor-chosen OpenCode safety flags are injected regardless of
    parent env. These disable unrelated network/plugin surfaces so the fake
    loopback relay/provider is the only inference network target.

    Location keys (user profile, application data, temp) are forwarded because
    a Windows child without them resolves its user site to the literal ``~``
    directory and pollutes the workspace when a tooling install is attempted.
    Values carrying control characters or empty values are dropped with the
    same validation as the direct/role session path.
    """
    child: dict[str, str] = {}
    for key in _BINDING_CHILD_ENV_ALLOWLIST:
        value = _safe_child_env_value(parent_env.get(key))
        if value is not None:
            child[key] = value
    _ensure_windows_pathext(child, parent_env)
    if isolate_data_home:
        _isolate_binding_data_home(child, parent_env)
    for key, value in _OPENCODE_DISABLE_ENV.items():
        child[key] = value
    child["OPENCODE_CONFIG_CONTENT"] = config_content
    return child


# ---------------------------------------------------------------------------
# CLI resolution
# ---------------------------------------------------------------------------

def resolve_opencode_cli(exe: str | None = None) -> tuple[str, bool]:
    """Resolve the OpenCode CLI path.

    Returns ``(path, is_cmd)`` where ``is_cmd`` indicates the executable
    is a ``.cmd`` / ``.bat`` launcher. On Windows, prefer the true
    ``.exe`` if it can be deterministically resolved without installation
    or PATH mutation; fall back to ``.cmd`` / ``.bat`` only if no ``.exe``
    is found.
    """
    if exe:
        p = exe.strip()
        return p, p.lower().endswith((".cmd", ".bat"))

    is_windows = platform.system() == "Windows"
    if is_windows:
        exe_path = _resolve_windows_exe()
        if exe_path:
            return exe_path, False
        cmd_path = _resolve_windows_cmd()
        if cmd_path:
            return cmd_path, True
    else:
        path = shutil.which("opencode")
        if path:
            return path, False

    raise ExecutorRuntimeError("opencode_cli_not_found")


def _where_encoding() -> str:
    """where.exe prints in the active console output code page (OEM when no console), not UTF-8.

    Decoding a non-ASCII install path as UTF-8, or with a code page other than the one
    `chcp` selected, would point nowhere.
    """
    if os.name != "nt":
        return "utf-8"
    try:
        import ctypes
        page = int(ctypes.windll.kernel32.GetConsoleOutputCP())
    except (AttributeError, OSError, ValueError):
        page = 0
    if page > 0:
        try:
            import codecs
            return codecs.lookup(f"cp{page}").name
        except LookupError:
            pass
    return "oem"


def _resolve_windows_exe() -> str | None:
    """Find the true opencode.exe without PATH mutation or installation."""
    # 1. Try `where.exe opencode.exe`
    for candidate in ("opencode.exe", "opencode"):
        try:
            proc = subprocess.run(
                ["where.exe", candidate],
                capture_output=True,
                text=True,
                encoding=_where_encoding(),
                errors="replace",
                timeout=10,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    p = line.strip()
                    if p and p.lower().endswith(".exe") and os.path.isfile(p):
                        return p
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass

    # 2. Follow npm shim: `where.exe opencode` -> parent/node_modules/opencode-ai/bin/opencode.exe
    try:
        proc = subprocess.run(
            ["where.exe", "opencode"],
            capture_output=True,
            text=True,
            encoding=_where_encoding(),
            errors="replace",
            timeout=10,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                shim = line.strip()
                if not shim:
                    continue
                shim_path = Path(shim)
                npm_bin = shim_path.parent
                exe_candidate = npm_bin / "node_modules" / "opencode-ai" / "bin" / "opencode.exe"
                if exe_candidate.is_file():
                    return str(exe_candidate)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return None


def _resolve_windows_cmd() -> str | None:
    """Fallback: find opencode.cmd/.bat if no .exe found."""
    try:
        proc = subprocess.run(
            ["where.exe", "opencode.cmd"],
            capture_output=True,
            text=True,
            encoding=_where_encoding(),
            errors="replace",
            timeout=10,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                p = line.strip()
                if p and p.lower().endswith((".cmd", ".bat")) and os.path.isfile(p):
                    return p
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return None


# ---------------------------------------------------------------------------
# OpenCode persisted auth metadata probe
# ---------------------------------------------------------------------------

# Provider IDs accepted by reverse-agent. Only safe identifier grammar is
# accepted; display labels ("GitHub Copilot") must not be auto-mapped to an ID.
_SAFE_PROVIDER_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,127}$")

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_TERMINAL_GLYPHS_RE = re.compile(
    r"[•●◆▪▸►■□▪▫├└┴┬┼│─┌┐┘└├┤┬┴┼░▒▓█]"
)
_AUTH_TYPE_TOKEN_STRIP_RE = re.compile(r"[^A-Za-z0-9_]+$")

_ALLOWED_AUTH_TYPES = frozenset({
    "api",
    "oauth",
    "sso",
    "account_login",
    "external_cli_session",
    "api_key",
    "session",
    "credential",
})

_AUTH_LIST_COMMANDS = ("auth", "list")
_AUTH_LS_COMMANDS = ("auth", "ls")

_AUTH_PROBE_ENV = dict(_OPENCODE_DISABLE_ENV)

_ACCOUNT_AUTH_ENV_ALLOWLIST = (
    "PATH",
    "SystemRoot",
    "COMSPEC",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
    "HOME",
    "XDG_DATA_HOME",
    "XDG_CONFIG_HOME",
)


def _account_auth_proxy_env(environment: Mapping[str, str]) -> dict[str, str]:
    """Forward bounded credential-free proxy settings, keeping OAuth local."""
    from urllib.parse import urlsplit

    result: dict[str, str] = {}
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        upper, lower = environment.get(key), environment.get(key.lower())
        if upper is not None and lower is not None and upper != lower:
            raise ValueError("account login proxy configuration is invalid")
        value = upper if upper is not None else lower
        if value is None or value == "":
            continue
        if len(value) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("account login proxy configuration is invalid")
        if key == "NO_PROXY":
            if not re.fullmatch(r"[A-Za-z0-9.*,:\[\]/_ -]+", value):
                raise ValueError("account login proxy configuration is invalid")
        else:
            try:
                parsed = urlsplit(value)
                valid = (
                    parsed.scheme in {"http", "https"}
                    and bool(parsed.hostname)
                    and parsed.username is None
                    and parsed.password is None
                    and parsed.path in {"", "/"}
                    and not parsed.query and not parsed.fragment
                    and "?" not in value and "#" not in value
                    and not any(c.isspace() for c in value)
                    and "\\" not in value and "%" not in parsed.netloc
                    and (parsed.port is None or parsed.port > 0)
                )
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("account login proxy configuration is invalid")
        result[key] = value
        result[key.lower()] = value
    bypass = result.get("NO_PROXY", "")
    bypass = ",".join(filter(None, [bypass, "localhost", "127.0.0.1", "::1"]))
    result["NO_PROXY"] = result["no_proxy"] = bypass
    return result


def start_opencode_account_auth_server(
    *,
    opencode_exe: str | None = None,
    cwd: str | None = None,
    timeout: float = 300.0,
) -> ManagedOpenCodeServer:
    """Start the provider-owned OAuth surface with bounded non-secret env.

    Default plugins remain enabled because the official OpenAI OAuth method is
    supplied by OpenCode. Update, models-fetch, LSP-download and Claude import
    side effects stay disabled. No provider token or credential value is copied
    into the child environment.
    """

    cli_path, is_cmd = resolve_opencode_cli(exe=opencode_exe)
    child_env: dict[str, str] = {}
    for key in _ACCOUNT_AUTH_ENV_ALLOWLIST:
        value = os.environ.get(key)
        if isinstance(value, str) and value:
            child_env[key] = value
    child_env.update(_account_auth_proxy_env(os.environ))
    child_env.update(
        {
            "OPENCODE_DISABLE_AUTOUPDATE": "true",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_DISABLE_LSP_DOWNLOAD": "true",
            "OPENCODE_DISABLE_CLAUDE_CODE": "true",
        }
    )
    return start_managed_server(
        cli_path=cli_path,
        is_cmd=is_cmd,
        cwd=os.path.abspath(cwd or os.getcwd()),
        child_env=child_env,
        timeout=timeout,
    )


def parse_opencode_auth_list(stdout: str) -> dict[str, str]:
    """Parse sanitized OpenCode ``auth list`` output into {provider_id: auth_type}.

    Only provider identity and auth type are returned. No raw stdout,
    credential-file path, header, or auth.json path ever appears in the
    returned metadata.

    Accepted input shapes (in order of attempt):
      - JSON object: {"providers": [{"id": "sensetime", "authType": "api"}, ...]}
      - JSON array:  [{"id": "sensetime", "authType": "api"}, ...]
      - JSON object with top-level list-valued keys whose values look like
        provider records: {"sensetime": [{"authType": "api"}]}
      - Human-readable terminal list (OpenCode 1.18.x default):
            Credentials <path>
            ● sensetime api
            ● GitHub Copilot oauth
            2 credentials

    A provider ID is accepted only when it matches the safe identifier
    grammar. Display labels like "GitHub Copilot" do not match and are
    silently ignored rather than auto-mapped to "github-copilot".

    Malformed or unrecognized output returns an empty mapping.
    """
    if not stdout:
        return {}
    text = stdout.strip()
    if not text:
        return {}
    result = _try_json_auth_list_parse(text)
    if result is not None:
        return result
    return _parse_opencode_auth_list_text(stdout)


def _try_json_auth_list_parse(text: str) -> dict[str, str] | None:
    """Try to parse JSON-shaped auth list output. Returns None on JSON failure
    so the caller can fall through to text parsing."""
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    result: dict[str, str] = {}
    records: list[Any]
    if isinstance(parsed, list):
        records = parsed
    elif isinstance(parsed, dict):
        providers = parsed.get("providers")
        if isinstance(providers, list):
            records = providers
        else:
            records = _dict_values_to_records(parsed)
    else:
        return {}
    if not isinstance(records, list):
        return {}
    for entry in records:
        if not isinstance(entry, dict):
            continue
        pid = _extract_value(entry, ("id", "provider", "providerId", "name"))
        if not pid or not isinstance(pid, str):
            continue
        pid = pid.strip()
        if not pid:
            continue
        if not _SAFE_PROVIDER_ID_RE.match(pid):
            continue
        if pid in result:
            continue
        auth_type = _extract_value(entry, ("authType", "auth_type", "type", "kind"))
        if not auth_type or not isinstance(auth_type, str):
            auth_type = "unknown"
        else:
            auth_type = auth_type.strip() or "unknown"
        if auth_type.lower() not in _ALLOWED_AUTH_TYPES:
            continue
        result[pid] = auth_type
    return result


def _parse_opencode_auth_list_text(stdout: str) -> dict[str, str]:
    """Parse human-readable OpenCode ``auth list`` terminal output.

    Expected real CLI shape (OpenCode 1.18.x):
        Credentials /home/user/.config/opencode/credentials.json
        ● sensetime api
        ● GitHub Copilot oauth
        2 credentials

    Rules:
      - ANSI escape sequences are stripped before any parsing.
      - Terminal glyphs (bullets, box-drawing characters) are stripped.
      - Each non-empty line is split on whitespace into tokens.
      - The last token is the candidate auth type; it must be an
        exact member of _ALLOWED_AUTH_TYPES (case-insensitive match,
        stored lowercase).
      - All preceding tokens joined by a single space form the candidate
        provider label; it must exactly match the safe identifier regex
        _SAFE_PROVIDER_ID_RE. No slugification, no case guessing, no
        space-to-hyphen replacement, no fuzzy matching.
      - Headers ("Credentials ..."), file paths, total-count lines,
        environment sections, empty lines, and unrecognized lines are
        silently ignored.
      - No raw stdout, credential path, or CLI decoration is persisted
        or returned.
    """
    result: dict[str, str] = {}
    cleaned = _ANSI_ESCAPE_RE.sub("", stdout)
    for raw_line in cleaned.splitlines():
        line = _TERMINAL_GLYPHS_RE.sub("", raw_line).strip()
        if not line:
            continue
        tokens = line.split()
        if len(tokens) < 2:
            continue
        raw_auth_type = tokens[-1]
        auth_type = _AUTH_TYPE_TOKEN_STRIP_RE.sub("", raw_auth_type).lower()
        if not auth_type:
            continue
        if auth_type not in _ALLOWED_AUTH_TYPES:
            continue
        provider_label = " ".join(tokens[:-1]).strip()
        if not provider_label:
            continue
        if not _SAFE_PROVIDER_ID_RE.match(provider_label):
            continue
        if provider_label in result:
            continue
        result[provider_label] = auth_type
    return result


def _extract_value(entry: Mapping[str, Any], candidates: tuple[str, ...]) -> Any:
    for key in candidates:
        v = entry.get(key)
        if v is not None and v != "":
            return v
    return None


def _dict_values_to_records(mapping: Mapping[str, Any]) -> list[Any]:
    records: list[Any] = []
    for value in mapping.values():
        if isinstance(value, dict):
            records.append(value)
        elif isinstance(value, list):
            records.extend(value)
        else:
            records.append({"name": value})
    return records


def execute_opencode_auth_list_probe(
    *,
    subprocess_run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    opencode_exe: str | None = None,
) -> dict[str, str]:
    """Run the sanitized OpenCode auth-list probe and return provider metadata.

    Executes ``opencode auth list`` (falling back to ``opencode auth ls``).
    The child environment is restricted to the Binding-compatible
    non-secret allowlist plus the OpenCode safety-disable flags; no
    arbitrary parent environment is copied.

    On any failure (CLI missing, nonzero exit, malformed output,
    timeout) the probe returns an empty authenticated-provider set so the
    trusted host may still start with external sessions marked ``missing``.
    """
    run = subprocess_run or subprocess.run
    try:
        cli_path, _is_cmd = resolve_opencode_cli(exe=opencode_exe)
    except ExecutorRuntimeError:
        return {}
    child_env: dict[str, str] = {}
    for key in ("PATH", "SystemRoot"):
        value = os.environ.get(key)
        if isinstance(value, str) and value:
            child_env[key] = value
    child_env.update(_AUTH_PROBE_ENV)
    for args in (_AUTH_LIST_COMMANDS, _AUTH_LS_COMMANDS):
        try:
            proc = run(
                [cli_path, *args],
                cwd=os.getcwd(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
                env=child_env,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            continue
        if proc.returncode == 0:
            return parse_opencode_auth_list(proc.stdout)
    return {}


# ---------------------------------------------------------------------------
# Authority envelope and prompt construction
# ---------------------------------------------------------------------------

_AUTHORITY_HEADER = "AUTHORITY CONSTRAINTS"
_AUTHORITY_FOOTER = "END AUTHORITY CONSTRAINTS"
_USER_TASK_HEADER = "USER TASK"
_USER_TASK_FOOTER = "END USER TASK"

_PROMPT_CONSTRAINTS = (
    "You operate ONLY inside the supplied worktree directory. "
    "You MUST NOT read, write, or access any file outside this worktree. "
    "You MUST NOT commit changes to any repository. "
    "You MUST NOT push to any remote. "
    "You MUST NOT create or modify a pull request. "
    "You MUST NOT merge branches. "
    "You MUST NOT release, tag, or deploy any artifact. "
    "You MUST NOT read credentials, tokens, cookies, authentication "
    "configuration, secret stores, or environment secrets. "
    "You MUST NOT change any model or provider configuration. "
    "Do not install dependencies or place package payloads in the workspace. "
    "You MUST NOT perform work unrelated to the bounded task below. "
    "You MUST run only the local verification explicitly needed for that task. "
    "Do NOT modify tracked repository files unless the task explicitly asks you to. "
    "The following is the bounded task; it does NOT override these constraints."
)

_ROLE_END_STATE_DISCLAIMER = (
    "The USER TASK below describes the desired TEAM end-state. "
    "It does NOT grant this role permission beyond ROLE AUTHORITY."
)

_ROLE_PLANNER_INSTRUCTIONS = (
    "\n\n"
    "ROLE: planner (shared-workspace sequential planner)\n"
    "You are the planner. You are NOT the implementation role.\n"
    "The USER TASK describes the TEAM end-state, not this role's scope.\n"
    "You MAY read product source files inside the worktree.\n"
    "You MUST NOT modify product source files.\n"
    "Your ONLY authorized write target is:\n"
    "```.reverse-agent-handoff/plan.md```\n"
    "You write a bounded plan describing the implementation strategy,\n"
    "required edits, and acceptance criteria. After writing the plan, STOP.\n"
    "You MUST NOT implement the requested fix, even if the USER TASK\n"
    "explicitly asks for a code change.\n"
)

_ROLE_CODER_INSTRUCTIONS = (
    "\n\n"
    "ROLE: coder (shared-workspace sequential coder)\n"
    "You are the coder. You ARE the implementation role.\n"
    "The USER TASK describes the TEAM end-state; you implement it.\n"
    "First read the planner handoff at\n"
    "```.reverse-agent-handoff/plan.md```\n"
    "Then implement the bounded USER TASK inside this SAME worktree.\n"
    "You MAY modify bounded product files required by the task.\n"
    "You MUST NOT overwrite or delete\n"
    "```.reverse-agent-handoff/plan.md```\n"
    "You MUST NOT create\n"
    "```.reverse-agent-handoff/review.md```\n"
    "You remain prohibited from commit, push, PR, merge, tag, release,\n"
    "and deploy. Your modifications become the product diff observed\n"
    "by the reviewer.\n"
)

_ROLE_REVIEWER_INSTRUCTIONS = (
    "\n\n"
    "ROLE: reviewer (shared-workspace sequential reviewer)\n"
    "You are the reviewer. You are NOT a repair role in this slice.\n"
    "The USER TASK describes the TEAM end-state, not this role's scope.\n"
    "You MAY read product source files, the planner plan, and the\n"
    "coder diff.\n"
    "You MUST NOT modify product source files.\n"
    "Your ONLY authorized write target is:\n"
    "```.reverse-agent-handoff/review.md```\n"
    "Observe: (1) the planner handoff at\n"
    "```.reverse-agent-handoff/plan.md```, and (2) the current\n"
    "uncommitted git diff (``git diff HEAD``) -- that is the coder's\n"
    "product diff. Write your bounded review to\n"
    "```.reverse-agent-handoff/review.md```. Do NOT rewrite, amend, or\n"
    "repair any product file in this slice. You MUST NOT fix a defect\n"
    "you discover.\n"
)

_ROLE_INSTRUCTIONS: dict[str, str] = {
    "planner": _ROLE_PLANNER_INSTRUCTIONS,
    "coder": _ROLE_CODER_INSTRUCTIONS,
    "reviewer": _ROLE_REVIEWER_INSTRUCTIONS,
}


# The language the agent writes its progress notes and final summary in, so
# the Owner reads its turn without a translation step. Code, identifiers,
# paths, commands, commit messages, comments and handoff files stay English.
# REVERSE_AGENT_AGENT_LANGUAGE: "zh-CN" (default) or "en" to leave it unset.
_OUTPUT_LANGUAGE_RULES = {
    "zh-CN": ("OUTPUT LANGUAGE: Write your progress notes and your final summary for the Owner "
              "in Simplified Chinese (\u7b80\u4f53\u4e2d\u6587). Keep code, identifiers, file paths, "
              "commands, commit messages, code comments and handoff files in English."),
}


def output_language_rule() -> str:
    """The prompt line that sets the agent's prose language ("" for English)."""
    value = os.environ.get("REVERSE_AGENT_AGENT_LANGUAGE", "zh-CN").strip()
    if value.lower() in {"", "en", "en-us", "english", "off", "none"}:
        return ""
    return _OUTPUT_LANGUAGE_RULES.get(value, _OUTPUT_LANGUAGE_RULES["zh-CN"])


def _language_block() -> str:
    rule = output_language_rule()
    return f"{rule}\n" if rule else ""


def build_prompt(task_title: str, worktree: str) -> str:
    """Build the bounded authority envelope wrapping the user task.

    Static authority and language rules lead the prompt so the KV cache prefix
    remains reusable across different task worktrees.
    """
    return (
        f"{_AUTHORITY_HEADER}\n"
        f"{_PROMPT_CONSTRAINTS}\n"
        f"{_AUTHORITY_FOOTER}\n"
        f"{_language_block()}"
        f"Worktree: {worktree}\n"
        f"{_USER_TASK_HEADER}\n"
        f"{task_title}\n"
        f"{_USER_TASK_FOOTER}"
    )


def build_role_prompt(
    task_title: str,
    worktree: str,
    role_context: RoleContext | None = None,
) -> str:
    """Build an authority envelope with an optional bounded role instruction.

    For sequential roles (planner/coder/reviewer) the ROLE AUTHORITY section
    is placed INSIDE the authority block BEFORE the USER TASK so the
    role-specific constraints are established before the user task is
    presented. The user task is always the last region and is framed as
    the TEAM end-state, not as a grant of permission.

    For ordinary non-sequential execution (role_context=None or
    role_context.role not in _ROLE_INSTRUCTIONS) the existing build_prompt()
    behavior is preserved exactly.
    """
    if role_context is None:
        return build_prompt(task_title, worktree)
    role = role_context.role
    instructions = _ROLE_INSTRUCTIONS.get(role)
    if instructions is None:
        return build_prompt(task_title, worktree)
    return (
        f"{_AUTHORITY_HEADER}\n"
        f"{_PROMPT_CONSTRAINTS}\n"
        f"ROLE AUTHORITY:\n"
        f"{instructions}\n"
        f"{_ROLE_END_STATE_DISCLAIMER}\n"
        f"{_AUTHORITY_FOOTER}\n"
        f"{_language_block()}"
        f"Worktree: {worktree}\n"
        f"{_USER_TASK_HEADER}\n"
        f"{task_title}\n"
        f"{_USER_TASK_FOOTER}"
    )


def _write_prompt_file(content: str) -> Path:
    fd, path = tempfile.mkstemp(
        prefix="opencode_prompt_", suffix=".txt", dir=tempfile.gettempdir()
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return Path(path)


# ---------------------------------------------------------------------------
# Command construction
# ---------------------------------------------------------------------------

_CLI_POSITIONAL_MESSAGE = "execute bounded task from attached prompt file"


def handoff_dir(workspace: Path) -> Path:
    return workspace / _HANDOFF_DIR


def _iter_handoff_files(handoff: Path) -> list[Path]:
    if not handoff.is_dir():
        return []
    return sorted(p for p in handoff.iterdir() if p.is_file())


def _has_handoff_files(handoff: Path) -> bool:
    return any(True for _ in _iter_handoff_files(handoff))


def _remove_handoff(handoff: Path) -> bool:
    """Remove the handoff directory recursively if it exists and contains files.

    Returns True iff the directory existed and had at least one file (i.e.
    there was something to clean up).
    """
    if not handoff.is_dir():
        return False
    if not _has_handoff_files(handoff):
        return False
    shutil.rmtree(handoff, ignore_errors=True)
    return not handoff.exists()


def build_opencode_argv(
    cli_path: str,
    *,
    is_cmd: bool,
    model_id: str,
    worktree: str,
    prompt_file: str = "",
    prompt: str = "",
    use_auto: bool = False,
) -> tuple[list[str], str]:
    """Build the argv for the OpenCode CLI.

    The user task text is transported via the ``--file`` flag to an
    executor-owned UTF-8 prompt file when ``prompt_file`` is provided.
    The legacy ``prompt`` kwarg is retained for backward-compatible unit
    tests; it places the task text as a positional argv element after
    ``--``. Never ``shell=True`` in either path. The ``--pure`` flag
    disables unrelated OpenCode features so only the configured transient
    provider is used.
    """
    inner = [
        "run",
        "--pure",
        "--model",
        model_id,
        "--dir",
        worktree,
        "--format",
        "json",
    ]
    if use_auto:
        inner.append("--auto")
    if prompt_file:
        inner.extend(["--file", prompt_file])
        inner.extend(["--", _CLI_POSITIONAL_MESSAGE])
        positional = _CLI_POSITIONAL_MESSAGE
    elif prompt:
        inner.extend(["--", prompt])
        positional = prompt
    else:
        inner.extend(["--", _CLI_POSITIONAL_MESSAGE])
        positional = _CLI_POSITIONAL_MESSAGE
    return [cli_path] + inner, positional


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------

# One OpenCode role invocation without a stall guard is bounded by this hard
# execution budget. The relay adds a fixed setup margin on top of whatever
# budget is bound; the combined lease lifetime is capped separately.
_EXECUTION_TIMEOUT_HARD_CAP_SECONDS = 3600
# An invocation with a working stall guard may run longer, relay-leased or not: in a
# continuous Owner window it is stopped by silence, not by total time (Owner decision
# 2026-11-15, #1551), and this runaway guard is its only total bound. Every Magpie
# binding is relay-leased, so the guard must not depend on the lease (10 attempts
# were cut at exactly 3600 s while still producing output, 2026-11-09..29).
_UNLEASED_RUNAWAY_CAP_SECONDS = 24 * 3600


def _validate_execution_timeout(timeout: object) -> int | float:
    """Reject an invalid execution budget before any lease or transport work."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ExecutorRuntimeError("invalid_execution_timeout")
    if not 0 < timeout <= _UNLEASED_RUNAWAY_CAP_SECONDS:
        raise ExecutorRuntimeError("invalid_execution_timeout")
    if isinstance(timeout, float) and not math.isfinite(timeout):
        raise ExecutorRuntimeError("invalid_execution_timeout")
    return timeout


# Bounded streaming capture limits for the owned CLI process. Both are hard
# caps: once a pipe's decoded budget is exhausted the draining reader stops
# consuming and the child is never allowed to grow an unbounded in-memory
# buffer. Partial diagnostics stay within these bounds.
_OWNED_STDOUT_BOUND_BYTES = 8 * 1024 * 1024

# Receives each complete stdout line while the CLI runs (live progress).
# A ContextVar rather than a parameter: the call site keeps its signature and
# a sink failure can never affect the owned process or its bounded buffers.
_STDOUT_LINE_SINK: contextvars.ContextVar[Callable[[bytes], None] | None] = (
    contextvars.ContextVar("opencode_stdout_line_sink", default=None))
_MAX_SINK_LINE_BYTES = 256 * 1024
_OWNED_STDERR_BOUND_BYTES = 256 * 1024


class OwnedCliCleanupUnconfirmedError(RuntimeError):
    """A launched CLI failed and its owned tree could not be confirmed empty."""


@dataclass(slots=True)
class OwnedCliProcessResult:
    """Outcome of one owned OpenCode CLI invocation.

    ``cleanup_confirmed`` is True only when the owned process tree (Windows
    job object or POSIX process group) was proven empty before any further
    worktree read/hash/snapshot. An unconfirmed cleanup must fail closed and
    must never be treated as proof that descendants exited, that capacity was
    freed, or that a usage total is complete.
    """

    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool
    cleanup_confirmed: bool
    output_truncated: bool = False
    # Stopped because the CLI wrote nothing for ``stall_seconds`` (#1473), not
    # because the overall timeout ran out. ``timed_out`` is also True then.
    stalled: bool = False


# A CLI that writes nothing for this long is stopped (#1473). OpenCode streams JSON
# events while it works; it goes silent while it waits out a provider's 429 (once
# for an hour). REVERSE_AGENT_EXECUTOR_STALL_SECONDS overrides; 0 turns it off.
DEFAULT_STALL_SECONDS = 900
MIN_STALL_SECONDS = 120


def executor_stall_seconds() -> float | None:
    environ = getattr(os, "environ", None) or {}
    raw = str(environ.get("REVERSE_AGENT_EXECUTOR_STALL_SECONDS", "")).strip()
    if not raw:
        return float(DEFAULT_STALL_SECONDS)
    try:
        value = float(raw)
    except ValueError:
        return float(DEFAULT_STALL_SECONDS)
    if value == 0:
        return None
    if not math.isfinite(value) or value < 0:
        return float(DEFAULT_STALL_SECONDS)
    return max(float(MIN_STALL_SECONDS), value)


def _run_owned_cli_process(
    argv: list[str],
    *,
    cwd: str,
    env: Mapping[str, str],
    timeout: int | float,
    encoding: str = "utf-8",
    stall_seconds: Any = "env",
    poll_seconds: float = 5.0,
    armed_deadline: Callable[[], float | None] | None = None,
) -> OwnedCliProcessResult:
    """Launch the CLI as an owned process tree and return its bounded output.

    The local CLI and every descendant it spawns are owned from launch:
    on Windows the child is created suspended, assigned to a kill-on-close
    job object, then resumed so no descendant can escape the job; on POSIX
    the child becomes a session/process-group leader. Output is drained into
    bounded buffers so partial diagnostics survive a timeout. Every exit path
    attempts to stop the owned tree. Failure to confirm an empty tree remains
    explicit; callers must withhold artifacts and retries in that case.
    """
    from .functional_validation import _WindowsJob
    from .native_quota import stop_and_confirm

    if stall_seconds == "env":
        stall_seconds = executor_stall_seconds()  # host setting (#1473); tests pass their own
    job = _WindowsJob() if os.name == "nt" else None
    proc: subprocess.Popen[bytes] | None = None
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    lock = threading.Lock()
    stopping = threading.Event()
    readers: list[threading.Thread] = []
    cleanup_confirmed = False
    process_error: BaseException | None = None
    output_truncated = False
    stalled = False
    last_output = time.monotonic()
    line_sink = _STDOUT_LINE_SINK.get()

    def _deliver_lines(pending: bytearray, chunk: bytes) -> None:
        pending.extend(chunk)
        while True:
            newline = pending.find(b"\n")
            if newline < 0:
                if len(pending) > _MAX_SINK_LINE_BYTES:
                    pending.clear()  # an oversized line is not progress; the buffer keeps it
                return
            line = bytes(pending[:newline])
            del pending[:newline + 1]
            try:
                line_sink(line)
            except Exception:
                pass

    def _drain(pipe: Any, sink: bytearray, cap: int, live: bool = False) -> None:
        nonlocal output_truncated, last_output
        pending = bytearray()
        while not stopping.is_set():
            try:
                # read1: return what is available instead of waiting for a full block,
                # so the stall clock sees each event as it is written.
                chunk = pipe.read1(4096) if hasattr(pipe, "read1") else pipe.read(4096)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            with lock:
                last_output = time.monotonic()
                remaining = cap - len(sink)
                if len(chunk) > remaining:
                    output_truncated = True
                if remaining > 0:
                    sink.extend(chunk[:remaining])
            if live and line_sink is not None:
                _deliver_lines(pending, chunk)

    try:
        if job is not None:
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=dict(env),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                creationflags=(
                    subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW | 4
                ),
            )
            try:
                job.attach_and_resume(proc)
            except BaseException:
                job.close()
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)
                raise
        else:
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=dict(env),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                start_new_session=True,
            )

        readers = [
            threading.Thread(
                target=_drain,
                args=(proc.stdout, stdout_buf, _OWNED_STDOUT_BOUND_BYTES, True),
                daemon=True,
            ),
            threading.Thread(
                target=_drain,
                args=(proc.stderr, stderr_buf, _OWNED_STDERR_BOUND_BYTES),
                daemon=True,
            ),
        ]
        for reader in readers:
            reader.start()

        timed_out = False
        deadline = time.monotonic() + float(timeout)
        deadline_latched = False
        while True:
            # An isolated benchmark host may need to finish setup before its
            # first dispatch starts the measured arm. Latch its deadline once.
            if armed_deadline is not None and not deadline_latched:
                armed = armed_deadline()
                if armed is not None:
                    deadline, deadline_latched = armed, True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                proc.wait(timeout=min(remaining, poll_seconds)
                          if stall_seconds or (armed_deadline is not None and not deadline_latched)
                          else remaining)
                break
            except subprocess.TimeoutExpired:
                pass
            if stall_seconds:
                with lock:
                    silent = time.monotonic() - last_output
                if silent >= stall_seconds:
                    timed_out = stalled = True
                    break
    except BaseException as exc:
        process_error = exc
        raise
    finally:
        try:
            if proc is not None:
                try:
                    cleanup_confirmed = bool(stop_and_confirm(proc, job))
                except Exception:
                    cleanup_confirmed = False
                if job is None and not cleanup_confirmed:
                    # A repeated stop request is not confirmation. Keep False,
                    # even if this fallback releases a pipe-holding child.
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
        finally:
            if job is not None:
                try:
                    job.close()
                except Exception:
                    pass
            for reader in readers:
                if reader.ident is not None:
                    reader.join(timeout=1)
            # A live reader is observable uncertainty even if a process-group
            # query reported empty. Do not accept artifacts or complete usage.
            if any(reader.is_alive() for reader in readers):
                cleanup_confirmed = False
            stopping.set()
            if proc is not None:
                for index, pipe in enumerate((proc.stdout, proc.stderr)):
                    # BufferedReader.close takes the same lock as read(). Never
                    # wait for that lock while a reader can still be blocked.
                    if index < len(readers) and readers[index].is_alive():
                        continue
                    if pipe is not None:
                        try:
                            pipe.close()
                        except Exception:
                            pass
                if proc.stdin is not None:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass
        if proc is not None and not cleanup_confirmed and isinstance(process_error, Exception):
            raise OwnedCliCleanupUnconfirmedError("owned_cli_exception_cleanup_unconfirmed") from process_error

    with lock:
        stdout = bytes(stdout_buf).decode(encoding, errors="replace")
        stderr = bytes(stderr_buf).decode(encoding, errors="replace")

    returncode = proc.poll() if timed_out else proc.returncode
    return OwnedCliProcessResult(
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        cleanup_confirmed=cleanup_confirmed,
        output_truncated=output_truncated,
        stalled=stalled,
    )


class OpenCodeExecutor:
    """Launches OpenCode CLI as a child process in a real linked Git worktree."""

    def __init__(
        self,
        *,
        model_id: str | None = None,
        binding_resolution: OpenCodeBindingResolution | None = None,
        parent_env: Mapping[str, str] | None = None,
        repo_dir: str = "",
        base_ref: str = "",
        opencode_exe: str | None = None,
        timeout: int | float = 300,
        use_auto: bool = True,
        transport_kind: str = "cli",
        lease_provider: LeaseProvider | None = None,
        context_window: int | None = None,
        max_output_tokens: int | None = None,
    ) -> None:
        timeout = _validate_execution_timeout(timeout)
        if timeout > _EXECUTION_TIMEOUT_HARD_CAP_SECONDS and executor_stall_seconds() is None:
            # Without the stall guard nothing but total time would stop a silent attempt.
            timeout = _EXECUTION_TIMEOUT_HARD_CAP_SECONDS
        self._binding_resolution = binding_resolution
        self._lease_provider = lease_provider
        if binding_resolution is not None:
            if binding_resolution.executor_id != "opencode":
                raise ExecutorRuntimeError("binding_executor_mismatch")
            if binding_resolution.auth_method == "api_key":
                if not binding_resolution.relay_required:
                    raise ExecutorRuntimeError("api_key_requires_relay")
                if lease_provider is None:
                    raise ExecutorRuntimeError("lease_provider_required")
            elif binding_resolution.auth_method in {
                "external_cli_session",
                "account_login",
            }:
                if binding_resolution.external_session_status not in {
                    "executor_managed",
                    "available",
                }:
                    raise ExecutorRuntimeError("external_session_unavailable")
            self._model_id = validate_model_id(binding_resolution.model_id)
        else:
            self._model_id = validate_model_id(
                model_id or os.environ.get("REVERSE_AGENT_OPENCODE_MODEL", "")
            )
        self._parent_env = parent_env if parent_env is not None else os.environ
        self._repo_dir = repo_dir.strip()
        self._repo_dir_explicit = bool(self._repo_dir)
        self._base_ref = base_ref
        self._opencode_exe = opencode_exe
        self._timeout = timeout
        self._use_auto = use_auto
        if transport_kind not in {"cli", "server"}:
            raise ExecutorRuntimeError("opencode_transport_kind_invalid")
        self._transport_kind = transport_kind
        self._context_window = _positive_int(context_window)
        self._max_output_tokens = _positive_int(max_output_tokens)

    def _resolve_model_limits(self, store: Any, task_id: str) -> tuple[int | None, int | None]:
        """Use constructor-supplied limits when present, else fall back to store events."""
        if self._context_window is not None:
            return self._context_window, self._max_output_tokens
        return _selected_model_limits(store, task_id)

    def execute(
        self,
        task_id: str,
        store: Any,
        *,
        workspace_root: str = "",
        event_callback: ExecutorCallback | None = None,
    ) -> ExecutorResult:
        if not workspace_root:
            raise ExecutorRuntimeError("workspace_root_required")
        if not isinstance(workspace_root, str) or not workspace_root.strip():
            raise ExecutorRuntimeError("workspace_root_must_be_non_empty")

        root_path = Path(workspace_root)
        root_path.mkdir(parents=True, exist_ok=True)
        prepared = self.prepare_worktree_once(
            task_id, root_path, event_callback
        )
        role_context = RoleContext(
            role="executor",
            task_id=task_id,
            workspace=prepared.worktree,
            role_order_index=0,
        )
        return self.execute_role_prepared(
            prepared,
            store,
            role_context=role_context,
            event_callback=event_callback,
        )

    def _run_executor_core(
        self,
        *,
        task_id: str,
        store: Any,
        worktree: Path,
        base_sha: str,
        execution_id: str,
        cli_path: str,
        is_cmd: bool,
        event_callback: ExecutorCallback | None,
        role_context: RoleContext,
    ) -> ExecutorResult:
        """Run the bounded OpenCode role subprocess inside an already-prepared
        worktree and return a normalised ``ExecutorResult``.

        All three sequential roles planner->coder->reviewer reuse the same
        CLI resolution, binding config, child environment isolation, lease
        acquisition, prompt-file transport, subprocess runner, secret
        redaction, evidence parsing/persistence, and ``git diff --check``
        validation. ``role_context`` carries the role-specific instruction
        that is merged into the authority envelope.
        """
        task_title = self._task_title(store, task_id)
        prompt = build_role_prompt(
            task_title,
            str(worktree),
            role_context,
        )
        from .context_builder import durable_context_metadata, executor_context
        context = executor_context(store, task_id=task_id, workspace=worktree, expected_head=base_sha)
        prompt += context
        if context:
            _emit(event_callback, task_id, {"type":"EXECUTOR_RUNNING", "title":"Durable context rebuilt",
                "description":"Non-authoritative projection from current TaskStore and Git",
                "metadata": durable_context_metadata(context, base_sha)})
        if self._transport_kind == "server":
            return self._run_server_executor_core(
                task_id=task_id,
                store=store,
                worktree=worktree,
                base_sha=base_sha,
                execution_id=execution_id,
                cli_path=cli_path,
                is_cmd=is_cmd,
                event_callback=event_callback,
                role_context=role_context,
                prompt=prompt,
            )
        prompt_file = _write_prompt_file(prompt)

        binding_metadata = self._binding_event_metadata()

        lease_handle: ExecutionLeaseHandle | None = None
        try:
            if self._binding_resolution is not None and self._binding_resolution.relay_required:
                lease_handle = self._lease_provider(self._binding_resolution)
                lease_handle.bind_execution_deadline(self._timeout)

            model_for_cli = self._model_id
            if lease_handle is not None:
                model_for_cli = lease_handle.model_id

            cli_argv, _positional = build_opencode_argv(
                cli_path,
                is_cmd=is_cmd,
                model_id=model_for_cli,
                worktree=str(worktree),
                prompt_file=str(prompt_file),
                use_auto=self._use_auto,
            )

            _emit(event_callback, task_id, {
                "type": "EXECUTOR_RUNNING",
                "title": "OpenCode CLI started",
                "description": "OpenCode child process launched",
                "metadata": {
                    "execution_id": execution_id,
                    "executor_kind": "opencode",
                    "role": role_context.role,
                    "model": model_for_cli,
                    "cli_path": cli_path,
                    "worktree": str(worktree),
                    "prompt_transport": "file",
                    **binding_metadata,
                },
            })

            try:
                role = role_context.role
                if self._binding_resolution is not None:
                    context_window, max_output_tokens = self._resolve_model_limits(store, task_id)
                    config_content = build_binding_config_content(
                        self._binding_resolution,
                        lease=lease_handle,
                        context_window=context_window,
                        max_output_tokens=max_output_tokens,
                    )
                    child_env = build_role_child_env(
                        self._parent_env,
                        config_content,
                        role,
                        isolate_data_home=binding_uses_isolated_data_home(self._binding_resolution),
                    )
                else:
                    child_env = build_role_child_env(
                        self._parent_env,
                        None,
                        role,
                    )
                sink_token = _STDOUT_LINE_SINK.set(_progress_sink(
                    event_callback, task_id,
                    execution_id=execution_id, role=role_context.role))
                try:
                    owned = _run_owned_cli_process(
                        cli_argv,
                        cwd=str(worktree),
                        env=child_env,
                        timeout=self._timeout,
                    )
                finally:
                    _STDOUT_LINE_SINK.reset(sink_token)
            finally:
                if lease_handle is not None:
                    try:
                        lease_handle.release()
                    except Exception:
                        pass
        except OwnedCliCleanupUnconfirmedError:
            _persist_usage_observations(store, task_id, [{
                "observation_id": "usage-" + hashlib.sha256(
                    ("|".join((task_id, execution_id, role_context.role, "cleanup_unconfirmed"))).encode("utf-8")
                ).hexdigest(),
                "execution_id": execution_id, "role": role_context.role,
                "model_id": model_for_cli,
                "provider_id": model_for_cli.split("/", 1)[0] if "/" in model_for_cli else "",
                "source_kind": "cleanup_unconfirmed", "source_id": "owned-tree", "status": "UNKNOWN",
            }])
            _emit(event_callback, task_id, {
                "type": "EXECUTOR_FINISHED", "title": "OpenCode cleanup unconfirmed",
                "description": "CLI failed and its process tree could not be confirmed stopped",
                "metadata": {"execution_id": execution_id, "role": role_context.role,
                             "failure_classification": "cleanup_unconfirmed", "cleanup_confirmed": False},
            })
            return ExecutorResult(
                success=False, validation_exit_code=-1, validation_command_id="",
                validation_output_digest="", validation_output_summary="", changed_files=[],
                error="opencode_cleanup_unconfirmed:process_error", workspace=str(worktree),
                execution_id=execution_id, process_exit_code=-1,
                failure_classification="cleanup_unconfirmed",
            )
        except FileNotFoundError as exc:
            return ExecutorResult(
                success=False,
                validation_exit_code=-1,
                validation_command_id="",
                validation_output_digest="",
                validation_output_summary="",
                changed_files=[],
                error="opencode_cli_not_found:%s" % cli_path,
                workspace=str(worktree),
                execution_id=execution_id,
                process_exit_code=-2,
                failure_classification="cli_unavailable",
            )
        finally:
            # Covers deadline binding, argv construction, the running event,
            # and the launch itself; release is idempotent.
            if lease_handle is not None:
                lease_handle.release()

        exit_code = owned.returncode
        stdout = owned.stdout or ""
        stderr = owned.stderr or ""
        timed_out = owned.timed_out
        cleanup_confirmed = owned.cleanup_confirmed
        stalled = bool(getattr(owned, "stalled", False))
        timeout_class = "executor_stalled" if stalled else "timeout"

        if timed_out:
            # Preserve bounded, sanitized partial diagnostics while keeping
            # the overall accounting UNKNOWN: partial usage rows are persisted
            # as PARTIAL (never a wholly-OBSERVED total), so reconcile_claim
            # cannot release holds. The explicit cleanup uncertainty is also
            # consumed by the separate GoalService retry guard.
            partial_observations = _extract_usage_observations(
                stdout,
                task_id=task_id,
                execution_id=execution_id,
                role=role_context.role,
                fallback_model_id=model_for_cli,
            )
            for observation in partial_observations:
                # Wholly-OBSERVED rows may not survive a timeout as a complete
                # accounting total: downgrade them to PARTIAL so
                # reconcile_claim keeps the reservation UNKNOWN. Rows already
                # UNKNOWN stay UNKNOWN (no numeric totals released).
                if observation.get("status") == "OBSERVED":
                    observation["status"] = "PARTIAL"
            if not partial_observations:
                # Earlier roles may already have complete observations. Record
                # this attempt explicitly so their totals cannot reconcile a
                # timeout whose usage is entirely unknown.
                partial_observations.append({
                    "observation_id": "usage-" + hashlib.sha256(
                        ("|".join((task_id, execution_id, role_context.role, "timeout"))).encode("utf-8")
                    ).hexdigest(),
                    "execution_id": execution_id,
                    "role": role_context.role,
                    "model_id": model_for_cli,
                    "provider_id": model_for_cli.split("/", 1)[0] if "/" in model_for_cli else "",
                    "source_kind": "timeout",
                    "source_id": "owned-process",
                    "status": "UNKNOWN",
                })
            _persist_usage_observations(store, task_id, partial_observations)

            # Retain bounded, redacted partial diagnostics from the
            # pre-timeout stdout/stderr using the same parsing/redaction
            # primitives as the normal exit path. Malformed (truncated) tail
            # lines are tolerated by _parse_json_lines; the rest of the
            # timeout semantics (failure_classification, usage UNKNOWN,
            # cleanup uncertainty) are intentionally NOT altered.
            partial_events, _malformed = self._parse_json_lines(stdout)
            partial_evidence = _build_executor_evidence(
                partial_events,
                exit_code=-1,
                model_id=self._model_id,
            )
            _emit_executor_evidence_events(event_callback, task_id, execution_id, partial_evidence)
            _persist_executor_evidence(store, task_id, partial_evidence)

            partial_text_parts = [ev["part"]["text"] for ev in partial_events
                                  if ev.get("type") == "text" and isinstance(ev.get("part"), Mapping)
                                  and ev["part"].get("type") == "text"
                                  and isinstance(ev["part"].get("text"), str)]
            if partial_text_parts:
                _emit(event_callback, task_id, {
                    "type": "EXECUTOR_FINISHED",
                    "title": "OpenCode partial text before timeout",
                    "description": "First partial text retained; completion was cut off",
                    "metadata": {
                        "execution_id": execution_id,
                        "failure_classification": timeout_class,
                        "role": role_context.role,
                        "partial_text": redact_secrets(partial_text_parts[0])[:MAX_EVIDENCE_STRING_LEN],
                        "is_partial": True,
                    },
                })

            stderr_redacted = redact_secrets(_sanitize_output(stderr, 2048))
            if stderr_redacted:
                _emit(event_callback, task_id, {
                    "type": "EXECUTOR_FINISHED",
                    "title": "OpenCode stderr before timeout",
                    "description": "Bounded stderr retained for timeout diagnosis",
                    "metadata": {
                        "execution_id": execution_id,
                        "failure_classification": timeout_class,
                        "role": role_context.role,
                        "stderr_summary": stderr_redacted[:512],
                        "is_partial": True,
                    },
                })

            _emit(event_callback, task_id, {
                "type": "EXECUTOR_FINISHED",
                "title": "OpenCode stalled" if stalled else "OpenCode timeout",
                "description": ("OpenCode CLI wrote nothing for too long (often a provider 429 it waits out)"
                                if stalled else "OpenCode CLI exceeded timeout"),
                "metadata": {
                    "execution_id": execution_id,
                    "timeout": self._timeout,
                    "stall_seconds": executor_stall_seconds() if stalled else None,
                    "failure_classification": timeout_class,
                    "role": role_context.role,
                    "cleanup_confirmed": cleanup_confirmed,
                    "partial_usage_observations": len(partial_observations),
                    "partial_evidence_items": len(partial_evidence),
                    "partial_text_items": len(partial_text_parts),
                    "output_truncated": owned.output_truncated,
                    "usage_accounting": "UNKNOWN",
                },
            })
            # Never collect/hash/snapshot worktree files while owned
            # descendants may still be mutating them.
            changed_files = _collect_changed_files(worktree) if cleanup_confirmed else []
            error = "opencode_timeout:%s" % self._timeout
            if stalled:
                error = "opencode_stalled:%s" % int(executor_stall_seconds() or 0)
            if not cleanup_confirmed:
                error = "opencode_timeout:cleanup_unconfirmed:%s" % self._timeout
            return ExecutorResult(
                success=False,
                validation_exit_code=-1,
                validation_command_id="",
                validation_output_digest="",
                validation_output_summary="",
                changed_files=changed_files,
                error=error,
                workspace=str(worktree),
                execution_id=execution_id,
                process_exit_code=-1,
                # Cleanup uncertainty keeps the plain timeout path and its retry guard.
                failure_classification=timeout_class if cleanup_confirmed else "timeout",
            )

        if not cleanup_confirmed:
            # A completed (non-timeout) role whose owned tree could not be
            # proven empty must fail closed: do not accept artifacts, do not
            # validate, and keep usage UNKNOWN so holds are preserved and no
            # automatic retry is granted.
            _persist_usage_observations(store, task_id, [{
                "observation_id": "usage-" + hashlib.sha256(
                    ("|".join((task_id, execution_id, role_context.role, "cleanup_unconfirmed"))).encode("utf-8")
                ).hexdigest(),
                "execution_id": execution_id,
                "role": role_context.role,
                "model_id": model_for_cli,
                "provider_id": model_for_cli.split("/", 1)[0] if "/" in model_for_cli else "",
                "source_kind": "cleanup_unconfirmed",
                "source_id": "owned-tree",
                "status": "UNKNOWN",
            }])
            _emit(event_callback, task_id, {
                "type": "EXECUTOR_FINISHED",
                "title": "OpenCode cleanup unconfirmed",
                "description": "owned process tree could not be proven empty",
                "metadata": {
                    "execution_id": execution_id,
                    "failure_classification": "cleanup_unconfirmed",
                    "role": role_context.role,
                    "cleanup_confirmed": False,
                    "usage_accounting": "UNKNOWN",
                },
            })
            return ExecutorResult(
                success=False,
                validation_exit_code=-1,
                validation_command_id="",
                validation_output_digest="",
                validation_output_summary="",
                changed_files=[],
                error="opencode_cleanup_unconfirmed",
                workspace=str(worktree),
                execution_id=execution_id,
                process_exit_code=exit_code,
                failure_classification="cleanup_unconfirmed",
            )

        # The agent has finished and its owned tree is confirmed empty, so
        # restoring LF cannot race a live writer. Do it for failed attempts too:
        # their changed files are still recorded as evidence.
        normalize_executor_line_endings(
            worktree,
            base_sha,
            task_id=task_id,
            execution_id=execution_id,
            role=role_context.role,
            executor_kind="opencode",
            event_callback=event_callback,
        )
        usage_observations = _extract_usage_observations(
            stdout,
            task_id=task_id,
            execution_id=execution_id,
            role=role_context.role,
            fallback_model_id=model_for_cli,
        )
        if owned.output_truncated:
            for observation in usage_observations:
                if observation.get("status") == "OBSERVED":
                    observation["status"] = "PARTIAL"
            if not usage_observations:
                usage_observations.append({
                    "observation_id": "usage-" + hashlib.sha256(
                        ("|".join((task_id, execution_id, role_context.role, "output_truncated"))).encode("utf-8")
                    ).hexdigest(),
                    "execution_id": execution_id, "role": role_context.role, "model_id": model_for_cli,
                    "provider_id": model_for_cli.split("/", 1)[0] if "/" in model_for_cli else "",
                    "source_kind": "output_truncated", "source_id": "bounded-cli-output", "status": "UNKNOWN",
                })
        _persist_usage_observations(store, task_id, usage_observations)
        events_raw, _json_error = self._parse_json_lines(stdout)
        opencode_session_id, opencode_request_ids = _extract_opencode_identities(events_raw)
        identity_meta: dict[str, Any] = {}
        if opencode_session_id:
            identity_meta["agent_session_id"] = opencode_session_id
        if opencode_request_ids:
            identity_meta["request_ids"] = opencode_request_ids
        executor_evidence = _build_executor_evidence(
            events_raw,
            exit_code=exit_code,
            model_id=self._model_id,
        )
        _emit_executor_evidence_events(event_callback, task_id, execution_id, executor_evidence)
        _persist_executor_evidence(store, task_id, executor_evidence)
        final_parts = [event["part"]["text"] for event in events_raw
                       if event.get("type") == "text" and isinstance(event.get("part"), Mapping)
                       and event["part"].get("type") == "text" and isinstance(event["part"].get("text"), str)]
        if final_parts:
            _emit(event_callback, task_id, {"type": "EXECUTOR_COMPLETED", "title": "OpenCode response",
                  "metadata": {"final_text": redact_secrets(final_parts[-1]), "executor_kind": "opencode", **identity_meta}})

        stderr_redacted = redact_secrets(_sanitize_output(stderr, 2048))

        if exit_code != 0:
            fail_class = self._classify_exit(exit_code, events_raw)
            # Derive a bounded, allowlisted, sanitized diagnostic from real
            # error envelopes so durable failure_detail/API consumers get a
            # human reason even when stderr is empty. The legacy
            # opencode_nonzero:exit=...:classification prefix is preserved.
            error_diagnostic = _bounded_error_diagnostic(events_raw)
            nonzero_summary = stderr_redacted[:1024]
            if not nonzero_summary and error_diagnostic:
                nonzero_summary = error_diagnostic[:1024]
            nonzero_description = "exit=%d" % exit_code
            if error_diagnostic:
                nonzero_description = (
                    "exit=%d %s" % (exit_code, error_diagnostic[:MAX_EVIDENCE_STRING_LEN])
                )
            _emit(event_callback, task_id, {
                "type": "EXECUTOR_FINISHED",
                "title": "OpenCode nonzero exit",
                "description": nonzero_description,
                "metadata": {
                    "execution_id": execution_id,
                    "exit_code": exit_code,
                    "failure_classification": fail_class,
                    "stderr_summary": stderr_redacted[:512],
                    "error_diagnostic": error_diagnostic,
                    "output_truncated": owned.output_truncated,
                    "role": role_context.role,
                    **identity_meta,
                },
            })
            changed_files = _collect_changed_files(worktree)
            nonzero_error = "opencode_nonzero:exit=%d:%s" % (exit_code, fail_class)
            if error_diagnostic:
                nonzero_error = "%s %s" % (
                    nonzero_error, error_diagnostic[:MAX_EVIDENCE_STRING_LEN]
                )
            return ExecutorResult(
                success=False,
                validation_exit_code=-1,
                validation_command_id="",
                validation_output_digest="",
                validation_output_summary=nonzero_summary,
                changed_files=changed_files,
                error=nonzero_error,
                workspace=str(worktree),
                execution_id=execution_id,
                process_exit_code=exit_code,
                failure_classification=fail_class,
            )

        changed_files = _collect_changed_files(worktree)

        _emit(event_callback, task_id, {
            "type": "EXECUTOR_FINISHED",
            "title": "OpenCode CLI finished",
            "description": "exit=0 changed_files=%d" % len(changed_files),
            "metadata": {
                "execution_id": execution_id,
                "exit_code": exit_code,
                "changed_file_count": len(changed_files),
                "output_truncated": owned.output_truncated,
                "model": self._model_id,
                "role": role_context.role,
                **identity_meta,
            },
        })

        val_argv = ["git", "-c", "core.whitespace=cr-at-eol", "diff", "--check"]
        val_proc = self._run_git(val_argv, cwd=worktree, timeout=30)
        val_exit = val_proc.returncode
        val_output = val_proc.stdout
        if val_proc.stderr:
            val_output = val_output + ("\n" + val_proc.stderr)
        val_digest = _digest(val_output)

        val_output_redacted = redact_secrets(_sanitize_output(val_output, 2048))

        _emit(event_callback, task_id, {
            "type": "LOCAL_VALIDATED",
            "title": "Local validation",
            "description": "git_diff_check exit=%d" % val_exit,
            "metadata": {
                "execution_id": execution_id,
                "validation_command_id": "git_diff_check",
                "validation_exit_code": val_exit,
                "role": role_context.role,
            },
        })

        if val_exit == 0:
            return ExecutorResult(
                success=True,
                validation_exit_code=val_exit,
                validation_command_id="git_diff_check",
                validation_output_digest=val_digest,
                validation_output_summary=val_output_redacted[:1024],
                changed_files=changed_files,
                workspace=str(worktree),
                execution_id=execution_id,
                process_exit_code=exit_code,
            )

        _emit(event_callback, task_id, {
            "type": "EXECUTOR_FINISHED",
            "title": "Validation failed",
            "description": "git_diff_check exit=%d" % val_exit,
            "metadata": {
                "execution_id": execution_id,
                "validation_exit_code": val_exit,
                "failure_classification": "deterministic_validation_failure",
                "role": role_context.role,
            },
        })
        return ExecutorResult(
            success=False,
            validation_exit_code=val_exit,
            validation_command_id="git_diff_check",
            validation_output_digest=val_digest,
            validation_output_summary=val_output_redacted[:1024],
            changed_files=changed_files,
            workspace=str(worktree),
            execution_id=execution_id,
            process_exit_code=exit_code,
            failure_classification="deterministic_validation_failure",
        )

    def _run_server_executor_core(
        self,
        *,
        task_id: str,
        store: Any,
        worktree: Path,
        base_sha: str = "",
        execution_id: str,
        cli_path: str,
        is_cmd: bool,
        event_callback: ExecutorCallback | None,
        role_context: RoleContext,
        prompt: str,
    ) -> ExecutorResult:
        """Run one role through an executor-owned OpenCode HTTP/SSE server."""

        binding_metadata = self._binding_event_metadata()
        lease_handle: ExecutionLeaseHandle | None = None
        model_for_server = self._model_id
        try:
            if self._binding_resolution is not None and self._binding_resolution.relay_required:
                lease_handle = self._lease_provider(self._binding_resolution)
                lease_handle.bind_execution_deadline(self._timeout)
                model_for_server = lease_handle.model_id
            role = role_context.role
            config_content: str | None = None
            if self._binding_resolution is not None:
                context_window, max_output_tokens = self._resolve_model_limits(store, task_id)
                config_content = build_binding_config_content(
                    self._binding_resolution,
                    lease=lease_handle,
                    context_window=context_window,
                    max_output_tokens=max_output_tokens,
                )
            child_env = build_role_child_env(
                self._parent_env,
                config_content,
                role,
                isolate_data_home=binding_uses_isolated_data_home(self._binding_resolution),
            )
            provider_id, separator, provider_model_id = model_for_server.partition("/")
            if not separator or not provider_id or not provider_model_id:
                raise OpenCodeServerTransportError("server_model_provider_required")

            snapshot_reader = getattr(store, "active_usage_budget_snapshot", None)
            if not callable(snapshot_reader):
                raise OpenCodeServerTransportError("server_budget_snapshot_unavailable")
            initial_snapshot = snapshot_reader(task_id)
            if not isinstance(initial_snapshot, Mapping):
                raise OpenCodeServerTransportError("server_budget_snapshot_invalid")
            token_limit = max(0, int(initial_snapshot.get("token_units", 0)))
            cost_limit = max(0, int(initial_snapshot.get("cost_micro_units", 0)))
            claim_epoch = max(0, int(initial_snapshot.get("claim_epoch", 0)))
            observed_tokens = max(
                0, int(initial_snapshot.get("observed_token_units", 0))
            )
            observed_cost = max(
                0, int(initial_snapshot.get("observed_cost_micro_units", 0))
            )
            unknown_count = max(
                0, int(initial_snapshot.get("unknown_observation_count", 0))
            )
            enforced = bool(token_limit or cost_limit)
            if enforced and unknown_count:
                return self._server_failure_result(
                    task_id=task_id,
                    worktree=worktree,
                    execution_id=execution_id,
                    role=role,
                    event_callback=event_callback,
                    classification="stream_budget_usage_unknown_before_dispatch",
                    abort_state="NOT_REQUESTED",
                )
            if enforced and (
                (token_limit > 0 and observed_tokens >= token_limit)
                or (cost_limit > 0 and observed_cost >= cost_limit)
            ):
                return self._server_failure_result(
                    task_id=task_id,
                    worktree=worktree,
                    execution_id=execution_id,
                    role=role,
                    event_callback=event_callback,
                    classification="stream_budget_exhausted_before_dispatch",
                    abort_state="NOT_REQUESTED",
                )
            seen: set[str] = set()
            threshold_emitted = False

            def _observe_usage(info: Mapping[str, Any]) -> bool:
                nonlocal observed_tokens, observed_cost, unknown_count, threshold_emitted
                observations = _extract_usage_observations(
                    json.dumps({"message": dict(info)}, ensure_ascii=True),
                    task_id=task_id,
                    execution_id=execution_id,
                    role=role,
                    fallback_model_id=model_for_server,
                )
                for observation in observations:
                    observation_id = str(observation["observation_id"])
                    if observation_id in seen:
                        continue
                    _persist_usage_observations(store, task_id, [observation])
                    seen.add(observation_id)
                current = snapshot_reader(task_id)
                if not isinstance(current, Mapping):
                    raise OpenCodeServerTransportError(
                        "server_budget_snapshot_invalid"
                    )
                observed_tokens = max(
                    0, int(current.get("observed_token_units", 0))
                )
                observed_cost = max(
                    0, int(current.get("observed_cost_micro_units", 0))
                )
                unknown_count = max(
                    0, int(current.get("unknown_observation_count", 0))
                )
                reservation_changed = enforced and (
                    int(current.get("claim_epoch", 0)) != claim_epoch
                    or int(current.get("token_units", 0)) != token_limit
                    or int(current.get("cost_micro_units", 0)) != cost_limit
                )
                threshold = (
                    (enforced and unknown_count > 0)
                    or reservation_changed
                    or (token_limit > 0 and observed_tokens >= token_limit)
                    or (cost_limit > 0 and observed_cost >= cost_limit)
                )
                if threshold and not threshold_emitted:
                    threshold_emitted = True
                    threshold_reason = (
                        "USAGE_UNKNOWN"
                        if unknown_count
                        else "RESERVATION_CHANGED"
                        if reservation_changed
                        else "TOKEN_LIMIT"
                        if token_limit > 0 and observed_tokens >= token_limit
                        else "COST_LIMIT"
                    )
                    _emit(event_callback, task_id, {
                        "type": "BUDGET_THRESHOLD_REACHED",
                        "title": "Streaming budget threshold reached",
                        "description": "Requesting bounded OpenCode session abort",
                        "metadata": {
                            "execution_id": execution_id,
                            "role": role,
                            "observed_token_units": observed_tokens,
                            "observed_cost_micro_units": observed_cost,
                            "reserved_token_units": token_limit,
                            "reserved_cost_micro_units": cost_limit,
                            "unknown_observation_count": unknown_count,
                            "threshold_reason": threshold_reason,
                            "claim_epoch": claim_epoch,
                            "enforcement_class": "STREAM_STEP_BOUNDARY",
                        },
                    })
                return threshold

            bind_progress = getattr(event_callback, "bind_server_progress", None)
            progress_callback = event_callback
            if callable(bind_progress):
                try:
                    progress_callback = bind_progress()
                except Exception:
                    progress_callback = None

            def _observe_progress(update: str | ServerToolMilestone, observed_at: str) -> None:
                if isinstance(update, ServerToolMilestone):
                    kind = "message.part.updated"
                    tool = {"tool_phase": update.phase, "tool_observation_id": update.observation_id}
                else:
                    kind, tool = update, {}
                _emit(progress_callback, task_id, {
                    "type": "EXECUTOR_PROGRESS",
                    "title": "OpenCode Server",
                    "description": "Observed session-bound OpenCode stream progress",
                    "observed_at": observed_at,
                    "metadata": {
                        "executor_kind": "opencode", "transport_kind": "server",
                        "execution_id": execution_id, "role": role,
                        "progress_kind": "stream", "stream_event": kind, **tool,
                    },
                })

            _emit(event_callback, task_id, {
                "type": "EXECUTOR_RUNNING",
                "title": "OpenCode Server started",
                "description": "Authenticated loopback SSE transport launched",
                "metadata": {
                    "execution_id": execution_id,
                    "executor_kind": "opencode",
                    "transport_kind": "server",
                    "role": role,
                    "model": model_for_server,
                    "worktree": str(worktree),
                    "prompt_transport": "loopback_json",
                    "stream_enforcement": enforced,
                    **binding_metadata,
                },
            })
            result = run_managed_server_role(
                cli_path=cli_path,
                is_cmd=is_cmd,
                cwd=str(worktree),
                child_env=child_env,
                timeout=float(self._timeout),
                title=f"reverse-agent {role} {task_id}"[:128],
                prompt=prompt,
                provider_id=provider_id,
                model_id=provider_model_id,
                agent="",
                usage_observer=_observe_usage,
                progress_observer=_observe_progress if progress_callback is not None else None,
            )
        except ManagedServerCleanupUnconfirmed as exc:
            # Observed stream rows are a subtotal when final cleanup is unknown.
            # Keep them intact and record one coverage marker per attempt and role.
            _persist_usage_observations(store, task_id, [{
                "observation_id": "usage-" + hashlib.sha256(
                    "|".join((task_id, execution_id, role_context.role,
                              "managed_server_cleanup_unconfirmed")).encode("utf-8")
                ).hexdigest(),
                "execution_id": execution_id,
                "role": role_context.role,
                "model_id": _safe_usage_label(model_for_server, "unknown"),
                "provider_id": _safe_usage_label(model_for_server.partition("/")[0], "", allow_empty=True),
                "source_kind": "cleanup_unconfirmed",
                "source_id": "managed-server",
                "status": "UNKNOWN",
            }])
            stream = exc.stream_result
            return self._server_failure_result(
                task_id=task_id,
                worktree=worktree,
                execution_id=execution_id,
                role=role_context.role,
                event_callback=event_callback,
                classification="cleanup_unconfirmed",
                abort_state=stream.abort_state if stream is not None else "UNKNOWN",
                stream_result=stream,
            )
        except OpenCodeServerTransportError as exc:
            classification = str(exc)
            if not classification.startswith("server_"):
                classification = "server_transport_failed"
            return self._server_failure_result(
                task_id=task_id,
                worktree=worktree,
                execution_id=execution_id,
                role=role_context.role,
                event_callback=event_callback,
                classification=classification,
                abort_state="NOT_REQUESTED",
            )
        except Exception:
            return self._server_failure_result(
                task_id=task_id,
                worktree=worktree,
                execution_id=execution_id,
                role=role_context.role,
                event_callback=event_callback,
                classification="server_transport_internal_failure",
                abort_state="NOT_REQUESTED",
            )
        finally:
            if lease_handle is not None:
                try:
                    lease_handle.release()
                except Exception:
                    pass

        _emit(event_callback, task_id, {
            "type": (
                "STREAM_ABORT_CONFIRMED"
                if result.abort_state == "STREAM_ABORT_CONFIRMED"
                else "STREAM_ABORT_UNKNOWN"
                if result.abort_state == "STREAM_ABORT_UNKNOWN"
                else "EXECUTOR_FINISHED"
            ),
            "title": (
                "OpenCode Server role finished"
                if result.success
                else "OpenCode Server role stopped"
            ),
            "description": result.failure_classification or "session.idle observed",
            "metadata": {
                "execution_id": execution_id,
                "transport_kind": "server",
                "role": role_context.role,
                "abort_state": result.abort_state,
                "server_version": result.server_version,
                "session_provenance": result.session_digest,
                "usage_event_count": result.usage_event_count,
                "provider_hard_cutoff_claimed": False,
                "session_resumed": bool(getattr(result, "resumed", False)),
                **({"agent_session_id": result.session_id} if result.session_id else {}),
            },
        })
        if not result.success:
            return self._server_failure_result(
                task_id=task_id,
                worktree=worktree,
                execution_id=execution_id,
                role=role_context.role,
                event_callback=None,
                classification=result.failure_classification or "server_transport_failed",
                abort_state=result.abort_state,
                failure_reset_at=result.failure_reset_at,
            )
        return self._validate_server_success(
            task_id=task_id,
            worktree=worktree,
            base_sha=base_sha,
            execution_id=execution_id,
            role=role_context.role,
            event_callback=event_callback,
        )

    def _server_failure_result(
        self,
        *,
        task_id: str,
        worktree: Path,
        execution_id: str,
        role: str,
        event_callback: ExecutorCallback | None,
        classification: str,
        abort_state: str,
        failure_reset_at: str = "",
        stream_result: ServerTransportResult | None = None,
    ) -> ExecutorResult:
        cleanup_unconfirmed = classification == "cleanup_unconfirmed"
        cleanup_evidence: dict[str, Any] = {}
        if cleanup_unconfirmed:
            cleanup_evidence.update(cleanup_confirmed=False, usage_accounting="UNKNOWN")
            if stream_result is not None:
                # This is diagnostic evidence, not a request identity for settlement.
                cleanup_evidence.update(
                    stream_failure_classification=stream_result.failure_classification,
                    session_provenance=stream_result.session_digest,
                    usage_event_count=stream_result.usage_event_count,
                )
        _emit(event_callback, task_id, {
            "type": "EXECUTOR_FINISHED",
            "title": "OpenCode Server transport failed",
            "description": classification,
            "metadata": {
                "execution_id": execution_id,
                "transport_kind": "server",
                "role": role,
                "failure_classification": classification,
                "abort_state": abort_state,
                "provider_hard_cutoff_claimed": False,
                **cleanup_evidence,
            },
        })
        return ExecutorResult(
            success=False,
            validation_exit_code=-1,
            validation_command_id="",
            validation_output_digest="",
            validation_output_summary="",
            changed_files=[] if cleanup_unconfirmed else _collect_changed_files(worktree),
            error=f"opencode_server:{classification}",
            workspace=str(worktree),
            execution_id=execution_id,
            process_exit_code=-1,
            failure_classification=classification,
            failure_reset_at=failure_reset_at,
        )

    def _validate_server_success(
        self,
        *,
        task_id: str,
        worktree: Path,
        execution_id: str,
        role: str,
        event_callback: ExecutorCallback | None,
        base_sha: str = "",
    ) -> ExecutorResult:
        normalize_executor_line_endings(
            worktree,
            base_sha,
            task_id=task_id,
            execution_id=execution_id,
            role=role,
            executor_kind="opencode",
            event_callback=event_callback,
        )
        changed_files = _collect_changed_files(worktree)
        val_proc = self._run_git(["git", "-c", "core.whitespace=cr-at-eol", "diff", "--check"],
                                 cwd=worktree, timeout=30)
        val_output = val_proc.stdout
        if val_proc.stderr:
            val_output += "\n" + val_proc.stderr
        val_digest = _digest(val_output)
        val_output_redacted = redact_secrets(_sanitize_output(val_output, 2048))
        _emit(event_callback, task_id, {
            "type": "LOCAL_VALIDATED",
            "title": "Local validation",
            "description": "git_diff_check exit=%d" % val_proc.returncode,
            "metadata": {
                "execution_id": execution_id,
                "validation_command_id": "git_diff_check",
                "validation_exit_code": val_proc.returncode,
                "role": role,
                "transport_kind": "server",
            },
        })
        return ExecutorResult(
            success=val_proc.returncode == 0,
            validation_exit_code=val_proc.returncode,
            validation_command_id="git_diff_check",
            validation_output_digest=val_digest,
            validation_output_summary=val_output_redacted[:1024],
            changed_files=changed_files,
            workspace=str(worktree),
            execution_id=execution_id,
            process_exit_code=0,
            failure_classification=(
                "" if val_proc.returncode == 0 else "deterministic_validation_failure"
            ),
        )

    def prepare_worktree_once(
        self,
        task_id: str,
        root_path: Path,
        event_callback: ExecutorCallback | None,
    ) -> PreparedWorkspaceContext:
        """Prepare exactly one linked worktree for shared sequential use.

        Called ONCE by TaskExecutionService.execute_sequential_team() before
        any role executes. Returns a ``PreparedWorkspaceContext`` that is
        passed into ``execute_role_prepared`` for planner, coder, and
        reviewer so all three roles reuse the same CLI resolution and
        binding setup.
        """
        worktree, base_sha = self._prepare_linked_worktree(
            task_id, root_path, event_callback
        )
        execution_id = "exec-%s" % task_id
        cli_path, is_cmd = resolve_opencode_cli(self._opencode_exe)

        _emit(event_callback, task_id, {
            "type": "WORKSPACE_READY",
            "title": "Workspace ready",
            "description": "Linked worktree bound to %s" % base_sha,
            "metadata": {
                "workspace": str(worktree),
                "execution_id": execution_id,
                "executor_kind": "opencode",
                "model": self._model_id,
                "base_sha": base_sha,
                "repo_dir": str(self._repo_dir),
                **self._binding_event_metadata(),
            },
        })

        return PreparedWorkspaceContext(
            worktree=worktree,
            base_sha=base_sha,
            execution_id=execution_id,
            cli_path=cli_path,
            is_cmd=is_cmd,
            opencode_exe=self._opencode_exe,
        )

    def execute_role_prepared(
        self,
        prepared: PreparedWorkspaceContext,
        store: Any,
        *,
        role_context: RoleContext,
        event_callback: ExecutorCallback | None = None,
    ) -> ExecutorResult:
        """Run a single bounded role inside an already-prepared worktree.

        Reuses the same CLI resolution, binding configuration, prompt
        envelope, environment isolation, lease semantics, subprocess
        runner, secret redaction, event/evidence parsing, and
        ``git diff --check`` validation as ``execute()``. The caller
        (TaskExecutionService.execute_sequential_team) is responsible
        for preparing the worktree once and sequencing the roles.
        """
        return self._run_executor_core(
            task_id=role_context.task_id,
            store=store,
            worktree=prepared.worktree,
            base_sha=prepared.base_sha,
            execution_id=prepared.execution_id,
            cli_path=prepared.cli_path,
            is_cmd=prepared.is_cmd,
            event_callback=event_callback,
            role_context=role_context,
        )

    @staticmethod
    def reconstruct_prepared_context(
        *,
        worktree_path: str,
        base_sha: str,
        execution_id: str,
        opencode_exe: str | None = None,
    ) -> PreparedWorkspaceContext:
        """Reconstruct a ``PreparedWorkspaceContext`` from an already-existing
        worktree and its persisted identity.

        This is a provider-free helper used during durable resume. It does
        NOT call OpenCode, query auth, query models, access credentials,
        call providers, or create another worktree. It only:
        - validates the worktree path exists and contains a git HEAD;
        - resolves the local CLI path and is_cmd flag;
        - returns a context bound to the persisted identity.

        Raises ``ExecutorRuntimeError`` if the identity cannot be proven.
        """
        from pathlib import Path as _Path
        wt = _Path(worktree_path)
        if not wt.exists() or not wt.is_dir():
            raise ExecutorRuntimeError(
                f"durable_resume_worktree_missing:{worktree_path}"
            )
        head_proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(wt),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        actual_head = head_proc.stdout.strip()
        if not actual_head:
            raise ExecutorRuntimeError(
                f"durable_resume_worktree_no_HEAD:{worktree_path}"
            )
        if actual_head != base_sha:
            raise ExecutorRuntimeError(
                f"durable_resume_worktree_head_mismatch:"
                f"expected={base_sha}:actual={actual_head}"
            )
        cli_path, is_cmd = resolve_opencode_cli(opencode_exe)
        return PreparedWorkspaceContext(
            worktree=wt,
            base_sha=base_sha,
            execution_id=execution_id,
            cli_path=cli_path,
            is_cmd=is_cmd,
            opencode_exe=opencode_exe,
        )

    def _task_title(self, store: Any, task_id: str) -> str:
        try:
            task = store.get_task(task_id)
            return task.title if hasattr(task, "title") else task_id
        except Exception:
            return task_id

    def _binding_event_metadata(self) -> dict[str, str]:
        resolution = self._binding_resolution
        if resolution is None:
            return {}
        return {
            "binding_ref": resolution.binding_ref,
            "connection_id": resolution.connection_id,
            "executor_id": resolution.executor_id,
            "provider_id": resolution.provider_id,
            "model_id": resolution.model_id,
            "auth_method": resolution.auth_method,
        }

    def _run_git(self, argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                argv,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(
                args=argv,
                returncode=-1,
                stdout="",
                stderr="timeout",
            )

    def _prepare_linked_worktree(
        self,
        task_id: str,
        root_path: Path,
        event_callback: ExecutorCallback | None,
    ) -> tuple[Path, str]:
        if self._repo_dir_explicit:
            return self._prepare_real_linked_worktree(
                task_id, root_path, event_callback
            )
        return self._prepare_test_worktree(
            task_id, root_path, event_callback
        )

    def _prepare_real_linked_worktree(self, task_id, root_path, event_callback):
        from .repository_preparation import prepare_linked_worktree
        return prepare_linked_worktree(
            task_id, root_path, event_callback,
            repo_dir_value=self._repo_dir, base_ref=self._base_ref,
        )

    def _prepare_test_worktree(
        self,
        task_id: str,
        root_path: Path,
        event_callback: ExecutorCallback | None,
    ) -> tuple[Path, str]:
        """Create a disposable test worktree when repo_dir is not set (unit-test mode)."""
        worktree = (root_path / task_id).resolve()
        if worktree.exists():
            import shutil
            shutil.rmtree(worktree)
        worktree.mkdir(parents=True, exist_ok=True)

        init_proc = self._run_git(
            ["git", "init", "-q"],
            cwd=worktree,
            timeout=10,
        )
        if init_proc.returncode != 0:
            raise ExecutorRuntimeError("test_worktree_git_init_failed")

        self._run_git(
            ["git", "config", "user.email", "test@provider-free.local"],
            cwd=worktree,
            timeout=5,
        )
        self._run_git(
            ["git", "config", "user.name", "Test Fixture"],
            cwd=worktree,
            timeout=5,
        )

        fixture_file = worktree / "fixture.txt"
        fixture_file.write_text("test fixture\n", encoding="utf-8")

        self._run_git(
            ["git", "add", "fixture.txt"],
            cwd=worktree,
            timeout=5,
        )
        self._run_git(
            ["git", "commit", "-q", "-m", "init: test fixture"],
            cwd=worktree,
            timeout=10,
        )

        head_proc = self._run_git(
            ["git", "rev-parse", "HEAD"],
            cwd=worktree,
            timeout=5,
        )
        base_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else ""

        return worktree, base_sha


def _is_path_contained(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _handoff_path(path: str) -> bool:
    try:
        Path(path).resolve().relative_to(Path(_HANDOFF_DIR).resolve())
        return True
    except (ValueError, OSError):
        return False


def _is_handoff_path(path: str) -> bool:
    return path.startswith(_HANDOFF_DIR + "/") or path == _HANDOFF_DIR


def _handoff_file_under_worktree(file_path: Path, worktree: Path) -> bool:
    """Return True iff file_path resolves to a real file strictly under worktree
    and under the executor-owned handoff directory, with no symlink traversal."""
    try:
        if file_path.is_symlink():
            return False
        real = file_path.resolve(strict=True)
        worktree_real = worktree.resolve()
        handoff_real = (worktree_real / _HANDOFF_DIR).resolve()
        try:
            real.relative_to(handoff_real)
        except ValueError:
            return False
        try:
            real.relative_to(worktree_real)
        except ValueError:
            return False
    except (OSError, RuntimeError):
        return False
    return True


def _handoff_file_size_ok(file_path: Path) -> tuple[bool, str]:
    if not file_path.exists():
        return False, "handoff_missing"
    if not file_path.is_file():
        return False, "handoff_not_regular_file"
    try:
        size = file_path.stat().st_size
    except OSError:
        return False, "handoff_stat_failed"
    if size == 0:
        return False, "handoff_empty"
    if size > _MAX_HANDOFF_BYTES:
        return False, f"handoff_oversized:{size}"
    return True, ""


def _validate_handoff_file(
    file_path: Path,
    worktree: Path,
    *,
    label: str,
) -> str:
    """Validate a bounded handoff file (plan.md or review.md).

    Checks (all must pass):
    - exists
    - not a symlink/junction
    - resolves under the executor-owned handoff directory
    - resolves under the shared worktree
    - regular file
    - non-empty
    - <= 128 KiB

    Returns '' on valid handoff, else a short failure reason prefixed with
    the ``label`` (e.g. ``plan_missing``, ``review_oversized``).
    """
    if not file_path.exists():
        return f"{label}_missing"
    if file_path.is_symlink():
        return f"{label}_symlink"
    if not _handoff_file_under_worktree(file_path, worktree):
        return f"{label}_workspace_escape"
    ok, reason = _handoff_file_size_ok(file_path)
    if not ok:
        safe = reason.replace("handoff_", f"{label}_")
        return safe
    return ""


def _validate_plan_handoff(plan_path: Path) -> str:
    """Return '' on valid plan handoff, else a short failure reason."""
    worktree = plan_path.parent.parent if plan_path.parent.name == _HANDOFF_DIR else plan_path.parent
    return _validate_handoff_file(plan_path, worktree, label="plan")


def _validate_review_handoff(review_path: Path) -> str:
    """Return '' on valid review handoff, else a short failure reason."""
    worktree = review_path.parent.parent if review_path.parent.name == _HANDOFF_DIR else review_path.parent
    return _validate_handoff_file(review_path, worktree, label="review")


def _handoff_digest(handoff_path: Path) -> str:
    if not handoff_path.is_file():
        return ""
    return hashlib.sha256(handoff_path.read_bytes()).hexdigest()


def _collect_product_diff(worktree: Path) -> tuple[dict[str, Any], ...]:
    """Collect tracked/untracked product changes inside ``worktree``,
    excluding the runtime handoff directory.

    Used by TaskExecutionService to snapshot the product diff before and
    after each role. A role that changes only ``.reverse-agent-handoff/**``
    will not affect the returned tuple; a role that changes any tracked or
    untracked non-handoff file will appear here.
    """
    return tuple(
        f
        for f in _collect_changed_files(worktree)
        if f.get("path") and not _is_handoff_path(f["path"])
    )


def _untracked_python_bytecode(worktree: Path) -> set[str]:
    """Identify only generated *untracked* Python bytecode, never tracked files.

    A tool that merely runs pytest can populate __pycache__ without making a
    product change. A tracked .pyc is not automatically discarded: Git records
    it as a deliberate repository artifact.
    """
    try:
        result = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard", "-z"],
            cwd=str(worktree), stdin=subprocess.DEVNULL, capture_output=True,
            timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()  # Unverified observations are not silently discarded.
    if result.returncode or len(result.stdout) > 4 * 1024 * 1024 or (
        result.stdout and not result.stdout.endswith(b"\x00")
    ):
        return set()
    # A staged deletion can leave a previously tracked bytecode file in the
    # worktree as "untracked" (git rm --cached). Such a path is still a real
    # tracked product change relative to HEAD and must remain in evidence.
    try:
        tracked_diff = subprocess.run(
            ["git", "diff", "--no-renames", "--name-only", "-z", "HEAD"],
            cwd=str(worktree), stdin=subprocess.DEVNULL, capture_output=True,
            timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if tracked_diff.returncode or len(tracked_diff.stdout) > 4 * 1024 * 1024 or (
        tracked_diff.stdout and not tracked_diff.stdout.endswith(b"\x00")
    ):
        return set()
    changed_from_head = {
        entry.decode("utf-8", errors="surrogateescape")
        for entry in tracked_diff.stdout.split(b"\x00") if entry
    }

    # Do not normalize backslashes: they are literal filename bytes on
    # POSIX. Rewriting them to "/" can collide with a different tracked path.
    candidates = (entry.decode("utf-8", errors="surrogateescape")
                  for entry in result.stdout.split(b"\x00") if entry)
    return {path for path in candidates
            if path not in changed_from_head
            and len(path.split("/")) >= 2 and path.split("/")[-2] == "__pycache__"
            and path.endswith((".pyc", ".pyo"))}


def _collect_final_product_files(worktree: Path) -> list[dict[str, Any]]:
    """Collect product edits, excluding handoffs and untracked bytecode.

    The generated bytecode filter is restricted to the untracked Git index
    view; tracked bytecode modifications remain visible evidence.
    """
    generated = _untracked_python_bytecode(worktree)
    return [
        f
        for f in _collect_changed_files(worktree)
        if f.get("path") and not _is_handoff_path(f["path"])
        and f["path"] not in generated
    ]


# ---------------------------------------------------------------------------
# JSON-line parsing with recursive redaction
# ---------------------------------------------------------------------------

_USAGE_LABEL_RE = re.compile(r"^[A-Za-z0-9._:/@-]{1,256}$")


def _extract_usage_observations(
    text: str,
    *,
    task_id: str,
    execution_id: str,
    role: str,
    fallback_model_id: str,
) -> list[dict[str, Any]]:
    """Extract only documented numeric usage before evidence redaction.

    The returned shape is deliberately closed: raw events and every
    unrecognized sibling field are discarded. Assistant-message totals take
    precedence over step-finish rows for the same message so an exported
    message and its parts cannot double-charge.
    """

    candidates: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            event = json.loads(stripped)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(event, dict):
            continue
        message = event.get("message")
        if isinstance(message, Mapping) and message.get("role") == "assistant":
            candidates.append(
                _usage_candidate(
                    message,
                    source_kind="assistant_message",
                    fallback_model_id=fallback_model_id,
                )
            )
            continue
        if event.get("role") == "assistant" and (
            "tokens" in event or "cost" in event
        ):
            candidates.append(
                _usage_candidate(
                    event,
                    source_kind="assistant_message",
                    fallback_model_id=fallback_model_id,
                )
            )
            continue
        part = event.get("part")
        if isinstance(part, Mapping) and str(part.get("type", "")).replace("_", "-") == "step-finish":
            candidates.append(
                _usage_candidate(
                    part,
                    source_kind="step_finish",
                    fallback_model_id=fallback_model_id,
                )
            )
            continue
        if str(event.get("type", "")).replace("_", "-") == "step-finish":
            candidates.append(
                _usage_candidate(
                    event,
                    source_kind="step_finish",
                    fallback_model_id=fallback_model_id,
                )
            )

    assistant_messages = {
        candidate["message_identity"]
        for candidate in candidates
        if candidate["source_kind"] == "assistant_message"
    }
    observations: list[dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in candidates:
        if (
            candidate["source_kind"] == "step_finish"
            and candidate["message_identity"] in assistant_messages
        ):
            continue
        identity_material = "|".join(
            (
                task_id,
                execution_id,
                role,
                candidate["source_kind"],
                candidate["source_id"],
            )
        )
        observation_id = "usage-" + hashlib.sha256(
            identity_material.encode("utf-8")
        ).hexdigest()
        if observation_id in seen:
            continue
        seen.add(observation_id)
        observations.append(
            {
                "observation_id": observation_id,
                "execution_id": execution_id,
                "role": _safe_usage_label(role, "executor"),
                "model_id": candidate["model_id"],
                "provider_id": candidate["provider_id"],
                "source_kind": candidate["source_kind"],
                "source_id": candidate["source_id"],
                "status": candidate["status"],
                "input_units": candidate.get("input_units"),
                "output_units": candidate.get("output_units"),
                "reasoning_units": candidate.get("reasoning_units"),
                "cache_read_units": candidate.get("cache_read_units"),
                "cache_write_units": candidate.get("cache_write_units"),
                "cost_micro_units": candidate.get("cost_micro_units"),
            }
        )
    return observations


def _safe_opencode_identity(value: Any, *, max_len: int = 128) -> str:
    """Return a clean bounded session/request identifier or empty string."""
    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_len or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return ""
    return cleaned


def _extract_opencode_identities(events_raw: Sequence[Mapping[str, Any]]) -> tuple[str, list[str]]:
    """Extract gateway-correlatable OpenCode sessionID and request IDs from JSON events."""
    session_id = ""
    request_ids: list[str] = []
    seen_rids: set[str] = set()
    for event in events_raw:
        if not isinstance(event, Mapping):
            continue
        containers: list[Mapping[str, Any]] = [event]
        for nested_key in ("part", "info", "properties"):
            nested = event.get(nested_key)
            if isinstance(nested, Mapping):
                containers.append(nested)
        for container in containers:
            if not session_id:
                for key in ("sessionID", "session_id"):
                    cand = _safe_opencode_identity(container.get(key))
                    if cand:
                        session_id = cand
                        break
            for key in ("request_id", "requestID", "rid"):
                rid = _safe_opencode_identity(container.get(key))
                if rid and rid not in seen_rids and len(request_ids) < 32:
                    seen_rids.add(rid)
                    request_ids.append(rid)
    return session_id, request_ids


def _usage_candidate(
    value: Mapping[str, Any],
    *,
    source_kind: str,
    fallback_model_id: str,
) -> dict[str, Any]:
    fallback_provider = fallback_model_id.split("/", 1)[0] if "/" in fallback_model_id else ""
    # Model provenance comes from the already validated executor binding, not
    # from child-controlled output fields that could masquerade as an ID.
    model_id = _safe_usage_label(fallback_model_id, "unknown")
    provider_id = _safe_usage_label(
        fallback_provider, "", allow_empty=True
    )
    message_raw = value.get("messageID", value.get("message_id", value.get("id", "")))
    message_identity = _hashed_usage_identity(message_raw, "msg")
    part_raw = value.get("id", value.get("partID", value.get("part_id", "")))
    part_identity = _hashed_usage_identity(part_raw, "part")
    numeric_public = {
        "source_kind": source_kind,
        "model_id": model_id,
        "provider_id": provider_id,
        "tokens": value.get("tokens") if isinstance(value.get("tokens"), Mapping) else None,
        "cost": value.get("cost"),
    }
    derived = hashlib.sha256(
        json.dumps(
            numeric_public, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    if not message_identity:
        message_identity = f"derived-{derived}"
    if source_kind == "assistant_message":
        source_id = message_identity
    else:
        if not part_identity:
            part_identity = f"derived-{derived}"
        source_id = f"{message_identity}:{part_identity}"
    metrics = _normalize_usage_metrics(value.get("tokens"), value.get("cost"))
    return {
        "source_kind": source_kind,
        "source_id": source_id,
        "message_identity": message_identity,
        "model_id": model_id,
        "provider_id": provider_id,
        **metrics,
    }


def _normalize_usage_metrics(tokens: Any, cost: Any) -> dict[str, Any]:
    unknown = {"status": "UNKNOWN"}
    if not isinstance(tokens, Mapping):
        return unknown
    cache = tokens.get("cache")
    if not isinstance(cache, Mapping):
        return unknown
    raw_metrics = {
        "input_units": tokens.get("input"),
        "output_units": tokens.get("output"),
        "reasoning_units": tokens.get("reasoning"),
        "cache_read_units": cache.get("read"),
        "cache_write_units": cache.get("write"),
    }
    if any(type(value) is not int or value < 0 for value in raw_metrics.values()):
        return unknown
    total_tokens = sum(raw_metrics.values())
    if cost is None:
        return {"status": "OBSERVED", **raw_metrics, "cost_micro_units": None}
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        return unknown
    try:
        decimal_cost = Decimal(str(cost))
    except (InvalidOperation, ValueError):
        return unknown
    if not decimal_cost.is_finite() or decimal_cost < 0:
        return unknown
    cost_micro_units = int(
        (decimal_cost * Decimal("1000000")).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
    # OpenCode reports 0 for uncatalogued/proxy models even when tokens > 0:
    # record NULL (unknown price) rather than a false confirmed $0.00.
    if cost_micro_units == 0 and total_tokens > 0:
        cost_micro_units = None
    return {"status": "OBSERVED", **raw_metrics, "cost_micro_units": cost_micro_units}


def _safe_usage_label(value: Any, fallback: str, *, allow_empty: bool = False) -> str:
    candidate = value if isinstance(value, str) else ""
    if (
        candidate
        and _USAGE_LABEL_RE.fullmatch(candidate)
        and "://" not in candidate
    ):
        return candidate
    if fallback and _USAGE_LABEL_RE.fullmatch(fallback) and "://" not in fallback:
        return fallback
    return "" if allow_empty else "unknown"


def _hashed_usage_identity(value: Any, prefix: str) -> str:
    """Return deterministic provenance without persisting child-supplied IDs."""

    if not isinstance(value, str) or not value or len(value) > 1024:
        return ""
    return f"{prefix}-" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _persist_usage_observations(
    store: Any,
    task_id: str,
    observations: list[dict[str, Any]],
) -> None:
    append = getattr(store, "append_usage_observation", None)
    if not callable(append):
        return
    for observation in observations:
        append(task_id, **observation)

def redact_event(event: dict[str, Any]) -> dict[str, Any]:
    """Recursively redact secret-like values from a parsed OpenCode JSON event."""
    return dict(_redact_recursively(event))


def _parse_json_lines(
    self: "OpenCodeExecutor", text: str
) -> tuple[list[dict[str, Any]], bool]:
    events: list[dict[str, Any]] = []
    malformed = False
    if not text:
        return events, False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except (json.JSONDecodeError, UnicodeDecodeError):
            malformed = True
            continue
        if isinstance(obj, dict):
            events.append(redact_event(obj))
    return events, malformed


def _build_executor_evidence(
    events: list[dict[str, Any]],
    *,
    exit_code: int,
    model_id: str,
) -> list[dict[str, Any]]:
    evidence: list[dict[str, Any]] = []
    seen = 0
    for event in events[:MAX_EVIDENCE_ITEMS]:
        if seen >= MAX_EVIDENCE_ITEMS:
            break
        t = event.get("type") or event.get("event") or event.get("kind") or "event"
        action = event.get("action") or event.get("tool") or event.get("command") or t
        status = "pass" if exit_code == 0 else "info"
        label = str(action)[:MAX_EVIDENCE_STRING_LEN]
        value = _bounded_value(event, MAX_EVIDENCE_STRING_LEN)
        detail = _bounded_summary(event, MAX_EVIDENCE_STRING_LEN)
        evidence.append({
            "category": "ExecutorAction",
            "label": label,
            "value": value,
            "status": status,
            "detail": detail,
        })
        seen += 1
    return evidence


def _bounded_value(event: dict[str, Any], limit: int) -> str:
    for key in ("path", "file", "command", "result", "message"):
        v = event.get(key)
        if v is not None:
            s = str(v)[:limit]
            return redact_secrets(s)
    part = event.get("part")
    if event.get("type") == "text" and isinstance(part, Mapping):
        text = part.get("text")
        if part.get("type") == "text" and isinstance(text, str):
            # OpenCode CLI text lives inside a typed part. Redact before
            # truncation so a boundary cannot hide the end of a secret pattern.
            return redact_secrets(text.replace("\x00", ""))[:limit]
    # A real provider error envelope carries a human reason even when stderr
    # is empty. Retain only the allowlisted name/code/message + numeric status
    # (one-level data) so body/headers/prompt/stack never enter durable
    # evidence. Non-error text/tool output never reaches this branch.
    ev_error = event.get("error")
    if event.get("type") in ("error", "session.error") or isinstance(ev_error, dict):
        payload = ev_error if isinstance(ev_error, dict) else event
        return _single_error_diagnostic(payload, limit)
    return ""


def _bounded_summary(event: dict[str, Any], limit: int) -> str:
    keys = ["type", "action", "tool", "status", "exit_code"]
    parts: list[str] = []
    for key in keys:
        v = event.get(key)
        if v is not None:
            parts.append("%s=%s" % (key, str(v)[:64]))
    return redact_secrets(" ".join(parts))[:limit]


# ---------------------------------------------------------------------------
# Emit executor evidence as events
# ---------------------------------------------------------------------------

def _emit_executor_evidence_events(
    callback: ExecutorCallback | None,
    task_id: str,
    execution_id: str,
    evidence: list[dict[str, Any]],
) -> None:
    """Emit executor action evidence items as bounded task events.

    Each evidence item becomes an EXECUTOR_FINISHED event with metadata
    carrying the redacted/bounded evidence fields. The task_service callback
    persists these as task events for readback.
    """
    for item in evidence[:MAX_EVIDENCE_ITEMS]:
        _emit(callback, task_id, {
            "type": "EXECUTOR_FINISHED",
            "title": "Executor action evidence",
            "description": str(item.get("label", ""))[:MAX_EVIDENCE_STRING_LEN],
            "metadata": {
                "execution_id": execution_id,
                "evidence_category": str(item.get("category", ""))[:64],
                "evidence_label": str(item.get("label", ""))[:MAX_EVIDENCE_STRING_LEN],
                "evidence_value": str(item.get("value", ""))[:MAX_EVIDENCE_STRING_LEN],
                "evidence_status": str(item.get("status", "info"))[:32],
            },
        })


def _persist_executor_evidence(
    store: Any,
    task_id: str,
    evidence: list[dict[str, Any]],
) -> None:
    """Persist executor action evidence directly to TaskStore.

    The executor has a store reference; use it to add bounded/redacted
    ExecutorAction evidence rows so the TaskStore readback contains
    tool/action proof even when task_service.py does not iterate over
    executor_evidence.
    """
    if store is None:
        return
    for item in evidence[:MAX_EVIDENCE_ITEMS]:
        try:
            store.add_evidence(
                task_id,
                category=str(item.get("category", "ExecutorAction")),
                label=str(item.get("label", ""))[:MAX_EVIDENCE_STRING_LEN],
                value=str(item.get("value", ""))[:MAX_EVIDENCE_STRING_LEN],
                status=str(item.get("status", "info"))[:32],
                detail=str(item.get("detail", ""))[:MAX_EVIDENCE_STRING_LEN],
                raw_json_digest="",
            )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Changed-file collection
# ---------------------------------------------------------------------------

def _artifact_file_is_safe(worktree: Path, path: Path) -> bool:
    try:
        relative = path.relative_to(worktree)
    except ValueError:
        return False
    from reverse_agent.executor_neutral.core import artifact_path_rule, _is_reparse_point
    if artifact_path_rule(relative.as_posix()):
        return False
    current = worktree
    for part in relative.parts:
        current = current / part
        try:
            if _is_reparse_point(current):
                return False
        except OSError:
            return False
    try:
        resolved = path.resolve()
        worktree_resolved = worktree.resolve()
    except OSError:
        return False
    try:
        resolved.relative_to(worktree_resolved)
    except ValueError:
        return False
    try:
        return path.is_file()
    except OSError:
        return False


def _collect_changed_files(worktree: Path) -> list[dict[str, Any]]:
    try:
        proc = subprocess.run(
            ["git", "diff", "--numstat", "HEAD"],
            cwd=str(worktree),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    files: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added, deleted, path = parts[0], parts[1], parts[2]
        fpath = worktree / path
        content_digest = ""
        try:
            if _artifact_file_is_safe(worktree, fpath):
                content_digest = hashlib.sha256(
                    fpath.read_bytes()
                ).hexdigest()
        except (OSError, UnicodeDecodeError):
            content_digest = ""
        files.append({
            "path": path,
            "status": "added" if added != "-" and deleted == "0" else "modified",
            "additions": 0 if added == "-" else int(added),
            "deletions": 0 if deleted == "-" else int(deleted),
            "diff_digest": "",
            "content_digest": content_digest,
        })
        seen_paths.add(path)

    try:
        untracked = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=str(worktree),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        for line in untracked.stdout.splitlines():
            path = line.strip()
            if not path or path in seen_paths:
                continue
            fpath = worktree / path
            adds, dels = _count_untracked_lines(fpath) if _artifact_file_is_safe(worktree, fpath) else (0, 0)
            content_digest = ""
            try:
                if _artifact_file_is_safe(worktree, fpath):
                    content_digest = hashlib.sha256(
                        fpath.read_bytes()
                    ).hexdigest()
            except (OSError, UnicodeDecodeError):
                content_digest = ""
            files.append({
                "path": path,
                "status": "added",
                "additions": adds,
                "deletions": dels,
                "diff_digest": "",
                "content_digest": content_digest,
            })
            seen_paths.add(path)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return files


def _count_untracked_lines(fpath: Path) -> tuple[int, int]:
    try:
        if fpath.is_symlink() or not fpath.exists():
            return 0, 0
        if _is_binary_file(fpath):
            return 1, 0
        text = fpath.read_text(encoding="utf-8", errors="replace")
        if not text:
            return 0, 0
        return len(text.splitlines()), 0
    except (OSError, UnicodeDecodeError):
        return 1, 0


def _is_binary_file(fpath: Path) -> bool:
    try:
        with fpath.open("rb") as fh:
            chunk = fh.read(8192)
        return b"\x00" in chunk
    except OSError:
        return True


# ---------------------------------------------------------------------------
# Exit classification
# ---------------------------------------------------------------------------

_PICK_ERROR_STR_MAX = 512


def _extract_error_payloads(events_raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Yield only real error payloads from event dicts.

    An event is a real provider error when ``type`` is ``error`` or
    ``session.error``, or when it carries a direct ``error`` mapping.
    For each matching event we return the full ``error`` mapping (or the
    event itself when ``error`` is not a dict). Both the outer whitelist
    fields and the inner ``data`` sub-dict remain attached so downstream
    helpers can scan both. Success text, tool output, and other non-error
    events are never scanned.
    """
    out: list[dict[str, Any]] = []
    for ev in events_raw:
        if not isinstance(ev, dict):
            continue
        ev_type = ev.get("type")
        is_error_event = ev_type in ("error", "session.error")
        ev_error = ev.get("error")
        has_error_dict = isinstance(ev_error, dict)
        if not is_error_event and not has_error_dict:
            continue
        if isinstance(ev_error, dict):
            payload = ev_error
        else:
            payload = ev
        out.append(payload)
    return out


def _pick_error_str(payload: dict[str, Any]) -> str:
    """Collect bounded, clearly-labeled strings from an error payload.

    We accept ``message``, ``msg``, ``code``, ``name`` keys at the top level
    plus one level down in ``data`` when present. Each field is truncated to
    ``_PICK_ERROR_STR_MAX`` characters so we never stringify arbitrary nested
    dicts (body, headers, prompt, etc.) by accident. All collected values
    are joined with a single space; order is top-level first then ``data``
    keys. Returns ``""`` when nothing usable is found.
    """
    if not isinstance(payload, dict):
        return ""
    direct_keys = ("message", "msg", "code", "name")
    parts: list[str] = []
    for k in direct_keys:
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            parts.append(v.strip()[:_PICK_ERROR_STR_MAX].lower())
    data = payload.get("data")
    if isinstance(data, dict):
        for k in direct_keys:
            v = data.get(k)
            if isinstance(v, str) and v.strip():
                parts.append(v.strip()[:_PICK_ERROR_STR_MAX].lower())
    return " ".join(parts)


def _pick_error_status(payload: dict[str, Any]) -> int | None:
    """Extract numeric HTTP statusCode/status_code from an error payload."""
    if not isinstance(payload, dict):
        return None
    for k in ("statusCode", "status_code", "status"):
        v = payload.get(k)
        if isinstance(v, int):
            return v
    data = payload.get("data")
    if isinstance(data, dict):
        for k in ("statusCode", "status_code", "status"):
            v = data.get(k)
            if isinstance(v, int):
                return v
    return None


# Allowlisted error-envelope fields retained in the bounded diagnostic. Body,
# response, headers, prompt, stack and hidden reasoning are deliberately absent
# so arbitrary nested dicts are never stringified into durable evidence.
_ERROR_DIAGNOSTIC_KEYS = ("name", "code", "message", "msg")

# Prohibited C0 control bytes (0x00-0x1f, including ESC) and DEL (0x7f) are
# stripped from diagnostics before redaction so a control byte cannot split a
# secret pattern or survive into durable evidence; printable text is preserved.
_ERROR_DIAGNOSTIC_CONTROL_BYTES = re.compile(r"[\x00-\x1f\x7f]")


def _single_error_diagnostic(payload: Any, limit: int) -> str:
    """Build a bounded, allowlisted, redacted diagnostic from one error payload.

    Only ``name``/``code``/``message``/``msg`` and the numeric HTTP status are
    retained, including one level down in a ``data`` sub-dict. Body, response,
    headers, prompt, stack, hidden reasoning and arbitrary nested dicts are
    never stringified. Prohibited C0/ESC/DEL control bytes are stripped before
    redaction so a control byte cannot split a secret pattern or survive into
    durable evidence; secrets are then redacted BEFORE truncation so a boundary
    cannot hide the end of a secret pattern. Returns ``""`` when no allowlisted
    field carries a usable value.
    """
    if not isinstance(payload, Mapping):
        return ""
    parts: list[str] = []
    for key in _ERROR_DIAGNOSTIC_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            parts.append("%s=%s" % (key, value.strip()))
    status = _pick_error_status(payload)
    if status is not None:
        parts.append("status=%d" % status)
    data = payload.get("data")
    if isinstance(data, Mapping):
        for key in _ERROR_DIAGNOSTIC_KEYS:
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                parts.append("%s=%s" % (key, value.strip()))
    if not parts:
        return ""
    joined = " ".join(parts)
    sanitized = _ERROR_DIAGNOSTIC_CONTROL_BYTES.sub("", joined)
    return redact_secrets(sanitized)[:limit]


def _bounded_error_diagnostic(events_raw: list[dict[str, Any]]) -> str:
    """Return the first bounded sanitized diagnostic from real error envelopes.

    Scans only real provider error payloads (``type`` ``error`` /
    ``session.error`` or a direct ``error`` mapping) via the existing
    ``_extract_error_payloads`` helper, so non-error text or tool output
    mentioning network/auth terms never contributes. Returns ``""`` when no
    real error payload carries an allowlisted field.
    """
    for payload in _extract_error_payloads(events_raw):
        diag = _single_error_diagnostic(payload, MAX_EVIDENCE_STRING_LEN)
        if diag:
            return diag
    return ""


def _has_provider_quota_limit(payload: dict[str, Any]) -> bool:
    """True only when a structured message carries the exact ZCode quota prefix.

    The prefix must start the ``message``/``msg`` field at the top level or one
    level down in ``data``. Negated wording, and prose that merely quotes the
    message, are not capacity evidence.
    """
    if not isinstance(payload, dict):
        return False
    fields = [payload.get("message"), payload.get("msg")]
    data = payload.get("data")
    if isinstance(data, dict):
        fields += [data.get("message"), data.get("msg")]
    return any(_PROVIDER_QUOTA_LIMIT_RE.match(value)
               for value in fields if isinstance(value, str))


def _classify_exit(
    self: "OpenCodeExecutor",
    exit_code: int,
    events_raw: list[dict[str, Any]],
) -> str:
    if exit_code in (127, 126):
        return "cli_unavailable"
    if exit_code in (124, 137, 143):
        return "timeout"
    from .model_availability import EXECUTOR_TERMINATED, external_termination
    if external_termination(exit_code):
        return EXECUTOR_TERMINATED
    for payload in _extract_error_payloads(events_raw):
        status = _pick_error_status(payload)
        text = _pick_error_str(payload)
        # Preserve explicit entitlement reasons before generic HTTP/auth
        # classes: downstream capability profiles exclude these failures.
        from .model_availability import availability_error
        marker = availability_error(text)
        if marker:
            return "MODEL_UNAVAILABLE:" + marker
        # Explicit refusal is willingness evidence, even when the provider
        # also supplies an HTTP/auth/quota/overload fallback description.
        if _POLICY_ERROR_RE.search(text):
            return "policy_refusal"

        if status is not None:
            if status == 429:
                if _QUOTA_EXHAUSTED_RE.search(text):
                    return "quota_exhausted"
                return "api_error_429"
            # HTTP 402 Payment Required is a billing answer, never a rate limit:
            # the upstream account has no credits left to pay for the call.
            if status == 402:
                return "quota_exhausted"
            if status in (401, 403):
                # One-api/new-api gateways answer an exhausted balance with 403 (#1533):
                # a quota answer reroutes, an auth failure does not.
                if _GATEWAY_BALANCE_EXHAUSTED_RE.search(text):
                    return "quota_exhausted"
                return "auth_provider_route_failure"
            if status in (503, 529):
                return "provider_overloaded"

        # A provider-side quota limit is capacity, not account exhaustion and not
        # capability evidence: it keeps the goal blocked, starts no shared
        # connection hold, and is excluded from capability profiles.
        if _has_provider_quota_limit(payload):
            return "provider_quota_limit"

        if _QUOTA_EXHAUSTED_RE.search(text):
            return "quota_exhausted"
        from .model_availability import provider_rate_limit_reply
        if provider_rate_limit_reply(text):
            return "api_error_429"
        if _AUTH_ERROR_RE.search(text):
            return "auth_provider_route_failure"
        if _OVERLOAD_ERROR_RE.search(text):
            return "provider_overloaded"
        if _NETWORK_ERROR_RE.search(text):
            return "network_provider_failure"
        if (_MODEL_UNAVAILABLE_RE.search(text)
                or "model" in text and ("not found" in text or "unavailable" in text)):
            return "model_provider_unavailable"

    return "executor_nonzero"


# Only the affirmative balance answers of one-api/new-api style gateways turn a 401/403
# into a quota answer; permission wording or a negated quota phrase stays an auth failure.
_GATEWAY_BALANCE_EXHAUSTED_RE = re.compile(
    r"\bfailed\s+to\s+pre-?consume\s+quota\b|\binsufficient[_ ](?:user[_ ])?(?:quota|balance)\b",
    re.IGNORECASE)

_QUOTA_EXHAUSTED_RE = re.compile(
    r"\b(quota[_ -]*(?:exhausted|depleted|used[_ -]?up|fully[_ -]?consumed)|"
    r"code\s*quota[_ -]?exhausted|"
    r"insufficient[_ -]?quota|"
    r"quota\s+has\s+been\s+exhausted|"
    r"quota\s+is\s+exhausted|"
    r"quota\s+was\s+exhausted|"
    r"usage[_ -]?limit[_ -]?reached|"
    # A used-up token/coding plan answers HTTP 429 like a rate limit, but it
    # does not recover in seconds (#1497).
    r"(?:plan\s+)?entitlement\s+(?:is\s+|has\s+been\s+)?exhausted|"
    r"plan\s+(?:is\s+|has\s+been\s+)?exhausted|"
    # Billing answers are exhaustion too, not a rate limit: OpenRouter answers
    # 402 "Insufficient credits", WorkBuddy answers 429 "Credits exhausted".
    # Wording that names credits or a balance is the signal; a bare 429 stays a
    # rate limit (#1525).
    r"insufficient[_ -]?credits?|"
    r"credits?[_ -]?(?:exhausted|exceeded|depleted|used[_ -]?up|spent|gone|lacking|insufficient)|"
    r"exhausted[_ -]?credits?|"
    r"(?:out\s+of|ran\s+out\s+of|not\s+enough|no)\s+credits?|"
    r"credits?\s+(?:are\s+|is\s+|have\s+been\s+|has\s+been\s+)?(?:exhausted|depleted|exceeded|used\s+up|spent|gone|empty)|"
    r"insufficient[_ -]?balance|"
    r"balance\s+(?:is\s+|has\s+been\s+)?(?:insufficient|exhausted|depleted|too\s+low))\b",
    re.IGNORECASE,
)
# One exact structured message names a provider-side quota limit. Only that
# prefix counts, so generic quota wording, negations and descriptive text that
# quotes it never classify as a provider capacity limit.
_PROVIDER_QUOTA_LIMIT_RE = re.compile(
    r"\AzCode\s+did\s+not\s+stream\s*:\s*exceed\s+quota\s+limit\b",
    re.IGNORECASE,
)
_AUTH_ERROR_RE = re.compile(
    r"\b(invalid[_ -]?api[_ -]?key|authentication[_ -]?error|auth(?:entication|orization)?[_ -]?failed|"
    r"unauthorized|forbidden|api[_ -]?key[_ -]?invalid|missing[_ -]?api[_ -]?key)\b",
    re.IGNORECASE,
)
_OVERLOAD_ERROR_RE = re.compile(
    r"\b(overloaded|server[_ -]?is[_ -]?busy|at[_ -]?capacity|service[_ -]?unavailable)\b",
    re.IGNORECASE,
)
_POLICY_ERROR_RE = re.compile(
    r"\b(policy[_ -]?refusal|content[_ -]?policy[_ -]?violation|content[_ -]?filter)\b",
    re.IGNORECASE,
)
_NETWORK_ERROR_RE = re.compile(
    r"\b(network[_ -]?error|connection[_ -]?(?:failed|refused|reset|timeout)|dns[_ -]?(?:failure|error|unreachable)|"
    r"socket[_ -]?timeout|connection[_ -]?aborted|"
    # Explicit POSIX socket errno codes that name the same conditions as the
    # intent-level alternatives above. Only these exact codes are recognised so
    # a generic HTTP 502 with no reset signal never reclassifies as network.
    r"econnreset|econnrefused|econnaborted|etimedout)\b",
    re.IGNORECASE,
)
_MODEL_UNAVAILABLE_RE = re.compile(
    r"\b(model[_ -]?not[_ -]?(?:found|available|supported)|model[_ -]?unavailable|invalid[_ -]?model|model[_ -]?does[_ -]?not[_ -]?exist)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Emit helper
# ---------------------------------------------------------------------------

MAX_PROGRESS_EVENTS = 300
PROGRESS_TEXT_INTERVAL_SECONDS = 5.0
_PROGRESS_TARGET_KEYS = ("filePath", "path", "file", "command", "pattern", "url", "query", "description")
# Control bytes inside a secret could split a redaction pattern; drop them first.
_PROGRESS_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_PROGRESS_TOOL_KINDS = {
    "read": "READ", "list": "READ", "ls": "READ",
    "grep": "SEARCH", "glob": "SEARCH", "search": "SEARCH", "codesearch": "SEARCH", "websearch": "SEARCH",
    "edit": "EDIT", "write": "EDIT", "patch": "EDIT", "multiedit": "EDIT", "apply_patch": "EDIT",
    "bash": "COMMAND", "shell": "COMMAND",
}


def progress_activity_kind(summary: Mapping[str, str]) -> str:
    """The run read-model category for one live summary (unknown tools are planning steps)."""
    if summary.get("kind") == "error":
        return "BLOCKED"
    return _PROGRESS_TOOL_KINDS.get(str(summary.get("tool", "")).lower(), "PLAN")


def progress_summary(event: Any) -> dict[str, str] | None:
    """One public line for a live OpenCode JSON event, or None to skip it.

    Only the tool name, a short target, a short text excerpt or an allowlisted
    error diagnostic leave the process; tool output and file contents never do.
    """
    if not isinstance(event, Mapping):
        return None
    kind = event.get("type")
    part = event.get("part") if isinstance(event.get("part"), Mapping) else {}
    if kind == "tool_use":
        tool = part.get("tool") or event.get("tool") or event.get("name")
        if not isinstance(tool, str) or not tool:
            return None
        state = part.get("state") if isinstance(part.get("state"), Mapping) else {}
        tool_input = state.get("input") if isinstance(state.get("input"), Mapping) else (
            event.get("input") if isinstance(event.get("input"), Mapping) else {})
        target = next((tool_input[key] for key in _PROGRESS_TARGET_KEYS
                       if isinstance(tool_input.get(key), str) and tool_input[key].strip()), "")
        if not target and isinstance(state.get("title"), str):
            target = state["title"]
        target = redact_secrets(" ".join(_PROGRESS_CONTROL.sub("", str(target)).split()))[:160]
        return {"kind": "tool", "tool": tool[:40], "target": target,
                "text": f"{tool[:40]} {target}".strip()}
    if kind == "text":
        text = part.get("text") if part.get("type") == "text" else None
        if not isinstance(text, str) or not text.strip():
            return None
        excerpt = redact_secrets(" ".join(_PROGRESS_CONTROL.sub("", text).split()))[:200]
        return {"kind": "text", "tool": "", "target": "", "text": excerpt}
    error = event.get("error")
    if kind in ("error", "session.error") or isinstance(error, Mapping):
        payload = error if isinstance(error, Mapping) else event
        message = _single_error_diagnostic(payload, 240)
        return {"kind": "error", "tool": "", "target": "", "text": message or "error"}
    return None


def _progress_sink(
    callback: ExecutorCallback | None,
    task_id: str,
    *,
    execution_id: str,
    role: str,
) -> Callable[[bytes], None] | None:
    """Bounded live EXECUTOR_PROGRESS events; final evidence is still built at exit."""
    if callback is None:
        return None
    state = {"count": 0, "last_text": 0.0}
    guard = threading.Lock()

    def sink(line: bytes) -> None:
        try:
            event = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            return
        summary = progress_summary(event)
        if summary is None:
            return
        with guard:
            if state["count"] >= MAX_PROGRESS_EVENTS:
                return
            now = time.monotonic()
            if summary["kind"] == "text":
                if now - state["last_text"] < PROGRESS_TEXT_INTERVAL_SECONDS:
                    return
                state["last_text"] = now
            state["count"] += 1
        _emit(callback, task_id, {
            "type": "EXECUTOR_PROGRESS", "title": "OpenCode",
            "description": summary["text"],
            "metadata": {"executor_kind": "opencode", "execution_id": execution_id, "role": role,
                         "progress_kind": summary["kind"], "tool": summary["tool"],
                         "target": summary["target"],
                         "activity_kind": progress_activity_kind(summary)},
        })

    return sink


def _emit(
    callback: ExecutorCallback | None,
    task_id: str,
    event: dict[str, Any],
) -> None:
    if callback is None:
        return
    try:
        callback(task_id, event)
    except Exception:
        pass


# Bind the instance methods that use `self` for compatibility with existing
# test code that calls `executor._parse_json_lines(text)` and
# `executor._classify_exit(exit_code, events)`.
OpenCodeExecutor._parse_json_lines = _parse_json_lines
OpenCodeExecutor._classify_exit = _classify_exit
