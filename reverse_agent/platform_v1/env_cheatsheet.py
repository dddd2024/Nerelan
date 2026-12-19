"""Ultra-short per-scenario environment cheatsheets (<=25 lines, secret-blocked)."""

from __future__ import annotations

import re
from pathlib import Path

CHEATSHEET_DIR_NAME = ".nerelan_cheatsheets"
MAX_LINES = 25
_SCENARIO_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")

_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{12,}"),
    re.compile(r"(?i)(?:['\"])?[A-Z0-9_]*(?:API_KEY|ACCESS_TOKEN|SECRET_KEY|CLIENT_SECRET|AUTH_TOKEN|PRIVATE_KEY|PASSWORD|PASSWD|TOKEN)(?:['\"])?\s*[:=]\s*['\"]?[^\s'\"]+"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)


def contains_secret(text: str) -> bool:
    """Return True if text appears to contain an API key, token, password or private key."""
    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)


def _validate_scenario(scenario: str) -> str:
    if not isinstance(scenario, str) or not _SCENARIO_RE.fullmatch(scenario):
        raise ValueError("invalid_cheatsheet_scenario")
    return scenario


def _validate_content(content: str) -> str:
    if not isinstance(content, str):
        raise ValueError("invalid_cheatsheet_content")
    normalized = content.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    lines = normalized.splitlines() if normalized else []
    if len(lines) > MAX_LINES:
        raise ValueError(f"cheatsheet_exceeds_{MAX_LINES}_lines")
    if contains_secret(normalized):
        raise ValueError("secret_content_blocked")
    return "\n".join(lines) + ("\n" if lines else "")


def write_cheatsheet(root: str | Path, scenario: str, content: str) -> Path:
    """Write a safe per-scenario cheatsheet (<=25 lines, zero secrets)."""
    name = _validate_scenario(scenario)
    clean = _validate_content(content)
    folder = Path(root).resolve() / CHEATSHEET_DIR_NAME
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{name}.md"
    target.write_text(clean, encoding="utf-8")
    return target


def read_cheatsheet(root: str | Path, scenario: str) -> str | None:
    """Read a per-scenario cheatsheet, re-checking line cap and secret guard on read."""
    name = _validate_scenario(scenario)
    target = Path(root).resolve() / CHEATSHEET_DIR_NAME / f"{name}.md"
    if not target.is_file() or target.is_symlink():
        return None
    raw = target.read_text(encoding="utf-8", errors="replace")
    return _validate_content(raw)
