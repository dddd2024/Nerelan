"""Keep adapter diagnostic redaction independent of provider transports."""

from __future__ import annotations

import re
from typing import Any

MAX_EVIDENCE_STRING_LEN = 250
MAX_EVIDENCE_DEPTH = 6
MAX_EVIDENCE_TOTAL_BYTES = 64 * 1024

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


def redact_event(event: dict[str, Any]) -> dict[str, Any]:
    """Recursively redact secret-like values from a parsed executor event."""
    return dict(_redact_recursively(event))


def public_text(value: Any, limit: int = 4096) -> str:
    if not isinstance(value, str):
        return ""
    # Apply the native CLI redactions to the whole bounded frame before clipping it.
    value = re.sub(r"(?im)\bauthorization\s*:\s*[^\r\n]*", "Authorization: [REDACTED]", value)
    value = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", value)
    value = re.sub(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", "[REDACTED EMAIL]", value)
    return redact_secrets(value).replace("\x00", "").encode("utf-8")[:limit].decode(
        "utf-8", errors="ignore"
    )
