"""OpenCode handoff validation, usage extraction, evidence, and diagnostics (R-A2 split of #1575)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence


def _oe() -> Any:
    from . import opencode_executor as oe

    return oe


def _handoff_file_under_worktree(file_path: Path, worktree: Path) -> bool:
    """Return True iff file_path resolves to a real file strictly under worktree
    and under the executor-owned handoff directory, with no symlink traversal."""
    try:
        if file_path.is_symlink():
            return False
        real = file_path.resolve(strict=True)
        worktree_real = worktree.resolve()
        handoff_real = (worktree_real / _oe()._HANDOFF_DIR).resolve()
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
    if size > _oe()._MAX_HANDOFF_BYTES:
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
    worktree = plan_path.parent.parent if plan_path.parent.name == _oe()._HANDOFF_DIR else plan_path.parent
    return _validate_handoff_file(plan_path, worktree, label="plan")


def _validate_review_handoff(review_path: Path) -> str:
    """Return '' on valid review handoff, else a short failure reason."""
    worktree = review_path.parent.parent if review_path.parent.name == _oe()._HANDOFF_DIR else review_path.parent
    return _validate_handoff_file(review_path, worktree, label="review")


def _handoff_digest(handoff_path: Path) -> str:
    if not handoff_path.is_file():
        return ""
    return _oe().hashlib.sha256(handoff_path.read_bytes()).hexdigest()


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
        for f in _oe()._collect_changed_files(worktree)
        if f.get("path") and not _oe()._is_handoff_path(f["path"])
    )


def _untracked_python_bytecode(worktree: Path) -> set[str]:
    """Identify only generated *untracked* Python bytecode, never tracked files.

    A tool that merely runs pytest can populate __pycache__ without making a
    product change. A tracked .pyc is not automatically discarded: Git records
    it as a deliberate repository artifact.
    """
    try:
        result = _oe().subprocess.run(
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
        tracked_diff = _oe().subprocess.run(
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
        for f in _oe()._collect_changed_files(worktree)
        if f.get("path") and not _oe()._is_handoff_path(f["path"])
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
        observation_id = "usage-" + _oe().hashlib.sha256(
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
    derived = _oe().hashlib.sha256(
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
        decimal_cost = _oe().Decimal(str(cost))
    except (_oe().InvalidOperation, ValueError):
        return unknown
    if not decimal_cost.is_finite() or decimal_cost < 0:
        return unknown
    cost_micro_units = int(
        (decimal_cost * _oe().Decimal("1000000")).quantize(
            _oe().Decimal("1"), rounding=_oe().ROUND_HALF_UP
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
    return f"{prefix}-" + _oe().hashlib.sha256(value.encode("utf-8")).hexdigest()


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
    return dict(_oe()._redact_recursively(event))


def _parse_json_lines(
    self: "_oe().OpenCodeExecutor", text: str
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
    for event in events[:_oe().MAX_EVIDENCE_ITEMS]:
        if seen >= _oe().MAX_EVIDENCE_ITEMS:
            break
        t = event.get("type") or event.get("event") or event.get("kind") or "event"
        action = event.get("action") or event.get("tool") or event.get("command") or t
        status = "pass" if exit_code == 0 else "info"
        label = str(action)[:_oe().MAX_EVIDENCE_STRING_LEN]
        value = _bounded_value(event, _oe().MAX_EVIDENCE_STRING_LEN)
        detail = _bounded_summary(event, _oe().MAX_EVIDENCE_STRING_LEN)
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
            return _oe().redact_secrets(s)
    part = event.get("part")
    if event.get("type") == "text" and isinstance(part, Mapping):
        text = part.get("text")
        if part.get("type") == "text" and isinstance(text, str):
            # OpenCode CLI text lives inside a typed part. Redact before
            # truncation so a boundary cannot hide the end of a secret pattern.
            return _oe().redact_secrets(text.replace("\x00", ""))[:limit]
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
    return _oe().redact_secrets(" ".join(parts))[:limit]


# ---------------------------------------------------------------------------
# Emit executor evidence as events
# ---------------------------------------------------------------------------

def _emit_executor_evidence_events(
    callback: _oe().ExecutorCallback | None,
    task_id: str,
    execution_id: str,
    evidence: list[dict[str, Any]],
) -> None:
    """Emit executor action evidence items as bounded task events.

    Each evidence item becomes an EXECUTOR_FINISHED event with metadata
    carrying the redacted/bounded evidence fields. The task_service callback
    persists these as task events for readback.
    """
    for item in evidence[:_oe().MAX_EVIDENCE_ITEMS]:
        _emit(callback, task_id, {
            "type": "EXECUTOR_FINISHED",
            "title": "Executor action evidence",
            "description": str(item.get("label", ""))[:_oe().MAX_EVIDENCE_STRING_LEN],
            "metadata": {
                "execution_id": execution_id,
                "evidence_category": str(item.get("category", ""))[:64],
                "evidence_label": str(item.get("label", ""))[:_oe().MAX_EVIDENCE_STRING_LEN],
                "evidence_value": str(item.get("value", ""))[:_oe().MAX_EVIDENCE_STRING_LEN],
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
    for item in evidence[:_oe().MAX_EVIDENCE_ITEMS]:
        try:
            store.add_evidence(
                task_id,
                category=str(item.get("category", "ExecutorAction")),
                label=str(item.get("label", ""))[:_oe().MAX_EVIDENCE_STRING_LEN],
                value=str(item.get("value", ""))[:_oe().MAX_EVIDENCE_STRING_LEN],
                status=str(item.get("status", "info"))[:32],
                detail=str(item.get("detail", ""))[:_oe().MAX_EVIDENCE_STRING_LEN],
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
        proc = _oe().subprocess.run(
            ["git", "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--raw", "--numstat", "-z", "HEAD", "--"],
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
    # With -z both raw status and numstat use the literal UTF-8 path.
    # A modification that only inserts lines is still a modification.
    records = iter(proc.stdout.split("\0"))
    statuses = {}
    for line in records:
        if line.startswith(":"):
            statuses[next(records, "")] = {"A": "added", "D": "deleted"}.get(line.rsplit(" ", 1)[-1], "modified")
            continue
        parts = line.split("\t", 2)
        if len(parts) < 3:
            continue
        added, deleted, path = parts[0], parts[1], parts[2]
        fpath = worktree / path
        content_digest = ""
        try:
            if _artifact_file_is_safe(worktree, fpath):
                content_digest = _oe().hashlib.sha256(
                    fpath.read_bytes()
                ).hexdigest()
        except (OSError, UnicodeDecodeError):
            content_digest = ""
        files.append({
            "path": path,
            "status": statuses.get(path, "modified"),
            "additions": 0 if added == "-" else int(added),
            "deletions": 0 if deleted == "-" else int(deleted),
            "diff_digest": "",
            "content_digest": content_digest,
        })
        seen_paths.add(path)

    try:
        untracked = _oe().subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard", "-z"],
            cwd=str(worktree),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        for path in untracked.stdout.split("\0"):
            if not path or path in seen_paths:
                continue
            fpath = worktree / path
            adds, dels = _count_untracked_lines(fpath) if _artifact_file_is_safe(worktree, fpath) else (0, 0)
            content_digest = ""
            try:
                if _artifact_file_is_safe(worktree, fpath):
                    content_digest = _oe().hashlib.sha256(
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
    return _oe().redact_secrets(sanitized)[:limit]


def _bounded_error_diagnostic(events_raw: list[dict[str, Any]]) -> str:
    """Return the first bounded sanitized diagnostic from real error envelopes.

    Scans only real provider error payloads (``type`` ``error`` /
    ``session.error`` or a direct ``error`` mapping) via the existing
    ``_extract_error_payloads`` helper, so non-error text or tool output
    mentioning network/auth terms never contributes. Returns ``""`` when no
    real error payload carries an allowlisted field.
    """
    for payload in _extract_error_payloads(events_raw):
        diag = _single_error_diagnostic(payload, _oe().MAX_EVIDENCE_STRING_LEN)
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
    self: "_oe().OpenCodeExecutor",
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
        from .model_availability import provider_access_failure, provider_rate_limit_reply
        if provider_rate_limit_reply(text):
            return "api_error_429"
        if denial := provider_access_failure(payload):
            return denial
        if _AUTH_ERROR_RE.search(text):
            return "auth_provider_route_failure"
        if _OVERLOAD_ERROR_RE.search(text):
            return "provider_overloaded"
        if _NETWORK_ERROR_RE.search(text):
            return "network_provider_failure"
        if (_MODEL_UNAVAILABLE_RE.search(text)
                or (_MODEL_WORD.search(text) and ("not found" in text or "unavailable" in text))):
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
_AUTH_ERROR_RE = _oe().provider_error_pattern(
    r"invalid[_ -]?api[_ -]?key|authentication[_ -]?error|auth(?:entication|orization)?[_ -]?failed|"
    r"unauthorized|forbidden|api[_ -]?key[_ -]?invalid|missing[_ -]?api[_ -]?key")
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
_MODEL_WORD = _oe().provider_error_pattern("model")
_MODEL_UNAVAILABLE_RE = _oe().provider_error_pattern(
    r"model[_ -]?not[_ -]?(?:found|available|supported)|model[_ -]?unavailable|"
    r"invalid[_ -]?model|model[_ -]?does[_ -]?not[_ -]?exist")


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
        target = _oe().redact_secrets(" ".join(_PROGRESS_CONTROL.sub("", str(target)).split()))[:160]
        return {"kind": "tool", "tool": tool[:40], "target": target,
                "text": f"{tool[:40]} {target}".strip()}
    if kind == "text":
        text = part.get("text") if part.get("type") == "text" else None
        if not isinstance(text, str) or not text.strip():
            return None
        excerpt = _oe().redact_secrets(" ".join(_PROGRESS_CONTROL.sub("", text).split()))[:200]
        return {"kind": "text", "tool": "", "target": "", "text": excerpt}
    error = event.get("error")
    if kind in ("error", "session.error") or isinstance(error, Mapping):
        payload = error if isinstance(error, Mapping) else event
        message = _single_error_diagnostic(payload, 240)
        return {"kind": "error", "tool": "", "target": "", "text": message or "error"}
    return None


def _progress_sink(
    callback: _oe().ExecutorCallback | None,
    task_id: str,
    *,
    execution_id: str,
    role: str,
) -> Callable[[bytes], None] | None:
    """Bounded live EXECUTOR_PROGRESS events; final evidence is still built at exit."""
    if callback is None:
        return None
    state = {"count": 0, "last_text": 0.0}
    guard = _oe().threading.Lock()

    def sink(line: bytes) -> None:
        try:
            event = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            return
        summary = progress_summary(event)
        if summary is None:
            return
        with guard:
            if state["count"] >= _oe().MAX_PROGRESS_EVENTS:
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
    callback: _oe().ExecutorCallback | None,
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
_oe().OpenCodeExecutor._parse_json_lines = _parse_json_lines
_oe().OpenCodeExecutor._classify_exit = _classify_exit
