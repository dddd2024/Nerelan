"""OpenCode account auth proxy and auth-list probe helpers (R-A2 split of #1575)."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Mapping, Sequence


def _oe() -> Any:
    from . import opencode_executor as oe

    return oe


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
) -> _oe().ManagedOpenCodeServer:
    """Start the provider-owned OAuth surface with bounded non-secret env.

    Default plugins remain enabled because the official OpenAI OAuth method is
    supplied by OpenCode. Update, models-fetch, LSP-download and Claude import
    side effects stay disabled. No provider token or credential value is copied
    into the child environment.
    """

    cli_path, is_cmd = _oe().resolve_opencode_cli(exe=opencode_exe)
    child_env: dict[str, str] = {}
    for key in _oe()._ACCOUNT_AUTH_ENV_ALLOWLIST:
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
    return _oe().start_managed_server(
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
        if not _oe()._SAFE_PROVIDER_ID_RE.match(pid):
            continue
        if pid in result:
            continue
        auth_type = _extract_value(entry, ("authType", "auth_type", "type", "kind"))
        if not auth_type or not isinstance(auth_type, str):
            auth_type = "unknown"
        else:
            auth_type = auth_type.strip() or "unknown"
        if auth_type.lower() not in _oe()._ALLOWED_AUTH_TYPES:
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
        exact member of _oe()._ALLOWED_AUTH_TYPES (case-insensitive match,
        stored lowercase).
      - All preceding tokens joined by a single space form the candidate
        provider label; it must exactly match the safe identifier regex
        _oe()._SAFE_PROVIDER_ID_RE. No slugification, no case guessing, no
        space-to-hyphen replacement, no fuzzy matching.
      - Headers ("Credentials ..."), file paths, total-count lines,
        environment sections, empty lines, and unrecognized lines are
        silently ignored.
      - No raw stdout, credential path, or CLI decoration is persisted
        or returned.
    """
    result: dict[str, str] = {}
    cleaned = _oe()._ANSI_ESCAPE_RE.sub("", stdout)
    for raw_line in cleaned.splitlines():
        line = _oe()._TERMINAL_GLYPHS_RE.sub("", raw_line).strip()
        if not line:
            continue
        tokens = line.split()
        if len(tokens) < 2:
            continue
        raw_auth_type = tokens[-1]
        auth_type = _oe()._AUTH_TYPE_TOKEN_STRIP_RE.sub("", raw_auth_type).lower()
        if not auth_type:
            continue
        if auth_type not in _oe()._ALLOWED_AUTH_TYPES:
            continue
        provider_label = " ".join(tokens[:-1]).strip()
        if not provider_label:
            continue
        if not _oe()._SAFE_PROVIDER_ID_RE.match(provider_label):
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
    subprocess_run: _oe().Callable[..., subprocess.CompletedProcess[str]] | None = None,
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
        cli_path, _is_cmd = _oe().resolve_opencode_cli(exe=opencode_exe)
    except _oe().ExecutorRuntimeError:
        return {}
    child_env: dict[str, str] = {}
    for key in ("PATH", "SystemRoot"):
        value = os.environ.get(key)
        if isinstance(value, str) and value:
            child_env[key] = value
    child_env.update(_oe()._AUTH_PROBE_ENV)
    for args in (_oe()._AUTH_LIST_COMMANDS, _oe()._AUTH_LS_COMMANDS):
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
