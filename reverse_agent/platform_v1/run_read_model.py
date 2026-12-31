"""Agent Runs: a bounded read model derived from TaskStore truth.

The module has no runtime state machine and never writes to either store. It
projects only persisted task/event fields and a deliberately small durable-run
observation. Raw logs and unrestricted event metadata never cross this boundary.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import re
import sqlite3
from typing import Any, Callable, Mapping, Sequence

from .control_store import PlatformControlStore
from .nerelan_answer import answer_tables
from .run_store import TaskStore, TaskStoreError, normalize_task_event_type, server_tool_phase

MAX_RUNS = 100
MAX_ACTIVITY = 5
MAX_DETAIL_EVENTS = 100
STALE_AFTER_SECONDS = 600

BACKEND_STATUS_TO_FRONTEND_STATE: dict[str, str] = {
    "QUEUED": "WAITING_FOR_OWNER",
    "QUOTA_WAIT": "QUOTA_WAIT",
    "PREPARING_WORKSPACE": "RUNNING",
    "RUNNING": "RUNNING",
    "RUNNING_FIXTURE": "RUNNING",
    "VALIDATING": "RUNNING",
    "READY_FOR_REVIEW": "READY_FOR_HUMAN",
    "READY_FOR_REVIEW_FIXTURE": "READY_FOR_HUMAN",
    "BLOCKED": "BLOCKED_EXTERNAL",
    "FAILED": "FAILED_TERMINAL",
    "CANCELLED": "FAILED_TERMINAL",
}

ACTIVITY_CATEGORIES = frozenset({
    "PLAN", "READ", "SEARCH", "EDIT", "COMMAND", "TEST", "VERIFY",
    "AGENT_STARTED", "AGENT_WAITING", "AGENT_COMPLETED", "CHECKPOINT",
    "RECOVERY", "BLOCKED", "OWNER_ACTION_REQUIRED", "PUBLICATION", "DIAGNOSTIC",
})
AGENT_ROLES = frozenset({
    "planner", "coder", "reviewer", "verifier", "executor", "test", "complete",
})
WORKER_EVENT_TYPES = frozenset({
    "WORKSPACE_READY", "EXECUTOR_RUNNING", "EXECUTOR_FINISHED", "LOCAL_VALIDATED",
})
LIVENESS_STATES = frozenset({
    "ACTIVE", "WAITING", "VALIDATING", "BLOCKED", "OWNER_ACTION_REQUIRED",
    "STALE", "TERMINAL", "UNKNOWN",
})
_SENSITIVE_RE = re.compile(
    r"(?i)(authorization|bearer|api[_-]?key|access[_-]?token|password|secret|"
    r"credential|private[_-]?key|chain[_-]?of[_-]?thought|prompt|response|"
    r"tool[_-]?payload|environment|worktree|checkpoint[_-]?db|lease[_-]?owner|"
    r"authority[_-]?payload)"
)
_OPAQUE_SECRET_RE = re.compile(
    r"(?i)(?:"
    r"(?<![a-z0-9])(?:sk|rk|pk|gh[pousr]|github_pat|xox[baprs])[-_][a-z0-9_-]{8,}|"
    r"AKIA[0-9A-Z]{16}|"
    r"eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"(?:https?|ssh)://[^/\s:@]+:[^/\s@]+@"
    r")"
)
_MAX_TEXT = 256
_MAX_PATH = 512
_MAX_METADATA_JSON = 4096
_TRUSTED_COMMAND_IDS = frozenset({
    "approved_functional_checks",
    "git_diff_check", "git_status_porcelain", "append_to_file", "write_file",
})
_METADATA_KEYS = frozenset({
    "activity_kind", "category", "status", "role", "agent_id", "worker_id",
    "execution_id", "path", "file", "validation_command_id",
    "validation_exit_code", "exit_code", "changed_file_count", "failure_classification",
    "waiting_reason", "checkpoint", "recovery_classification", "mutation_command_id",
    "fixture_path", "binding_ref", "model_id", "excluded_candidates", "difficulty", "kind", "reason", "candidates",
    "progress_kind", "executor_kind", "transport_kind", "stream_event", "tool_phase", "tool_observation_id",
})


def backend_status_to_frontend_state(status: str) -> str:
    return BACKEND_STATUS_TO_FRONTEND_STATE.get(status, "WAITING_FOR_OWNER")


def _safe_text(value: Any, *, limit: int = _MAX_TEXT) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not value or _SENSITIVE_RE.search(value) or _OPAQUE_SECRET_RE.search(value):
        return ""
    return value[:limit]


def public_event_id(value: Any) -> str:
    """The bounded identifier exposed on public activity rows."""
    return _safe_text(value, limit=128)


def _safe_prose(value: Any, *, limit: int) -> str:
    """Agent and host sentences: secrets are masked, ordinary words are kept.

    ``_safe_text`` blanks a whole value that merely mentions words such as
    "worktree" or "response", which suits identifiers, not prose. Prose is
    redacted with the executor's own redactor, then opaque tokens are masked,
    and only then truncated so a boundary cannot hide the end of a secret.
    """
    if not isinstance(value, str):
        return ""
    from .opencode_executor import redact_secrets
    text = _OPAQUE_SECRET_RE.sub("[REDACTED]", redact_secrets(value.replace(chr(0), "").strip()))
    return text[:limit]


def _safe_int(value: Any) -> int | None:
    if type(value) is bool:
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _safe_role(value: Any) -> str:
    role = _safe_text(value, limit=32).lower()
    return role if role in AGENT_ROLES else ""


def _safe_path(value: Any) -> str:
    path = _safe_text(value, limit=_MAX_PATH)
    if not path:
        return ""
    normalized = path.replace("\\", "/")
    if (
        normalized.startswith(("/", "//"))
        or re.match(r"^[A-Za-z]:/", normalized)
        or "://" in normalized
        or any(part == ".." for part in normalized.split("/"))
    ):
        return ""
    return normalized


def _safe_reference(value: Any) -> str:
    reference = _safe_text(value, limit=128)
    if not reference or not re.fullmatch(r"[A-Za-z0-9._:/#-]+", reference):
        return ""
    return reference


def publication_projection(publication: Any | None) -> dict[str, Any] | None:
    """Project the local publication record, not live GitHub review/merge state."""
    if publication is None:
        return None
    return {
        "status": _safe_text(publication.status, limit=32),
        "branch": _safe_text(publication.branch, limit=256),
        "pr_number": publication.pr_number,
        "pr_url": _safe_text(publication.pr_url, limit=512),
        "commit_sha": _safe_reference(publication.commit_sha),
    }


def _derived_agent_id(execution_id: str, role: str) -> str:
    if not execution_id:
        return ""
    return f"{execution_id}:{role}" if role else execution_id


def _hashed_agent_id(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    identity = value.strip()
    if not identity or len(identity) > 512:
        return ""
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    return f"agent-{digest}"


def _safe_command_id(value: Any) -> str:
    command_id = _safe_text(value, limit=64)
    return command_id if command_id in _TRUSTED_COMMAND_IDS else ""


def _metadata(event: Mapping[str, Any], event_type: str) -> dict[str, Any]:
    raw = event.get("metadata", {})
    if isinstance(raw, Mapping):
        source = raw
    elif isinstance(raw, str):
        limit = 65536 if event_type in {"MODEL_SELECTED", "MODEL_SELECTION_FAILED"} else _MAX_METADATA_JSON
        if len(raw) > limit:
            return {}
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        source = decoded if isinstance(decoded, Mapping) else {}
    else:
        return {}
    return {key: source[key] for key in _METADATA_KEYS if key in source}


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _time_text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _checkpoint_stage(checkpoint: str, role: str) -> str:
    if role == "planner" or checkpoint == "PRE_PLANNER":
        return "PLAN"
    if role == "coder" or checkpoint == "POST_PLANNER":
        return "EXECUTE"
    if role in {"reviewer", "verifier"} or checkpoint in {"POST_CODER", "POST_REVIEWER"}:
        return "VERIFY"
    if checkpoint == "POST_VALIDATION" or role == "complete":
        return "VERIFY"
    return ""


def _status_for_event(
    category: str,
    metadata: Mapping[str, Any],
    event_type: str = "",
) -> str:
    if event_type in {"MODEL_SELECTION_FAILED", "MODEL_REFUSED", "MODEL_UNAVAILABLE"}:
        return "BLOCKED"
    if event_type in {"UNKNOWN", "DESKTOP_STOP_REQUESTED"} or (
            event_type == "EXECUTOR_PROGRESS" and category == "DIAGNOSTIC"):
        return "UNKNOWN"
    if event_type == "QUEUE_CANCELLED":
        return "COMPLETED"
    explicit = _safe_text(metadata.get("status"), limit=32).upper()
    if explicit in {"ACTIVE", "WAITING", "RUNNING", "COMPLETED", "PASS", "FAIL", "BLOCKED"}:
        return explicit
    exit_code = _safe_int(metadata.get("validation_exit_code"))
    if exit_code is None:
        exit_code = _safe_int(metadata.get("exit_code"))
    if category in {"TEST", "VERIFY"} and exit_code is not None:
        return "PASS" if exit_code == 0 else "FAIL"
    return {
        "AGENT_STARTED": "ACTIVE",
        "AGENT_WAITING": "WAITING",
        "AGENT_COMPLETED": "COMPLETED",
        "BLOCKED": "BLOCKED",
        "OWNER_ACTION_REQUIRED": "WAITING",
    }.get(category, "UNKNOWN")


def _category_for_event(event_type: str, metadata: Mapping[str, Any]) -> str:
    if event_type in {"UNKNOWN", "DESKTOP_STOP_REQUESTED"}:
        return "DIAGNOSTIC"
    if event_type in {"MODEL_SELECTION_FAILED", "MODEL_REFUSED", "MODEL_UNAVAILABLE"}:
        return "BLOCKED"
    if event_type == "QUEUE_CANCELLED":
        return "CHECKPOINT"
    if event_type == "EXECUTOR_PROGRESS" and metadata.get("progress_kind") == "stream":
        return "DIAGNOSTIC"
    explicit = _safe_text(
        metadata.get("activity_kind", metadata.get("category", "")), limit=64
    ).upper()
    if explicit in ACTIVITY_CATEGORIES and not (event_type == "EXECUTOR_PROGRESS" and explicit == "AGENT_COMPLETED"):
        return explicit
    if _safe_text(metadata.get("checkpoint")):
        return "CHECKPOINT"
    if _safe_text(metadata.get("recovery_classification")):
        return "RECOVERY"
    if _safe_text(metadata.get("waiting_reason")):
        return "AGENT_WAITING"
    if _safe_text(metadata.get("failure_classification")):
        return "BLOCKED"
    if event_type in {"DISCOVERED", "MODEL_SELECTED"}:
        return "PLAN"
    if event_type == "WORKSPACE_READY":
        return "AGENT_STARTED"
    if event_type == "EXECUTOR_RUNNING":
        return "AGENT_STARTED"
    if event_type == "LOCAL_VALIDATED":
        return "TEST"
    if event_type == "LINE_ENDINGS_NORMALIZED":
        return "EDIT"
    if event_type == "VALIDATED":
        return "VERIFY"
    if event_type == "EXECUTOR_FINISHED":
        if _safe_command_id(metadata.get("validation_command_id")):
            return "TEST"
        if _safe_command_id(metadata.get("mutation_command_id")) or _safe_path(metadata.get("fixture_path")):
            return "EDIT"
        return "AGENT_COMPLETED"
    if event_type == "EXECUTOR_COMPLETED":
        return "AGENT_COMPLETED"
    return "DIAGNOSTIC"


def _event_stage(
    event_type: str, category: str, metadata: Mapping[str, Any]
) -> str:
    if event_type in {"MODEL_SELECTED", "MODEL_SELECTION_FAILED", "QUEUE_CANCELLED"}:
        return "PLAN"
    if category == "PLAN" or event_type == "DISCOVERED":
        return "PLAN"
    if category == "PUBLICATION":
        return "PUBLISH"
    if category == "CHECKPOINT":
        return _checkpoint_stage(
            _safe_text(metadata.get("checkpoint"), limit=64),
            _safe_role(metadata.get("role")),
        ) or "UNKNOWN"
    if category in {"TEST", "VERIFY"} or event_type in {"LOCAL_VALIDATED", "VALIDATED"}:
        return "VERIFY"
    if category in {
        "READ", "SEARCH", "EDIT", "COMMAND", "AGENT_STARTED",
        "AGENT_WAITING", "AGENT_COMPLETED",
    } or event_type in {"WORKSPACE_READY", "EXECUTOR_RUNNING", "EXECUTOR_FINISHED"}:
        return "EXECUTE"
    return "UNKNOWN"


def _activity_title(category: str) -> str:
    return {
        "PLAN": "Task planned",
        "READ": "Repository read",
        "SEARCH": "Repository search",
        "EDIT": "Repository change",
        "COMMAND": "Approved command",
        "TEST": "Validation command",
        "VERIFY": "Validation result",
        "AGENT_STARTED": "Agent started",
        "AGENT_WAITING": "Agent waiting",
        "AGENT_COMPLETED": "Agent completed",
        "DIAGNOSTIC": "Observed stream activity",
        "CHECKPOINT": "Checkpoint accepted",
        "RECOVERY": "Recovery activity",
        "BLOCKED": "Run blocked",
        "OWNER_ACTION_REQUIRED": "Owner action required",
        "PUBLICATION": "Publication activity",
    }.get(category, "Run activity")


def _model_selection_description(metadata: Mapping[str, Any]) -> str:
    summary = (f"{_safe_text(metadata.get('model_id') or metadata.get('binding_ref'), limit=128)} "
               f"[{_safe_text(metadata.get('binding_ref'), limit=128)}]: "
               f"{_safe_text(metadata.get('reason'), limit=64)} "
               f"(difficulty {_safe_int(metadata.get('difficulty'))}, "
               f"{_safe_text(metadata.get('kind'), limit=32)})")
    candidates = metadata.get("candidates")
    if isinstance(candidates, list):
        rows = []
        for candidate in candidates[:5]:
            if isinstance(candidate, Mapping):
                rows.append(f"{_safe_text(candidate.get('binding_id'), limit=128)} "
                            f"tier {_safe_int(candidate.get('tier'))} "
                            f"{_safe_text(candidate.get('cost_class'), limit=32)}")
                metrics = []
                for label, key in (("cost", "cost"), ("success", "success_rate"), ("seconds", "speed")):
                    value = candidate.get(key)
                    if type(value) in (int, float) and math.isfinite(value):
                        metrics.append(f"{label} {value:g}")
                if metrics:
                    rows[-1] += " (" + ", ".join(metrics) + ")"
        if rows:
            summary += ". Candidates: " + "; ".join(rows)
    exclusions = metadata.get("excluded_candidates")
    if isinstance(exclusions, list):
        rows = [f"{_safe_text(row.get('model_id'), limit=128)}: {_safe_text(row.get('filter'), limit=128)}"
                for row in exclusions[:10] if isinstance(row, Mapping)]
        if rows:
            summary += ". Excluded: " + "; ".join(rows)
    return summary


TIMELINE_EVENTS_PER_ATTEMPT = 200
TIMELINE_EVENTS_PER_PAST_ATTEMPT = 60  # finished attempts: newest 60, the rest on the run page
TIMELINE_INSTRUCTION_CHARS = 600
TIMELINE_NARRATION_CHARS = 400
TIMELINE_SUMMARY_CHARS = 1500


def _event_projection(event: Mapping[str, Any], *, task: Any) -> dict[str, Any]:
    event_type = normalize_task_event_type(event.get("type"))
    metadata = _metadata(event, event_type)
    category = _category_for_event(event_type, metadata)
    tool_phase = server_tool_phase(metadata) if category == "DIAGNOSTIC" and event_type == "EXECUTOR_PROGRESS" else ""
    worker_originated = event_type in WORKER_EVENT_TYPES
    role = _safe_role(metadata.get("role"))
    persisted_agent_identity = metadata.get(
        "agent_id", metadata.get("worker_id", metadata.get("execution_id"))
    )
    agent_id = _hashed_agent_id(persisted_agent_identity)
    if not agent_id and worker_originated:
        execution_id = _safe_text(getattr(task, "execution_id", ""), limit=128)
        agent_id = _derived_agent_id(execution_id, role)
    path = _safe_path(
        metadata.get("path", metadata.get("file", metadata.get("fixture_path", ""))),
    )
    command = _safe_command_id(
        metadata.get("validation_command_id", metadata.get("mutation_command_id", ""))
    )
    exit_code = _safe_int(metadata.get("validation_exit_code"))
    if exit_code is None:
        exit_code = _safe_int(metadata.get("exit_code"))
    agent = {
        "agent_id": agent_id,
        "role": role,
        "display_name": _display_name(role, agent_id),
    } if agent_id or role else None
    file_payload = {
        "path": path,
        "status": "modified",
        "additions": 0,
        "deletions": 0,
    } if path else None
    test_payload = {
        "summary": command,
        "status": _status_for_event(category, metadata, event_type),
        "exit_code": exit_code,
    } if category == "TEST" else None
    command_payload = {
        "summary": command,
        "status": _status_for_event(category, metadata, event_type),
        "exit_code": exit_code,
    } if command else None
    return {
        "id": public_event_id(event.get("id")),
        "task_id": _safe_text(event.get("task_id", getattr(task, "id", "")), limit=128),
        "type": event_type,
        "timestamp": _time_text(event.get("timestamp")),
        "title": (
            "Queued task cancelled"
            if event_type == "QUEUE_CANCELLED"
            else "Model selected" if event_type == "MODEL_SELECTED"
            else "Desktop stop requested" if event_type == "DESKTOP_STOP_REQUESTED"
            else "Unclassified event" if event_type == "UNKNOWN"
            else (_safe_prose(event.get("title"), limit=128) or "Executor progress")
            if event_type == "EXECUTOR_PROGRESS" and category == "DIAGNOSTIC" and metadata.get("progress_kind") != "stream"
            else _activity_title(category)
        ),
        "description": (_model_selection_description(metadata) if event_type == "MODEL_SELECTED" else
                        _safe_text(metadata.get("reason"), limit=512) if event_type == "MODEL_SELECTION_FAILED" else
                        # Live progress is already redacted by its executor; a stop event's text is
                        # the host's own explanation. Both are what the user needs to see.
                        _safe_prose(event.get("description"), limit=300)
                        if event_type in {"EXECUTOR_PROGRESS", "LINE_ENDINGS_NORMALIZED"}
                        or category == "BLOCKED" else ""),
        "category": category,
        # "text" marks the agent speaking (live progress), so a timeline can show it as prose.
        "progress_kind": (_safe_text(metadata.get("progress_kind"), limit=16)
                          if event_type == "EXECUTOR_PROGRESS" else ""),
        # A historical observation, not current process/command state.
        **({"tool_phase": tool_phase} if tool_phase else {}),
        "status": _status_for_event(category, metadata, event_type),
        "stage": _event_stage(event_type, category, metadata),
        "agent_id": agent_id,
        "role": role,
        "agent": agent,
        "path": path,
        "command_summary": command,
        "file": file_payload,
        "command": command_payload,
        "test": test_payload,
        "evidence_ref": "",
    }


def _display_name(role: str, agent_id: str) -> str:
    labels = {
        "planner": "Planner", "coder": "Coder", "reviewer": "Reviewer",
        "verifier": "Verifier", "test": "Test Agent", "executor": "Executor",
    }
    return labels.get(role, role or agent_id)


def _durable_agent(durable_run: Any | None) -> dict[str, Any] | None:
    if durable_run is None:
        return None
    role = _safe_role(getattr(durable_run, "current_role", ""))
    execution_id = _safe_text(getattr(durable_run, "execution_id", ""), limit=128)
    agent_id = _derived_agent_id(execution_id, role)
    if not agent_id and not role:
        return None
    return {
        "agent_id": agent_id,
        "role": role,
        "display_name": _display_name(role, agent_id),
    }


def _activity_time(
    events: Sequence[Mapping[str, Any]], task: Any, durable_run: Any | None
) -> tuple[datetime | None, str]:
    candidates: list[tuple[datetime, str]] = []
    for event in events:
        parsed = _parse_time(event.get("timestamp"))
        if parsed is not None:
            candidates.append((parsed, "event"))
    task_updated = _parse_time(getattr(task, "updated_at", ""))
    if task_updated is not None:
        candidates.append((task_updated, "task_update"))
    heartbeat_ms = _safe_int(getattr(durable_run, "heartbeat_at_ms", 0)) if durable_run else None
    if heartbeat_ms and heartbeat_ms > 0:
        try:
            candidates.append((datetime.fromtimestamp(heartbeat_ms / 1000, tz=timezone.utc), "heartbeat"))
        except (OverflowError, OSError, ValueError):
            pass
    if not candidates:
        return None, ""
    priority = {"event": 3, "task_update": 2, "heartbeat": 1}
    return max(candidates, key=lambda item: (item[0], priority[item[1]]))


def _liveness(
    task: Any,
    events: Sequence[Mapping[str, Any]],
    durable_run: Any | None,
    now: datetime,
    *,
    stale_after: int,
) -> dict[str, Any]:
    status = _safe_text(getattr(task, "status", ""), limit=64)
    activity_at, source = _activity_time(events, task, durable_run)
    heartbeat_at = ""
    expiry_at = ""
    heartbeat_ms = _safe_int(getattr(durable_run, "heartbeat_at_ms", 0)) if durable_run else None
    expiry_ms = _safe_int(getattr(durable_run, "lease_expiry_ms", 0)) if durable_run else None
    if heartbeat_ms and heartbeat_ms > 0:
        try:
            heartbeat_at = datetime.fromtimestamp(heartbeat_ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        except (OverflowError, OSError, ValueError):
            pass
    if expiry_ms and expiry_ms > 0:
        try:
            expiry_at = datetime.fromtimestamp(expiry_ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        except (OverflowError, OSError, ValueError):
            pass
    state = "UNKNOWN"
    reason = ""
    now_utc = now.astimezone(timezone.utc)
    live_statuses = {"PREPARING_WORKSPACE", "RUNNING", "RUNNING_FIXTURE", "VALIDATING"}
    if (
        status in live_statuses
        and expiry_ms
        and expiry_ms > 0
        and expiry_ms <= int(now_utc.timestamp() * 1000)
    ):
        state = "STALE"
        reason = "lease_expired"
    elif status in {"READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE"}:
        state = "OWNER_ACTION_REQUIRED"
    elif status == "BLOCKED":
        state = "BLOCKED"
    elif status in {"FAILED", "CANCELLED"}:
        state = "TERMINAL"
    elif status == "VALIDATING":
        state = "VALIDATING"
    elif status in {"QUEUED", "PREPARING_WORKSPACE", "QUOTA_WAIT"}:
        state = "WAITING"
    elif status == "INTERRUPTED":
        state = "STALE"
        reason = "interrupted"
    elif status in {"RUNNING", "RUNNING_FIXTURE"}:
        if activity_at is None:
            state = "UNKNOWN"
            reason = "no_persisted_activity"
        else:
            age = max(0, int((now_utc - activity_at).total_seconds()))
            state = "STALE" if age >= stale_after else "ACTIVE"
            if state == "STALE":
                reason = "no_recent_activity"
    age_seconds = None
    if activity_at is not None:
        age_seconds = max(0, int((now_utc - activity_at).total_seconds()))
    return {
        "state": state if state in LIVENESS_STATES else "UNKNOWN",
        "last_activity_at": activity_at.isoformat().replace("+00:00", "Z") if activity_at else "",
        "last_activity_source": source,
        "seconds_since_activity": age_seconds,
        "stale_after_seconds": stale_after,
        "stale_reason": reason,
        "heartbeat_at": heartbeat_at,
        "lease_expires_at": expiry_at,
    }


def _usage_evidence(usage: Mapping[str, Any]) -> dict[str, Any]:
    """Never turn task-start/heartbeat into a billable model-call claim.

    Usage observations are task-attributed local receipts; they do not prove a
    specific Magpie gateway session/served model or upstream provider billing.
    """
    sources = usage.get("unreconciled_sources") or ()
    unresolved = bool(sources)
    count = usage.get("observation_count", 0)
    unknown = usage.get("unknown_observation_count", 0)
    if type(count) is not int or type(unknown) is not int or count < 0 or unknown < 0 or unknown > count:
        state = "UNKNOWN"
        known = 0
    else:
        known = count - unknown
        if unresolved:
            state = "USAGE_UNRECONCILED"
            known = sum(
                item["usage"]["observation_count"] - item["usage"]["unknown_observation_count"]
                for item in sources
            )
        elif count == 0:
            state = "NO_USAGE_RECEIPT"
        elif known == 0:
            state = "USAGE_UNKNOWN"
        elif type(usage.get("total_token_units")) is not int or usage["total_token_units"] < 0:
            # A malformed/missing aggregate is not proof of model usage.
            # In particular, bool is an int subclass but not a token total.
            state = "UNKNOWN"
        elif unknown:
            state = "PARTIALLY_OBSERVED"
        elif usage["total_token_units"] == 0:
            state = "ZERO_TOKEN_USAGE_OBSERVED"
        else:
            state = "USAGE_OBSERVED"
    return {
        "state": state,
        "task_usage_records": count if type(count) is int and count >= 0 else 0,
        "confirmed_numeric_records": known,
        "positive_token_units": None if unresolved else (
            usage.get("total_token_units") if type(usage.get("total_token_units")) is int
            and usage["total_token_units"] > 0 else 0
        ),
        "provider_request_receipt": "UNVERIFIED",
        "served_magpie_route": "UNKNOWN",
        "attribution_scope": "TASK_STORE_ONLY",
    }


def dispatch_wait_reason(control: PlatformControlStore, task: Any) -> str:
    """Explain an idle row without changing its task, window or admission."""
    if task.status not in {"QUEUED", "INTERRUPTED"} or task.failure_classification:
        return ""
    try:
        with control._lock:
            # Old links and holds survive goal edits and window closure.
            # As in stranded_goals, check expiry without expiring a window on GET.
            row = control._conn.execute(
                "SELECT l.goal_revision,g.revision,g.status AS goal,w.status AS window_status,"
                "l.plan_task_id LIKE 'conflict-repair:%' AS repair,"
                "julianday(w.expires_at)<=julianday('now') AS expired,a.task_id AS admission,c.status AS claim "
                "FROM tasks t LEFT JOIN platform_goal_task_links l ON l.task_id=t.id "
                "LEFT JOIN platform_goals g ON g.id=l.goal_id "
                "LEFT JOIN platform_autonomous_windows w ON w.id=g.window_id "
                "LEFT JOIN platform_quota_admissions a ON a.task_id=t.id AND a.binding_ref=t.binding_ref "
                "LEFT JOIN platform_coordinator_claims c ON c.task_id=t.id "
                "WHERE t.id=? AND t.execution_id=? AND t.status=? AND t.binding_ref=?",
                (task.id, task.execution_id, task.status, task.binding_ref)).fetchone()
            if not row or row["claim"] == "ACTIVE":
                return ""
            # A separate conflict-repair attempt can follow ordinary goal completion.
            if (row["goal"] in {"SUPERSEDED", "INVALIDATED"}
                    or (row["goal"] == "COMPLETED" and not row["repair"])
                    or (row["revision"] is not None and row["goal_revision"] != row["revision"])):
                return "dispatch_goal_ended"
            if task.status != "QUEUED" or row["claim"]:
                return ""
            if row["goal"] == "BLOCKED" and not row["repair"]:
                return "dispatch_goal_blocked"
            if (row["goal"] == "RUNNING" or row["repair"]) and (row["window_status"] != "ACTIVE" or row["expired"]):
                return "dispatch_window_inactive"
            hold = control.quota_hold(task.id) if row["admission"] and task.binding_ref else None
            if (isinstance(hold, dict) and hold.get("decision") == "quota_wait"
                    and hold.get("reason") == "quota_capacity"):
                return "quota_capacity"
    except (sqlite3.Error, TaskStoreError, AttributeError, TypeError, ValueError):
        # A missing or malformed diagnostic must not hide the task itself.
        return ""
    return ""


class RunReadModel:
    """Derived listing/detail over TaskStore; read-only by construction."""

    def __init__(
        self,
        *,
        store: TaskStore,
        control_store: PlatformControlStore,
        clock: Callable[[], datetime] | None = None,
        stale_after_seconds: int = STALE_AFTER_SECONDS,
    ) -> None:
        self.store = store
        self.control_store = control_store
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._stale_after_seconds = max(1, int(stale_after_seconds))

    def list_runs(self, *, limit: int = MAX_RUNS, cursor: str | None = None) -> dict[str, Any]:
        bounded = max(1, min(limit, MAX_RUNS))
        tasks, total, next_cursor = self.store.list_tasks_page(
            limit=bounded, cursor=cursor, event_limit=MAX_DETAIL_EVENTS,
        )
        runs = [self._run_summary(task) for task in tasks]
        return {"runs": runs, "total": total, "next_cursor": next_cursor}

    def _landing_projection(self, goal_id):
        state = self.control_store.landing_progress(goal_id) if goal_id else None
        if state is None:
            return None
        return {key: state[key] for key in ("phase", "review_round", "pr_number", "head_sha",
                                           "next_attempt_ms", "parking_reason")}

    def _awaiting_landing(self, goal: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]) -> bool:
        if goal.get("status") != "COMPLETED" or not goal.get("window_id"):
            return False
        updated = _parse_time(goal.get("updated_at"))
        now = self._clock()
        if updated is None or (now - updated).total_seconds() >= self._stale_after_seconds:
            return False
        from .artifact_handoff import published_plan_tasks
        producers = published_plan_tasks(goal.get("tasks") or ())
        if not any(step["plan_task_id"] in producers and step["status"] == "READY_FOR_REVIEW"
                   and not step["publication_blocked"] and (step.get("publication") or {}).get("status") != "FAILED"
                   for step in steps):
            return False
        try:
            window = self.control_store.get_window(goal["window_id"])
        except TaskStoreError:
            return False
        expires = _parse_time(window.expires_at)
        return (window.status == "ACTIVE" and "open_draft_pr" in window.capabilities
                and (window.continuous or (expires is not None and now < expires)))

    def goal_timeline(self, goal: Mapping[str, Any], *, events_per_attempt: int = TIMELINE_EVENTS_PER_ATTEMPT) -> dict[str, Any]:
        """One goal as one conversation: request, plan, every attempt in order, result.

        ``goal`` is the goal service's own response snapshot, so status,
        attempts and stop reasons come from one place. Events go through the
        same allowlisted projection as run detail.
        """
        plan = [{
            "plan_task_id": _safe_text(task.get("id"), limit=64),
            "title": _safe_text(task.get("title"), limit=300),
            "role": _safe_text(task.get("agent_role"), limit=32),
            "instruction": _safe_text(task.get("instruction"), limit=TIMELINE_INSTRUCTION_CHARS),
        } for task in goal.get("tasks") or () if isinstance(task, Mapping)]
        steps = []
        for link in goal.get("task_links") or ():
            earlier = list(link.get("attempts") or ())
            attempts = []
            chain = [*earlier, {**link, "failure": link.get("failure")}]
            for index, attempt in enumerate(chain):
                task_id = str(attempt.get("task_id", ""))
                try:
                    task = self.store.get_task(task_id, event_limit=0)
                except TaskStoreError:
                    continue
                current = index == len(chain) - 1
                events, total = self.store.public_events(
                    task_id, limit=events_per_attempt if current else TIMELINE_EVENTS_PER_PAST_ATTEMPT)
                record = self.store.agent_record(task_id)
                live = None
                if current:
                    # Only the current attempt can be live; earlier ones are history.
                    durable_run = self._durable_run(task.id)
                    detail = _liveness(task, events, durable_run, self._clock(),
                                       stale_after=self._stale_after_seconds)
                    live = {"state": detail["state"], "last_activity_at": detail["last_activity_at"],
                            "stage": self._stage(task, durable_run, self.control_store.get_publication(task.id))}
                summary = _safe_prose(record["summary"], limit=TIMELINE_SUMMARY_CHARS)
                tables = answer_tables(summary) if len(summary) < TIMELINE_SUMMARY_CHARS else []
                attempts.append({
                    "index": index + 1,
                    "task_id": task.id,
                    "status": task.status,
                    "executor_kind": task.executor_kind,
                    "binding_ref": task.binding_ref,
                    "started_at": _time_text(task.created_at),
                    "updated_at": _time_text(task.updated_at),
                    "retry_reason": _safe_text(attempt.get("retry_reason"), limit=64),
                    "failure": attempt.get("failure"),
                    "events": [_event_projection(event, task=task) for event in events],
                    "events_total": total,
                    "events_truncated": total > len(events),
                    "changed_files": self._changed_files(task.changed_files),
                    "validation": self._validation(task),
                    "live": live,
                    # The agent's own words (redacted at the executor; re-checked here).
                    "narration": [{"timestamp": _time_text(item["timestamp"]),
                                   "text": _safe_prose(item["text"], limit=TIMELINE_NARRATION_CHARS)}
                                  for item in record["narration"]],
                    "tool_actions": record["tool_actions"],
                    "summary": summary,
                    **({"summary_tables": tables} if tables else {}),
                })
            steps.append({
                "plan_task_id": _safe_text(link.get("plan_task_id"), limit=64),
                "title": _safe_text(link.get("title"), limit=300),
                "status": _safe_text(link.get("status"), limit=32),
                "functional_validation": link.get("functional_validation"),
                "publication": link.get("publication"),
                "publication_blocked": _safe_text(link.get("publication_blocked"), limit=64),
                "attempts": attempts,
            })
        landing = self._landing_projection(goal.get("id"))
        return {
            "goal": {key: goal.get(key) for key in (
                "id", "title", "objective", "status", "repository", "executor_kind",
                "orchestration_mode", "binding_ref", "window_id", "created_at", "updated_at")},
            "plan": plan,
            "steps": steps,
            "landing": landing,
            "awaiting_landing": landing is None and self._awaiting_landing(goal, steps),
        }

    def run_detail(self, task_id: str) -> dict[str, Any]:
        task = self.store.get_task(task_id, event_limit=MAX_DETAIL_EVENTS)
        detail = self._run_summary(task)
        durable_run = self._durable_run(task.id)
        projected_events = [
            _event_projection(event, task=task)
            for event in task.events
        ]
        detail["events"] = projected_events
        detail["event_count"] = task.event_count
        detail["events_truncated"] = task.event_count > len(projected_events)
        detail["activity"] = projected_events[-MAX_ACTIVITY:]
        detail["activity_total"] = task.event_count
        detail["changed_files"] = self._changed_files(task.changed_files)
        detail["controls"] = {
            "cancel": self.store.queue_cancel_capability(task.id),
            "resume": self._resume_control(task, durable_run),
        }
        return detail

    def _durable_run(self, task_id: str) -> Any | None:
        reader = getattr(self.store, "get_latest_durable_run_observation", None)
        if not callable(reader):
            return None
        try:
            return reader(task_id)
        except TaskStoreError:
            return None

    def _single_resume_blocker(self, task: Any, run: Any) -> str:
        from .artifact_handoff import model_review_input, validation_only_input

        blocker = self.store.single_resume_quota_blocker(run)
        if blocker:
            return blocker
        try:
            if model_review_input(task) or validation_only_input(task):
                return ""  # These routes do not use the ordinary single dispatch key.
        except TaskStoreError:
            return "RESUME_ARTIFACT_CONTRACT_INVALID"
        if self.store.has_single_dispatch_receipt(task.id, run.execution_id):
            return "SINGLE_DISPATCH_RECEIPT_EXISTS"
        return ""

    def _resume_control(self, task: Any, durable_run: Any | None) -> dict[str, str]:
        mode = _safe_text(getattr(task, "orchestration_mode", ""), limit=32)
        status = _safe_text(getattr(task, "status", ""), limit=64)
        if mode not in {"single", "sequential_team"}:
            availability = "UNAVAILABLE"
            reason_code = "ORCHESTRATION_MODE_UNSUPPORTED"
        elif status != "INTERRUPTED":
            availability = "UNAVAILABLE"
            reason_code = "STATUS_NOT_INTERRUPTED"
        elif durable_run is None:
            availability = "UNAVAILABLE"
            reason_code = "NO_DURABLE_RUN"
        else:
            blocker = ""
            if (mode == "single" and durable_run.accepted_checkpoint == "PRE_PLANNER"
                    and durable_run.execution_id == task.execution_id):
                blocker = self._single_resume_blocker(task, durable_run)
            availability = "UNAVAILABLE" if blocker else "AVAILABLE"
            reason_code = blocker or "INTERRUPTED_DURABLE_READY"
        return {
            "action": "RESUME",
            "scope": "DURABLE_RECOVERY",
            "availability": availability,
            "reason_code": reason_code,
        }

    def _run_summary(self, task: Any) -> dict[str, Any]:
        goal_id = ""
        goal_title = ""
        window_id = ""
        try:
            goal_id = self.control_store.goal_id_for_task(task.id)
            goal = self.control_store.get_goal(goal_id)
            goal_title = goal.title
            window_id = goal.window_id
        except TaskStoreError:
            pass
        publication = self.control_store.get_publication(task.id)
        budget = None
        if window_id:
            try:
                budget = self.control_store.window_budget_summary(window_id)
            except TaskStoreError:
                budget = None
        durable_run = self._durable_run(task.id)
        stage = self._stage(task, durable_run, publication)
        projected_events = [
            _event_projection(event, task=task)
            for event in task.events
        ]
        liveness = _liveness(
            task, task.events, durable_run, self._clock(),
            stale_after=self._stale_after_seconds,
        )
        current_activity = projected_events[-1] if projected_events else None
        validation = self._validation(task)
        usage = self.store.usage_summary(task.id, separate_overlapping_sources=True)
        wait = dispatch_wait_reason(self.control_store, task)
        return {
            "task_id": task.id,
            "title": _safe_text(task.title),
            "repository": _safe_text(task.repository),
            "status": task.status,
            "state": backend_status_to_frontend_state(task.status),
            **({"dispatch_wait": wait} if wait else {}),
            "executor_kind": task.executor_kind,
            "orchestration_mode": task.orchestration_mode,
            "created_at": task.created_at,
            "updated_at": task.updated_at,
            "failure_classification": _safe_text(task.failure_classification),
            "goal_id": goal_id,
            "goal_title": _safe_text(goal_title),
            "window_id": window_id,
            "usage": usage,
            "usage_evidence": _usage_evidence(usage),
            "budget": budget,
            "publication": publication_projection(publication),
            "landing": self._landing_projection(goal_id),
            "run_id": _safe_text(getattr(durable_run, "run_id", ""), limit=128),
            "stage": stage,
            "liveness": liveness["state"],
            "liveness_detail": liveness,
            "last_activity_at": liveness["last_activity_at"],
            "current_activity": current_activity,
            "current_agent": self._current_agent(current_activity, durable_run),
            "agents": self._agents(projected_events, durable_run),
            "activity": projected_events[-MAX_ACTIVITY:],
            "activity_total": task.event_count,
            "change_summary": self._change_summary(
                self._changed_files(task.changed_files)
            ),
            "validation": validation,
        }

    @staticmethod
    def _stage(task: Any, durable_run: Any | None, publication: Any | None) -> str:
        if publication is not None:
            return "PUBLISH"
        if durable_run is not None:
            checkpoint_stage = _checkpoint_stage(
                _safe_text(getattr(durable_run, "accepted_checkpoint", "")),
                _safe_text(getattr(durable_run, "current_role", "")),
            )
            if checkpoint_stage:
                return checkpoint_stage
        return {
            "QUEUED": "PLAN", "PREPARING_WORKSPACE": "PLAN",
            "RUNNING": "EXECUTE", "RUNNING_FIXTURE": "EXECUTE",
            "VALIDATING": "VERIFY", "READY_FOR_REVIEW": "VERIFY",
            "READY_FOR_REVIEW_FIXTURE": "VERIFY",
        }.get(_safe_text(getattr(task, "status", "")), "UNKNOWN")

    @staticmethod
    def _change_summary(files: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        counts = {"added": 0, "modified": 0, "deleted": 0, "renamed": 0}
        additions = 0
        deletions = 0
        for file in files:
            status = _safe_text(file.get("status", "modified"), limit=16).lower()
            if status not in counts:
                status = "modified"
            counts[status] += 1
            additions += max(0, _safe_int(file.get("additions")) or 0)
            deletions += max(0, _safe_int(file.get("deletions")) or 0)
        return {
            "file_count": len(files), "additions": additions,
            "deletions": deletions, "status_counts": counts,
        }

    @staticmethod
    def _changed_files(
        files: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        projected: list[dict[str, Any]] = []
        for changed in files:
            path = _safe_path(changed.get("path", ""))
            if not path:
                continue
            status = _safe_text(changed.get("status", "modified"), limit=16).lower()
            if status not in {"added", "modified", "deleted", "renamed"}:
                status = "modified"
            projected.append({
                "path": path,
                "status": status,
                "additions": max(0, _safe_int(changed.get("additions")) or 0),
                "deletions": max(0, _safe_int(changed.get("deletions")) or 0),
            })
        return projected

    @staticmethod
    def _agents(events: Sequence[Mapping[str, Any]], durable_run: Any | None) -> list[dict[str, Any]]:
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for event in events:
            agent_id = _safe_text(event.get("agent_id"), limit=128)
            role = _safe_role(event.get("role"))
            if not agent_id and not role:
                continue
            grouped[(agent_id, role)] = {
                "agent_id": agent_id, "role": role,
                "display_name": _display_name(role, agent_id),
                "status": event.get("status", "UNKNOWN"), "attempt": 1,
                "last_activity_at": event.get("timestamp", ""),
            }
        if durable_run is not None:
            role = _safe_role(getattr(durable_run, "current_role", ""))
            execution_id = _safe_text(
                getattr(durable_run, "execution_id", ""), limit=128
            )
            agent_id = _derived_agent_id(execution_id, role)
            if role or agent_id:
                grouped.pop((execution_id, ""), None)
                current = grouped.setdefault((agent_id, role), {
                    "agent_id": agent_id, "role": role, "status": "UNKNOWN",
                    "display_name": _display_name(role, agent_id),
                    "attempt": 1, "last_activity_at": "",
                })
                current["attempt"] = max(1, _safe_int(getattr(durable_run, "role_attempt", 1)) or 1)
        return [grouped[key] for key in sorted(grouped)]

    @staticmethod
    def _current_agent(
        current_activity: Mapping[str, Any] | None,
        durable_run: Any | None,
    ) -> dict[str, Any] | None:
        event_agent = current_activity.get("agent") if current_activity else None
        if isinstance(event_agent, Mapping) and event_agent.get("role"):
            return dict(event_agent)
        return _durable_agent(durable_run) or (
            dict(event_agent) if isinstance(event_agent, Mapping) else None
        )

    @staticmethod
    def _validation(task: Any) -> dict[str, Any] | None:
        from .functional_validation import FUNCTIONAL_COMMAND_ID, functional_evidence
        command_id = _safe_command_id(getattr(task, "validation_command_id", ""))
        exit_code = _safe_int(getattr(task, "validation_exit_code", None))
        if not command_id and exit_code is None:
            return None
        if exit_code is None:
            status = "RUNNING" if getattr(task, "status", "") == "VALIDATING" else "PENDING"
        else:
            status = "SUCCESS" if exit_code == 0 else "FAILURE"
        result = {"command_id": command_id, "status": status, "exit_code": exit_code}
        if command_id == FUNCTIONAL_COMMAND_ID:
            proof = functional_evidence(task)
            result["functional"] = proof
            if status == "SUCCESS" and not proof["verified"]:
                result["status"] = "UNVERIFIED"
        return result
