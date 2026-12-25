"""Loopback-only trusted Task API service for Platform V1.

Task/run truth is server-owned in ``TaskStore``. The browser reads and creates
tasks through these endpoints; it never obtains shell authority, provider
secrets, or direct filesystem access.

Boundaries enforced at the HTTP layer:
- binds only to loopback (``validate_bind_host``);
- Origin fail-closed (``_check_origin``);
- bounded JSON body size;
- request body, Authorization, and credentials are never logged or echoed;
- error responses never leak stack traces, auth, or environment.
"""

from __future__ import annotations

from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
import hashlib
import os
import time
import re
from threading import BoundedSemaphore, Lock, Thread
from typing import Any, Mapping, Sequence
from urllib.parse import unquote, urlsplit
import tempfile

from .run_store import (
    DuplicateTaskError,
    InvalidTransitionError,
    TaskStore,
    TaskStoreError,
)
from .task_execution import TaskExecutionError, TaskExecutionService
from .task_runtime import (
    ExecutorRuntimeError,
    ExecutorRouter,
    VALIDATION_SURFACE_FUNCTIONAL,
    validation_command_surface,
)
from .durable_execution import DurableExecutionService, DurableResumeError
from .autonomy import AutonomyService, window_to_dict
from .capability_registry import CapabilityRegistry
from .control_store import PlatformControlStore
from .goal_service import GoalService, goal_to_dict
from .inbox_service import InboxService, inbox_item_to_dict
from .publication_controller import PublicationController
from .roadmap_service import RoadmapService
from .run_read_model import (
    BACKEND_STATUS_TO_FRONTEND_STATE,
    RunReadModel,
    backend_status_to_frontend_state,
)
from .history_pagination import HistoryPaginationError, parse_history_query

_MAX_BODY_BYTES = 256 * 1024
_TASKS_LIMIT = 100
_DEFAULT_TASK_DB_PATH = os.path.join("Nerelan", "platform-v1", "tasks.sqlite3")

FAILURE_CLASSIFICATION_TO_TEST_STATUS: dict[str, str] = {
    "": "PENDING",
    "validation_failed": "FAIL",
    "execution_failed": "FAIL",
    "blocked": "PENDING",
    "failed": "FAIL",
    "cli_unavailable": "PENDING",
    "model_provider_unavailable": "PENDING",
    "auth_provider_route_failure": "PENDING",
    "network_provider_failure": "PENDING",
    "timeout": "PENDING",
    "malformed_executor_output": "FAIL",
    "executor_nonzero": "FAIL",
    "executor_terminated": "PENDING",
    "deterministic_validation_failure": "FAIL",
    "policy_worktree_violation": "FAIL",
}

_RISK_TIERS = frozenset({"R0", "R1", "R2", "R3"})
_AUTHORITY_STATUSES = frozenset(
    {"APPROVED", "CANDIDATE", "EXPIRED", "MISSING", "REVOKED"}
)
_WORKFLOW_STATUSES = frozenset(
    {"SUCCESS", "FAILURE", "PENDING", "RUNNING", "NEUTRALIZED", "UNKNOWN"}
)
_GOVERNANCE_MISSING = object()
_PROJECT_PICKER_LOCK = Lock()
_POLLED_IN_FLIGHT = 4
_POLLED_SLOTS = {
    path: BoundedSemaphore(_POLLED_IN_FLIGHT)
    for path in ("/api/goals", "/api/goals/*", "/api/runs", "/api/tasks",
                 "/api/platform/status", "/api/goals/*/timeline", "/api/goals/*/snapshot")
}
_TIMELINE_PATH = re.compile(r"^/api/goals/[^/]+/timeline$")
_GOAL_DETAIL_PATH = re.compile(r"^/api/goals/[^/]+$")

_ERROR_CLASS_FOR_STATUS: dict[int, str] = {
    400: "bad_request",
    401: "auth",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    500: "server_error",
    502: "server_unavailable",
    503: "service_unavailable",
    504: "gateway_timeout",
}


def _error_class(status: int, payload: Mapping[str, Any]) -> str:
    if status == 503 and payload.get("error") == "busy":
        return "busy"
    return _ERROR_CLASS_FOR_STATUS.get(status, "unknown")


def _is_retryable(status: int, payload: Mapping[str, Any]) -> bool:
    if status == 503 and payload.get("error") == "busy":
        return True
    if status >= 500:
        return True
    return False


def _new_request_id() -> str:
    return hashlib.sha256(os.urandom(16)).hexdigest()[:16]


class _EventView:
    """Attribute-access wrapper around an event dict for uniform response formatting."""

    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _mapping(obj: Any, name: str) -> Mapping[str, Any]:
    value = _attr(obj, name, {})
    if isinstance(value, str):
        return {"raw": value}
    if isinstance(value, dict):
        return value
    if isinstance(value, Mapping):
        return dict(value)
    return {}


def _map_task_status_to_frontend_state(status: str) -> str:
    return backend_status_to_frontend_state(status)


def _governance_value(task: Mapping[str, Any], snake_key: str, camel_key: str) -> Any:
    value = _map_task_field(task, snake_key, _GOVERNANCE_MISSING)
    if value is not _GOVERNANCE_MISSING:
        return value
    return _map_task_field(task, camel_key, _GOVERNANCE_MISSING)


def _governance_issue_number(task: Mapping[str, Any]) -> int | None:
    value = _governance_value(task, "issue_number", "issueNumber")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _governance_enum(
    task: Mapping[str, Any],
    snake_key: str,
    camel_key: str,
    allowed: frozenset[str],
    fallback: str,
) -> str:
    value = _governance_value(task, snake_key, camel_key)
    if isinstance(value, str) and value in allowed:
        return value
    return fallback


def _map_task_to_frontend(task: Mapping[str, Any]) -> dict[str, Any]:
    from .functional_validation import functional_evidence
    functional = functional_evidence(task)
    state = _map_task_status_to_frontend_state(str(_map_task_field(task, "status", "")))
    failure_class = str(_map_task_field(task, "failure_classification", "") or "")
    validation_exit_code = _map_task_field(task, "validation_exit_code", None)
    validation_command_id = str(
        _map_task_field(task, "validation_command_id", "") or ""
    )
    validation_surface = validation_command_surface(validation_command_id)
    blocker = ""
    next_action = ""
    test_status = _derive_test_status(
        validation_exit_code,
        _map_task_field(task, "status", ""),
        failure_class,
        validation_command_id,
        functional_verified=functional["verified"],
    )
    if state == "READY_FOR_HUMAN":
        if (
            test_status == "PASS"
            and validation_surface == VALIDATION_SURFACE_FUNCTIONAL
        ):
            next_action = "Owner review of functionally validated result"
        else:
            next_action = "Owner review; functional acceptance evidence still required"
    elif failure_class:
        from .model_availability import assistant_access_issue
        detail = _map_task_field(task, "failure_detail", failure_class) or failure_class
        issue = assistant_access_issue(failure_class, detail)
        blocker = ({"login": "assistant_login_required", "model": "assistant_model_rejected",
                    "access": "auth_provider_route_failure", "unavailable": "assistant_binding_unavailable"}
                   .get(issue, detail))
        next_action = "Check assistant" if issue else "Investigate failure classification"
    elif state == "WAITING_FOR_OWNER":
        next_action = "Waiting for executor dispatch"
    elif state == "RUNNING":
        next_action = "Executor running"
    return {
        "id": _map_task_field(task, "id", ""),
        "title": _map_task_field(task, "title", ""),
        "issueNumber": _governance_issue_number(task),
        "state": state,
        "riskTier": _governance_enum(
            task, "risk_tier", "riskTier", _RISK_TIERS, "UNKNOWN"
        ),
        "updatedAt": _map_task_field(task, "updated_at", ""),
        "blocker": blocker,
        "nextAction": next_action,
        "permissionProfile": _map_task_field(task, "permission_profile", "ASK_FOR_APPROVAL") or "ASK_FOR_APPROVAL",
        "modelProfileId": _map_task_field(task, "model_profile_ref", ""),
        "branch": _map_task_field(task, "branch", "") or _map_task_field(task, "id", ""),
        "activity": _map_frontend_events(_map_task_seq(task, "events")),
        "changes": _map_frontend_changed_files(_map_task_seq(task, "changed_files")),
        "evidence": _map_frontend_evidence(
            _map_task_seq(task, "evidence_refs") or _map_task_seq(task, "evidence")
        ),
        "authorityStatus": _governance_enum(
            task,
            "authority_status",
            "authorityStatus",
            _AUTHORITY_STATUSES,
            "MISSING",
        ),
        "testStatus": test_status,
        "functionalValidation": functional,
        "workflowStatus": _governance_enum(
            task,
            "workflow_status",
            "workflowStatus",
            _WORKFLOW_STATUSES,
            "UNKNOWN",
        ),
        "executor": "fixture/provider-free"
        if _map_task_field(task, "executor_kind", "") == "deterministic_fixture"
        else _map_task_field(task, "executor_kind", ""),
    }


def _derive_test_status(
    validation_exit_code: Any,
    status: str,
    failure_class: str,
    validation_command_id: str = "",
    *, functional_verified: bool = False,
) -> str:
    parsed_exit_code: int | None = None
    if validation_exit_code is not None:
        try:
            parsed_exit_code = int(validation_exit_code)
        except (ValueError, TypeError):
            pass
        else:
            if parsed_exit_code != 0:
                return "FAIL"
    if status == "VALIDATING":
        return "RUNNING"
    if failure_class:
        return FAILURE_CLASSIFICATION_TO_TEST_STATUS.get(failure_class, "PENDING")
    if (
        parsed_exit_code == 0
        and validation_command_surface(validation_command_id)
        == VALIDATION_SURFACE_FUNCTIONAL
        and functional_verified
    ):
        return "PASS"
    return "PENDING"


def _map_task_field(task: Mapping[str, Any], key: str, default: Any) -> Any:
    if isinstance(task, Mapping):
        return task.get(key, default)
    return getattr(task, key, default)


def _map_task_seq(task: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    value = _map_task_field(task, key, [])
    return list(value) if value is not None else []


def _map_frontend_events(events: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "id": e.get("id", ""),
            "type": e.get("type", "EXECUTOR_FINISHED"),
            "timestamp": e.get("timestamp", ""),
            "title": e.get("title", ""),
            "description": e.get("description", ""),
            "rawLog": e.get("raw_log", ""),
            "expanded": False,
        }
        for e in events
    ]


def _map_frontend_changed_files(files: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    from .task_diff import display_path
    status_map = {
        "added": "added",
        "modified": "modified",
        "deleted": "deleted",
        "renamed": "renamed",
        "new": "added",
    }
    return [
        {
            "path": display_path(f.get("path", "")),
            "status": status_map.get(f.get("status", "modified"), "modified"),
            "additions": int(f.get("additions", 0)),
            "deletions": int(f.get("deletions", 0)),
            # Source lines are fetched on expansion, never in list or polling responses.
        }
        for f in files
    ]


def _map_frontend_evidence(items: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "id": it.get("id", ""),
            "category": it.get("category", "Info"),
            "label": it.get("label", ""),
            "value": it.get("value", ""),
            "status": _map_frontend_evidence_status(
                it.get("status", "info"), category=it.get("category", "Info"),
            ),
            "detail": it.get("detail", ""),
            "rawJson": it.get("raw_json_digest", ""),
        }
        for it in items
    ]


def _map_frontend_evidence_status(status: str, *, category: str = "Info") -> str:
    # Local delivery records the outcome of each command with its own status
    # vocabulary. Do not promote other evidence or overall task acceptance.
    if category == "ValidationCommand":
        if status == "PASSED":
            return "pass"
        if status == "FAILED":
            return "fail"
    return {
        "pass": "pass",
        "fail": "fail",
        "pending": "pending",
        "info": "info",
    }.get(str(status), "info")


class _TaskHandler(BaseHTTPRequestHandler):
    store: TaskStore
    router: ExecutorRouter
    allowed_origin: str
    live_enabled: bool
    lease_provider: Callable | None = None
    binding_resolver: Any | None = None
    github_adapter: Any | None = None
    execution_authority_sha: str = ""
    planning_sha: str = ""
    control_store: PlatformControlStore
    goal_service: GoalService
    agent_planner: Any | None = None
    context_recovery: Any | None = None
    agent_policy: Any | None = None
    owner_window_preflight: Any | None = None
    owner_window_activate: Any | None = None
    owner_window_card_request: Any | None = None
    quick_start: Any | None = None
    autonomy_service: AutonomyService
    capability_registry: CapabilityRegistry
    publication_controller: PublicationController
    inbox_service: InboxService
    roadmap_service: RoadmapService
    run_read_model: RunReadModel
    coordinator: Any | None = None

    server_version = "reverse-agent-task-service/1"
    local_client_session = None
    project_picker: Callable | None = None
    version_picker: Callable | None = None
    desktop_assistants = None

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(5.0)
        self._request_started_at = time.monotonic()
        self._request_id = _new_request_id()

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_OPTIONS(self) -> None:  # noqa: N802
        if not self._check_origin():
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        # Clients poll these lists every few seconds. If answers ever get slower
        # than the polling interval, requests must not queue up behind the store
        # lock and starve task execution: surplus polls are refused at once.
        path = urlsplit(self.path).path.rstrip("/")
        # Match the same decoded route segments as _do_get so alternate URL
        # spellings cannot evade the independent bound on first-paint reads.
        segments = self._segments()
        if len(segments) == 4 and segments[:2] == ["api", "goals"] and segments[3] == "snapshot":
            slot_key = "/api/goals/*/snapshot"
        elif _TIMELINE_PATH.match(path):
            slot_key = "/api/goals/*/timeline"
        elif _GOAL_DETAIL_PATH.match(path):
            slot_key = "/api/goals/*"
        else:
            slot_key = path
        slot = _POLLED_SLOTS.get(slot_key)
        if slot is None:
            self._do_get()
            return
        if not slot.acquire(blocking=False):
            if self._check_origin():
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "busy", "retry": True})
            return
        try:
            self._do_get()
        finally:
            slot.release()

    def _project_registry_path(self):
        from pathlib import Path
        from .repository_workspace import RepositoryWorkspaceError

        configured = str(os.environ.get("REVERSE_AGENT_PROJECT_REGISTRY", "")).strip()
        if configured:
            return Path(configured).expanduser().resolve()
        db_path = getattr(self.store, "db_path", "")
        if not db_path or str(db_path) == ":memory:":
            raise RepositoryWorkspaceError("project_registry_unconfigured")
        return Path(str(db_path)).resolve().parent / "project_workspaces.json"

    def _resolve_workspace_root(self):
        from pathlib import Path

        configured = str(getattr(self, "workspace_root", "") or "").strip()
        if not configured:
            configured = str(os.environ.get("REVERSE_AGENT_TASK_WORKSPACE_ROOT", "")).strip()
        if configured:
            return Path(configured).expanduser().resolve()
        db_path = getattr(self.store, "db_path", "")
        if db_path and str(db_path) != ":memory:":
            # Resolve the store file first, so a symlinked database keeps its workspaces.
            return (Path(str(db_path)).resolve().parent / "task_workspaces").resolve()
        from .run_store import memory_task_workspace_root
        return Path(memory_task_workspace_root(db_path) or ".platform_v1_runtime/task_workspaces").resolve()

    def _do_get(self) -> None:
        if not self._check_origin():
            return
        if self.path.split("?", 1)[0] == "/api/health":
            self._send_json(HTTPStatus.OK, {"ready": True})
            return
        if not self._check_local_client():
            return
        try:
            segments = self._segments()
            if segments == ["api", "platform", "status"]:
                self._send_json(HTTPStatus.OK, self._platform_status_response())
                return
            if segments == ["api", "platform", "accounts"]:
                self._send_json(HTTPStatus.OK, self._platform_accounts_response())
                return
            if segments == ["api", "platform", "doctor"]:
                from .system_doctor import SystemDoctor

                report = SystemDoctor(
                    store=self.store,
                    runtime_status_provider=self._platform_status_response,
                ).run()
                self._send_json(HTTPStatus.OK, report)
                return
            if segments == ["api", "capabilities"]:
                self._send_json(HTTPStatus.OK, self.capability_registry.response())
                return
            if segments == ["api", "projects", "versions"]:
                from urllib.parse import parse_qs
                from .local_versions import project_versions
                from .repository_workspace import RepositoryWorkspaceError

                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                if set(query) != {"repository"} or len(query["repository"]) != 1 or not query["repository"][0]:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "local_project_required"})
                    return
                try:
                    versions = project_versions(self.goal_service, self._project_registry_path(), query["repository"][0])
                except RepositoryWorkspaceError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": exc.code})
                    return
                self._send_json(HTTPStatus.OK, versions)
                return
            if segments == ["api", "projects"]:
                from .repository_workspace import RepositoryWorkspaceError, list_project_workspaces

                try:
                    reg_path = self._project_registry_path()
                    entries = list_project_workspaces(reg_path)
                    titles = {}
                    if any(entry.validation_profile == "offline_html" for entry in entries):
                        # Keep the first request as the label, even after later edits.
                        with self.store._lock:
                            titles = dict(self.store._conn.execute(
                                "SELECT repository,substr(title,1,64) FROM platform_goals WHERE rowid IN "
                                "(SELECT min(rowid) FROM platform_goals WHERE repository LIKE 'local/nerelan-app-%' "
                                "GROUP BY repository)"))
                except RepositoryWorkspaceError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": exc.code})
                    return
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "registry_path": str(reg_path),
                        "can_choose_local": self.project_picker is not None,
                        "projects": [{**entry.to_dict(), "validation_label": entry.validation_label,
                                      **({"app_title": titles.get(entry.repository, "")}
                                         if entry.validation_profile == "offline_html" else {})}
                                     for entry in entries],
                    },
                )
                return
            if segments == ["api", "goals"]:
                limit, cursor = parse_history_query(urlsplit(self.path).query)
                self._send_json(
                    HTTPStatus.OK,
                    self.goal_service.list_page(limit=limit, cursor=cursor),
                )
                return
            if segments == ["api", "inbox"]:
                items = self.inbox_service.list_items()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "items": [inbox_item_to_dict(item) for item in items],
                        "total": len(items),
                    },
                )
                return
            if segments == ["api", "roadmap"]:
                phases = self.roadmap_service.list_phases()
                self._send_json(HTTPStatus.OK, {"phases": phases, "total": len(phases)})
                return
            if segments == ["api", "runs"]:
                limit, cursor = parse_history_query(urlsplit(self.path).query)
                self._send_json(HTTPStatus.OK, self.run_read_model.list_runs(limit=limit, cursor=cursor))
                return
            if len(segments) == 3 and segments[:2] == ["api", "runs"]:
                try:
                    detail = self.run_read_model.run_detail(segments[2])
                except TaskStoreError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "run not found"})
                    return
                self._send_json(HTTPStatus.OK, detail)
                return
            if len(segments) == 3 and segments[:2] == ["api", "goals"]:
                try:
                    detail = self.goal_service.detail(segments[2])
                except TaskStoreError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "goal not found"})
                    return
                self._send_json(HTTPStatus.OK, detail)
                return
            if len(segments) == 4 and segments[:2] == ["api", "goals"] and segments[3] == "snapshot":
                # Home reads execution state, not routing forecasts. Keep that
                # first paint independent of slow full-detail/forecast reads.
                try:
                    snapshot = self.goal_service.timeline_snapshot(segments[2])
                except TaskStoreError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "goal not found"})
                    return
                self._send_json(HTTPStatus.OK, snapshot)
                return
            if segments == ["api", "windows"]:
                windows = self.control_store.list_windows()
                self._send_json(
                    HTTPStatus.OK,
                    {"windows": [window_to_dict(window) for window in windows], "total": len(windows)},
                )
                return
            if len(segments) == 4 and segments[:2] == ["api", "goals"] and segments[3] == "timeline":
                try:
                    snapshot = self.goal_service.timeline_snapshot(segments[2])
                except TaskStoreError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "goal not found"})
                    return
                timeline = self.run_read_model.goal_timeline(snapshot)
                resets = getattr(self, "goal_quota_resets", None)
                if resets is not None:
                    try:
                        timeline["quota_resets"] = resets(snapshot)
                    except Exception:  # noqa: BLE001 - the timeline still renders without them
                        timeline["quota_resets"] = []
                try:
                    timeline["retry"] = self.goal_service.retry_options(segments[2])
                except TaskStoreError:
                    pass  # the timeline still renders; the UI then offers no retry
                self._send_json(HTTPStatus.OK, timeline)
                return
            if len(segments) == 4 and segments[:2] == ["api", "goals"] and segments[3] == "agent-plan":
                from .agent_planner import planner_status_payload
                self._send_json(HTTPStatus.OK, dict(planner_status_payload(self.agent_planner, segments[2])))
                return
            if len(segments) == 4 and segments[:3] == ["api", "agent-policy", "jobs"]:
                if self.agent_policy is None:
                    raise TaskStoreError("agent_policy_unavailable")
                self._send_json(HTTPStatus.OK, self.agent_policy.get(segments[3]))
                return
            if segments == ["api", "windows", "policy"]:
                # The delegated policy authority is retired (#1575); the
                # renderer reads this as "use the Owner window".
                self._send_json(HTTPStatus.OK, {"available": False, "reason": "trusted_policy_unavailable"})
                return
            if len(segments) == 4 and segments[:2] == ["api", "windows"] and segments[3] == "receipts":
                limit, cursor = parse_history_query(urlsplit(self.path).query)
                page = self.control_store.list_receipts_page(window_id=segments[2], limit=limit, cursor=cursor)
                self._send_json(HTTPStatus.OK, {"items": [item.__dict__ for item in page["items"]],
                                               "next_cursor": page["next_cursor"]})
                return
            if (
                len(segments) == 4
                and segments[:2] == ["api", "windows"]
                and segments[3] == "summary"
            ):
                try:
                    summary = self.autonomy_service.summary(segments[2])
                except TaskStoreError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "window not found"})
                    return
                self._send_json(HTTPStatus.OK, summary)
                return
            if (
                len(segments) == 4
                and segments[:2] == ["api", "windows"]
                and segments[3] == "report"
            ):
                from .window_report import build_report
                try:
                    report = build_report(self.control_store, self.store, segments[2])
                except TaskStoreError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "window not found"})
                    return
                self._send_json(HTTPStatus.OK, report)
                return
            if (len(segments) == 5 and segments[:2] == ["api", "tasks"] and segments[3] == "changes"):
                from .repository_workspace import RepositoryWorkspaceError
                from .task_diff import task_file_diff
                if urlsplit(self.path).query or not re.fullmatch(r"[0-9]{1,6}", segments[4]):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_change_index"})
                    return
                try:
                    task = self.store.get_task(segments[2])
                    index = int(segments[4])
                    if index >= len(task.changed_files):
                        raise TaskStoreError("change_not_found")
                    change = task_file_diff(task, index, self._project_registry_path(), self._resolve_workspace_root())
                except (TaskStoreError, RepositoryWorkspaceError):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "change_not_found"})
                    return
                self._send_json(HTTPStatus.OK, change)
                return
            if len(segments) == 2 and segments == ["api", "tasks"]:
                self._send_json(HTTPStatus.OK, self._list_tasks_response())
                return
            if (
                len(segments) == 4
                and segments[:2] == ["api", "tasks"]
                and segments[3] == "events"
            ):
                try:
                    task = self.store.get_task(segments[2])
                except TaskStoreError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "task not found"})
                    return
                events_out = []
                for e in task.events:
                    meta = _attr(e, "metadata", "")
                    if isinstance(meta, str):
                        meta = {"raw": meta}
                    elif isinstance(meta, Mapping) and not isinstance(meta, dict):
                        meta = dict(meta)
                    events_out.append({
                        "id": _attr(e, "id", ""),
                        "task_id": _attr(e, "task_id", ""),
                        "type": _attr(e, "type", "EXECUTOR_FINISHED"),
                        "timestamp": _attr(e, "timestamp", ""),
                        "title": _attr(e, "title", ""),
                        "description": _attr(e, "description", ""),
                        "raw_log": _attr(e, "raw_log", ""),
                        "metadata": meta,
                    })
                self._send_json(
                    HTTPStatus.OK,
                    {"task_id": task.id, "events": events_out},
                )
                return
            if len(segments) == 4 and segments[:2] == ["api", "tasks"] and segments[3] == "delivery-status":
                from .local_delivery_status import delivery_status
                try:
                    task = self.store.get_task(segments[2], event_limit=0)
                except TaskStoreError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "task not found"})
                    return
                summary = delivery_status(self.store, self.control_store, task,
                                          self._project_registry_path(), self._resolve_workspace_root())
                self._send_json(HTTPStatus.OK, summary)
                return
            if len(segments) == 3 and segments[:2] == ["api", "tasks"]:
                try:
                    task = self.store.get_task(segments[2])
                except TaskStoreError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "task not found"})
                    return
                self._send_json(HTTPStatus.OK, self._task_response(task, detail_get=True))
                return
            if len(segments) == 2 and segments == ["api", "repositories"]:
                adapter = getattr(self, "github_adapter", None)
                if adapter is None:
                    self._send_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"error": "github_adapter_unavailable"},
                    )
                    return
                try:
                    repos = adapter.discover_repositories()
                except Exception as exc:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "repository_discovery_failed"},
                    )
                    return
                repo_list = []
                for repo in repos:
                    if hasattr(repo, "to_dict"):
                        repo_list.append(repo.to_dict())
                    elif isinstance(repo, Mapping):
                        repo_list.append({
                            "full_name": str(repo.get("full_name", "")),
                            "html_url": str(repo.get("html_url", "")),
                            "is_private": bool(repo.get("is_private", False)),
                            "visibility": str(repo.get("visibility", "")),
                            "default_branch": str(repo.get("default_branch", "")),
                        })
                self._send_json(HTTPStatus.OK, {"repositories": repo_list, "total": len(repo_list)})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "route not found"})
        except HistoryPaginationError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_history_pagination"})
        except Exception:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "internal task service error"},
            )

    def _choose_local_project(self) -> None:
        from .repository_workspace import RepositoryWorkspaceError, register_desktop_project

        if self._read_json() or urlsplit(self.path).query:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "project_selection_host_only"})
            return
        if self.project_picker is None:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "project_picker_unavailable"})
            return
        if not _PROJECT_PICKER_LOCK.acquire(blocking=False):
            self._send_json(HTTPStatus.CONFLICT, {"error": "project_picker_busy"})
            return
        try:
            path = self._project_registry_path()
            choice = self.project_picker()
            if choice is None:
                self._send_json(HTTPStatus.OK, {"project": None})
                return
            folder, profile = choice
            if profile:
                from .repository_workspace import load_project_workspaces
                from pathlib import Path as _Path
                try:
                    resolved = _Path(folder).resolve(strict=True)
                    existing = load_project_workspaces(path)
                    if any(
                        item.repo_dir.resolve() == resolved
                        and (item.validation_commands or item.validation_profile)
                        for item in existing.values()
                    ):
                        profile = ""
                except OSError:
                    pass
            entry = register_desktop_project(path, folder, profile)
        except RepositoryWorkspaceError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": exc.code})
            return
        finally:
            _PROJECT_PICKER_LOCK.release()
        project = entry.to_dict()
        project.pop("validation_commands")
        self._send_json(HTTPStatus.OK, {"project": project, "validation_label": entry.validation_label})

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_origin():
            return
        if not self._check_local_client():
            return
        try:
            segments = self._segments()
            if len(segments) == 3 and segments[:2] == ["api", "desktop-assistants"]:
                if self._read_json() or urlsplit(self.path).query or segments[2] not in {"codex", "claude_code"}:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "assistant_request_invalid"})
                    return
                if self.desktop_assistants is None:
                    raise TaskStoreError("assistant_unavailable")
                self._send_json(HTTPStatus.OK, self.desktop_assistants.use(segments[2]))
                return
            if len(segments) == 4 and segments[:2] == ["api", "tasks"] and segments[3] == "stop-local":
                from .local_drafts import stop_desktop_task
                if self._read_json() or urlsplit(self.path).query:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "desktop_stop_request_invalid"})
                    return
                self._send_json(HTTPStatus.ACCEPTED, stop_desktop_task(self.control_store, segments[2]))
                return
            if len(segments) == 4 and segments[:2] == ["api", "tasks"] and segments[3] == "export-local":
                from .local_versions import export_local_version
                from .repository_workspace import RepositoryWorkspaceError
                payload = self._read_json()
                if (set(payload) != {"version"} or payload["version"] not in ("saved", "original", "try")
                        or urlsplit(self.path).query):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "local_version_invalid"})
                    return
                if self.version_picker is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "project_picker_unavailable"})
                    return
                if not _PROJECT_PICKER_LOCK.acquire(blocking=False):
                    self._send_json(HTTPStatus.CONFLICT, {"error": "project_picker_busy"})
                    return
                try:
                    task = self.store.get_task(segments[2])
                    if payload["version"] == "try":
                        from .local_versions import try_local_version
                        from .project_picker import confirm_trial
                        result = try_local_version(task, self._project_registry_path(), confirm_trial)
                    else:
                        result = export_local_version(task, self._project_registry_path(),
                                                      payload["version"], self.version_picker)
                except RepositoryWorkspaceError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": exc.code})
                    return
                finally:
                    _PROJECT_PICKER_LOCK.release()
                self._send_json(HTTPStatus.OK, result)
                return
            if segments == ["api", "projects", "create-app"]:
                from .local_apps import create_app
                from .repository_workspace import RepositoryWorkspaceError
                payload = self._read_json()
                if set(payload) != {"operation_id"} or urlsplit(self.path).query:
                    raise TaskStoreError("app_request_invalid")
                if self.project_picker is None:
                    raise TaskStoreError("project_picker_unavailable")
                try:
                    entry = create_app(self._project_registry_path(), payload["operation_id"])
                except RepositoryWorkspaceError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": exc.code})
                    return
                self._send_json(HTTPStatus.OK, {"project": entry.to_dict(), "validation_label": entry.validation_label})
                return
            if len(segments) == 4 and segments[:2] == ["api", "tasks"] and segments[3] == "preview-local":
                from .local_apps import preview_app
                from .repository_workspace import RepositoryWorkspaceError
                if self._read_json() or urlsplit(self.path).query or self.version_picker is None:
                    raise TaskStoreError("app_request_invalid")
                try:
                    result = preview_app(self.store.get_task(segments[2]), self._project_registry_path())
                except RepositoryWorkspaceError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": exc.code})
                    return
                self._send_json(HTTPStatus.OK, result)
                return
            if segments == ["api", "projects", "choose-local"]:
                self._choose_local_project()
                return
            if segments == ["api", "projects"]:
                from .repository_workspace import (
                    RepositoryWorkspaceError,
                    normalize_repository_identity,
                    register_project_workspace,
                )

                payload = self._read_json()
                if not isinstance(payload, dict):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json_object"})
                    return
                # Never accept arbitrary shell validation_commands from HTTP clients (AGENTS.md).
                if payload.get("validation_commands") or "validation_profile" in payload:
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"error": "validation_commands_host_config_only"},
                    )
                    return
                try:
                    reg_path = self._project_registry_path()
                    repo_id = normalize_repository_identity(str(payload.get("repository") or ""))
                    entry = register_project_workspace(
                        reg_path,
                        repository=repo_id,
                        repo_dir=str(payload.get("repo_dir") or ""),
                        mode=str(payload.get("mode") or "local"),
                        default_branch=str(payload.get("default_branch") or ""),
                        create_only=True,
                    )
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "repository_workspace_mismatch"})
                    return
                except RepositoryWorkspaceError as exc:
                    status = HTTPStatus.CONFLICT if exc.code == "project_already_registered" else HTTPStatus.BAD_REQUEST
                    self._send_json(status, {"error": exc.code})
                    return
                self._send_json(HTTPStatus.OK, {"project": entry.to_dict()})
                return
            if segments == ["api", "projects", "unregister"]:
                from .repository_workspace import (
                    RepositoryWorkspaceError,
                    normalize_repository_identity,
                    unregister_project_workspace,
                )

                payload = self._read_json()
                if not isinstance(payload, dict):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json_object"})
                    return
                try:
                    reg_path = self._project_registry_path()
                    repo_id = normalize_repository_identity(str(payload.get("repository") or ""))
                    removed = unregister_project_workspace(reg_path, repo_id, from_client=True)
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "repository_workspace_mismatch"})
                    return
                except RepositoryWorkspaceError as exc:
                    protected = exc.code in {"github_project_unregister_host_config_only", "host_configured_project_unregister_forbidden"}
                    self._send_json(HTTPStatus.FORBIDDEN if protected else HTTPStatus.BAD_REQUEST, {"error": exc.code})
                    return
                self._send_json(HTTPStatus.OK, {"removed": removed})
                return
            if len(segments) == 4 and segments[:2] == ["api", "tasks"] and segments[3] == "delivery-recovery":
                from .delivery_recovery import recover
                code, result = recover(self, segments[2], self._read_json())
                self._send_json(HTTPStatus(code), result)
                return
            if (
                len(segments) == 4
                and segments[:2] == ["api", "tasks"]
                and segments[3] == "deliver-local"
            ):
                from pathlib import Path
                from .local_delivery import _deliver_local_locked
                from .delivery_writer import delivery_writer
                from .repository_workspace import (
                    RepositoryWorkspaceError,
                    load_project_workspaces,
                    resolve_repository_workspace,
                )

                payload = self._read_json(optional=True)
                if not isinstance(payload, dict):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json_object"})
                    return
                # Never accept arbitrary worktree_path, validation_commands, or allow_unvalidated from HTTP clients.
                if payload.get("worktree_path") or payload.get("validation_commands") or "validation_profile" in payload:
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"error": "host_derived_delivery_inputs_required"},
                    )
                    return
                if "allow_unvalidated" in payload:
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"error": "allow_unvalidated_host_config_only"},
                    )
                    return
                from .delivery_intent import valid_request
                attempt = payload.get("save_attempt_id", "")
                previous = payload.get("after_not_updated", "")
                if (not valid_request(attempt, previous)
                        or ("save_attempt_id" in payload and not attempt)
                        or ("after_not_updated" in payload and not previous)
                        or (attempt and (set(payload) - {"save_attempt_id", "after_not_updated", "target_branch"}
                                         or not isinstance(payload.get("target_branch", ""), str)))):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_save_attempt"})
                    return
                task_id = segments[2]
                with delivery_writer(self.store, task_id) as (error, writer):
                    if error:
                        self._send_json(HTTPStatus.CONFLICT, {"error": error})
                        return
                    task = self.store.get_task(task_id)
                    if task.status not in {"READY_FOR_REVIEW", "COMPLETED"}:
                        self._send_json(
                            HTTPStatus.CONFLICT,
                            {"error": "task_not_deliverable", "status": task.status},
                        )
                        return
                    try:
                        goal_id = self.control_store.goal_id_for_task(task_id) or task_id
                    except TaskStoreError:
                        goal_id = task_id
                    try:
                        reg_path = self._project_registry_path()
                        env = {**os.environ, "REVERSE_AGENT_PROJECT_REGISTRY": str(reg_path)}
                        binding = resolve_repository_workspace(task.repository, environ=env)
                        reg_entry = load_project_workspaces(reg_path).get(binding.repository)
                    except RepositoryWorkspaceError as exc:
                        self._send_json(HTTPStatus.CONFLICT, {"error": exc.code})
                        return
                    val_cmds = reg_entry.validation_commands if reg_entry is not None else ()
                    ws_base = self._resolve_workspace_root()
                    wt_path = (ws_base / task_id).resolve()
                    if ws_base not in wt_path.parents:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_task_worktree_path"})
                        return
                    delivery_root = Path(reg_path).parent / "deliveries"
                    request = ""
                    if reg_entry and reg_entry.validation_profile == "offline_html" and goal_id != task_id:
                        goal = self.control_store.get_goal(goal_id)
                        request = "\n".join((goal.objective, *goal.acceptance_criteria))

                    def registration_identity():
                        try:
                            entry = load_project_workspaces(reg_path).get(binding.repository)
                            if (entry is not None and entry == reg_entry
                                    and entry.repo_dir.resolve(strict=True) == binding.repo_dir
                                    and resolve_repository_workspace(task.repository, environ=env) == binding
                                    and (ws_base / task_id).resolve(strict=True) == wt_path):
                                return str(reg_path.resolve(strict=True)), binding.repository, binding.mode
                        except RepositoryWorkspaceError:
                            pass
                        return ()

                    result = _deliver_local_locked(
                        self.store, writer=writer,
                        task_id=task_id,
                        goal_id=goal_id,
                        worktree_path=wt_path,
                        repo_dir=binding.repo_dir,
                        delivery_root=delivery_root,
                        validation_commands=val_cmds or (),
                        validation_profile=reg_entry.validation_profile if reg_entry else "",
                        app_request=request,
                        target_branch=str(payload.get("target_branch") or ""),
                        save_attempt_id=attempt,
                        after_not_updated=previous,
                        registration_identity=registration_identity,
                        allow_unvalidated=False,
                    )
                status_code = HTTPStatus.OK if result.status == "DELIVERED" else HTTPStatus.CONFLICT
                self._send_json(
                    status_code,
                    {
                        "status": result.status,
                        **({"not_updated_digest": result.not_updated_digest} if result.not_updated_digest else {}),
                        "reason": result.reason,
                        "goal_id": result.goal_id,
                        "task_id": result.task_id,
                        "repository": result.repository,
                        "branch": result.branch,
                        "commit_sha": result.commit_sha,
                        **({"first_version": True} if result.first_version else {}),
                        "patch_path": result.patch_path,
                        "manifest_path": result.manifest_path,
                        "changed_files": list(result.changed_files),
                        "validations": [v.to_dict() for v in result.validations],
                    },
                )
                return
            if len(segments) == 5 and segments[:2] == ['api', 'tasks'] and segments[3] == 'context':
                from .context_builder import ContextBuilderError
                if self.context_recovery is None:
                    self._send_json(HTTPStatus.CONFLICT, {'error': 'context_service_unavailable'})
                    return
                payload = self._read_json(optional=True)
                task_id, action = segments[2], segments[4]
                try:
                    if action == 'packet':
                        result = self.context_recovery.packet(task_id, budget_bytes=payload.get('budget_bytes', 16384))
                    elif action == 'retrieve':
                        if not isinstance(payload.get('refs', []), list):
                            raise ContextBuilderError('context_invalid_argument')
                        result = self.context_recovery.retrieve(task_id,
                            expected_snapshot=payload.get('expected_snapshot', ''),
                            query=payload.get('query', ''), refs=tuple(payload.get('refs', ())),
                            budget_bytes=payload.get('budget_bytes', 4096), limit=payload.get('limit', 8))
                    elif action == 'summary':
                        result = self.context_recovery.summarize(task_id,
                            expected_snapshot=payload.get('expected_snapshot', ''), timeout=payload.get('timeout', 90))
                    elif action == 'handoff':
                        result = self.context_recovery.handoff(task_id,
                            expected_snapshot=payload.get('expected_snapshot', ''),
                            from_agent=payload.get('from_agent', ''), to_agent=payload.get('to_agent', ''))
                    elif action == 'recover':
                        result = self.context_recovery.recover(task_id,
                            handoff_id=payload.get('handoff_id', ''), agent_id=payload.get('agent_id', ''),
                            budget_bytes=payload.get('budget_bytes', 16384))
                    else:
                        self._send_json(HTTPStatus.NOT_FOUND, {'error': 'route not found'})
                        return
                except ContextBuilderError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {'error': exc.code})
                    return
                self._send_json(HTTPStatus.OK, result)
                return
            if (
                len(segments) == 4
                and segments[:2] == ["api", "runs"]
                and segments[3] == "cancel"
            ):
                try:
                    payload = self._read_json(optional=True)
                except TaskStoreError:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "cancel_request_must_be_empty"},
                    )
                    return
                if payload:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "cancel_request_must_be_empty"},
                    )
                    return
                try:
                    outcome = self.store.cancel_queued_task(segments[2])
                except TaskStoreError as exc:
                    if str(exc).startswith("task_not_found:"):
                        self._send_json(
                            HTTPStatus.NOT_FOUND, {"error": "run_not_found"}
                        )
                    else:
                        self._send_json(
                            HTTPStatus.INTERNAL_SERVER_ERROR,
                            {"error": "queue_cancel_failed"},
                        )
                    return
                except Exception:
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "queue_cancel_failed"},
                    )
                    return
                if outcome.status == "UNAVAILABLE":
                    self._send_json(
                        HTTPStatus.CONFLICT,
                        {
                            "error": "queue_cancel_unavailable",
                            "reason_code": outcome.reason_code,
                        },
                    )
                    return
                self._send_json(HTTPStatus.OK, {"status": outcome.status})
                return
            if segments == ["api", "inbox"]:
                item = self.inbox_service.capture(self._read_json())
                self._send_json(HTTPStatus.CREATED, inbox_item_to_dict(item))
                return
            if (
                len(segments) == 4
                and segments[:2] == ["api", "inbox"]
                and segments[3] == "promote"
            ):
                result = self.inbox_service.promote(segments[2])
                self._send_json(HTTPStatus.OK, result)
                return
            if (
                len(segments) == 4
                and segments[:2] == ["api", "inbox"]
                and segments[3] == "dismiss"
            ):
                item = self.inbox_service.dismiss(segments[2])
                self._send_json(HTTPStatus.OK, inbox_item_to_dict(item))
                return
            if segments == ["api", "roadmap"]:
                phase = self.roadmap_service.create_phase(self._read_json())
                self._send_json(HTTPStatus.CREATED, self.roadmap_service.get_phase(phase.id))
                return
            if (
                len(segments) == 4
                and segments[:2] == ["api", "roadmap"]
                and segments[3] in {"attach", "detach"}
            ):
                payload = self._read_json()
                goal_id = str(payload.get("goal_id", "")).strip()
                if not goal_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "goal_id_required"})
                    return
                if segments[3] == "attach":
                    phase = self.roadmap_service.attach(segments[2], goal_id)
                else:
                    phase = self.roadmap_service.detach(segments[2], goal_id)
                self._send_json(HTTPStatus.OK, phase)
                return
            if segments == ["api", "goals"]:
                payload = self._read_json()
                if (
                    isinstance(payload, dict)
                    and payload.get("executor_kind") == "codex"
                    and not str(payload.get("binding_ref") or "").strip()
                    and not str(payload.get("model_profile_ref") or "").strip()
                    and self.desktop_assistants is not None
                ):
                    chosen = self.desktop_assistants.use("codex")
                    ref = str(chosen.get("binding_ref") or "").strip() if isinstance(chosen, dict) else ""
                    if ref:
                        payload = {**payload, "binding_ref": ref}
                goal = self.goal_service.create(payload)
                self._send_json(HTTPStatus.CREATED, self._goal_change_response(goal))
                return
            if len(segments) == 4 and segments[:2] == ["api", "goals"]:
                payload = self._read_json(optional=True)
                action = segments[3]
                revision = self._expected_revision(payload)
                if action == "plan":
                    result = self.goal_service.plan(
                        segments[2],
                        expected_revision=revision,
                        acceptance_criteria=payload.get("acceptance_criteria", ()),
                        tasks=payload.get("tasks", ()),
                    )
                    response = self._goal_change_response(result.goal)
                    response["quota_fit"] = result.quota_fit
                    response["planner"] = result.planner
                    response["spec_kit_available"] = result.spec_kit_available
                    self._send_json(HTTPStatus.OK, response)
                    return
                if action == "approve":
                    goal = self.goal_service.approve(
                        segments[2], expected_revision=revision,
                        policy_ref=str(payload.get("policy_ref", "")),
                    )
                    self._send_json(HTTPStatus.OK, self._goal_change_response(goal))
                    return
                if action == "amend":
                    configuration = {
                        key: payload[key] for key in (
                            "repository", "executor_kind", "orchestration_mode", "binding_ref"
                        ) if key in payload
                    }
                    if any(not isinstance(value, str) for value in configuration.values()):
                        raise TaskStoreError("goal_configuration_invalid")
                    goal = self.goal_service.amend(
                        segments[2], expected_revision=revision,
                        objective=str(payload.get("objective", "")),
                        **configuration,
                    )
                    self._send_json(HTTPStatus.OK, self._goal_change_response(goal))
                    return
                if action == "agent-plan":
                    if self.agent_planner is None:
                        raise TaskStoreError("agent_planner_unavailable")
                    self._send_json(HTTPStatus.ACCEPTED,
                                    self.agent_planner.start(segments[2], expected_revision=revision))
                    return
                if action == "launch":
                    goal = self.goal_service.launch(
                        segments[2], expected_revision=revision,
                        window_id=str(payload.get("window_id", "")),
                    )
                    self._send_json(HTTPStatus.OK, self.goal_service.detail(goal.id))
                    return
            if (len(segments) == 6 and segments[:2] == ["api", "goals"] and segments[3] == "tasks"
                    and segments[5] == "retry"):
                # Owner decision 2026-11-12 A: retry a stopped step inside the Goal's active window.
                payload = self._read_json(optional=True)
                binding_ref = payload.get("binding_ref", "")
                if not isinstance(binding_ref, str):
                    raise TaskStoreError("owner_retry_model_invalid")
                self.goal_service.owner_retry(segments[2], segments[4],
                                              expected_revision=self._expected_revision(payload),
                                              binding_ref=binding_ref)
                self._send_json(HTTPStatus.OK, self.goal_service.detail(segments[2]))
                return
            if segments[:2] == ["api", "agent-policy"]:
                if self.agent_policy is None:
                    raise TaskStoreError("agent_policy_unavailable")
                if segments == ["api", "agent-policy", "interpret"]:
                    payload = self._read_json()
                    self._send_json(HTTPStatus.ACCEPTED, self.agent_policy.interpret(str(payload.get("text", ""))))
                    return
                if len(segments) == 5 and segments[2] == "jobs" and segments[4] == "apply":
                    self._discard_bounded_request_body()
                    self._send_json(HTTPStatus.OK, self.agent_policy.apply(segments[3]))
                    return
            if segments == ["api", "quick-start", "draft"]:
                # Creates and plans Goals only; activation still needs the Owner's confirmation.
                if self.quick_start is None:
                    self._discard_bounded_request_body()
                    raise TaskStoreError("quick_start_unavailable")
                payload = self._read_json()
                if not isinstance(payload, dict) or not all(
                        isinstance(payload.get(key, ""), str) for key in ("text", "repository", "preset")):
                    raise TaskStoreError("quick_start_request_invalid")
                self._send_json(HTTPStatus.CREATED, self.quick_start.draft(
                    payload.get("text", ""), payload.get("repository", ""), preset=payload.get("preset", "")))
                return
            if segments == ["api", "owner-window", "activate"]:
                # Owner decision 2026-11-09: Start on the confirmation card activates. The
                # local client session authenticates; the card digest pins what was shown.
                if self.owner_window_activate is None:
                    self._discard_bounded_request_body()
                    raise TaskStoreError("owner_window_activation_unavailable")
                payload = self._read_json()
                card_digest = payload.pop("card_digest", None) if isinstance(payload, dict) else None
                request = owner_window_request(payload)
                window = self.owner_window_activate(request.pop("goal_ids"), card_digest=card_digest, **request)
                self._send_json(HTTPStatus.CREATED, window_to_dict(window))
                return
            if segments == ["api", "owner-window", "request"]:
                # Read-only: presets and the window request one gives for these Goals.
                if self.owner_window_card_request is None:
                    self._discard_bounded_request_body()
                    raise TaskStoreError("owner_window_preflight_unavailable")
                payload = self._read_json()
                if not isinstance(payload.get("preset", ""), str):
                    raise TaskStoreError("owner_window_request_invalid")
                self._send_json(HTTPStatus.OK, self.owner_window_card_request(
                    payload.get("goal_ids"), payload.get("preset", "")))
                return
            if segments == ["api", "owner-window", "preflight"]:
                # Read-only report for the confirmation card; it authorizes nothing.
                if self.owner_window_preflight is None:
                    self._discard_bounded_request_body()
                    raise TaskStoreError("owner_window_preflight_unavailable")
                request = owner_window_request(self._read_json())
                self._send_json(HTTPStatus.OK, self.owner_window_preflight(request.pop("goal_ids"), **request))
                return
            if segments == ["api", "windows", "activate"]:
                # Native session possession authenticates the client, not a human
                # selection. No host-native Goal confirmation channel exists yet.
                # Do not accept renderer assertions (including ACTIVATE) as proof.
                # Reject before JSON parsing; incomplete framed bodies must not
                # turn this policy denial into a timeout/500.
                self._discard_bounded_request_body()
                raise TaskStoreError("owner_selection_confirmation_unavailable")
            if (
                len(segments) == 4
                and segments[:2] == ["api", "windows"]
                and segments[3] == "stop"
            ):
                payload = self._read_json(optional=True)
                window = self.control_store.stop_window(
                    segments[2], reason=str(payload.get("reason", "owner_stopped"))
                )
                self._send_json(HTTPStatus.OK, window_to_dict(window))
                return
            if (
                len(segments) == 4
                and segments[:2] == ["api", "tasks"]
                and segments[3] == "publish"
            ):
                payload = self._read_json()
                window_id = str(payload.get("window_id", ""))
                goal, bound_window = self._task_owner(segments[2])
                if (goal or bound_window) and (not bound_window or window_id != bound_window):
                    self._send_json(HTTPStatus.CONFLICT, {"error": "publication_window_mismatch"})
                    return
                publication = self.publication_controller.publish(
                    segments[2],
                    window_id=window_id,
                    base_branch=str(payload.get("base_branch", "")),
                    allowed_paths=payload.get("allowed_paths", ()),
                    title=str(payload.get("title", "")),
                    body=str(payload.get("body", "")),
                )
                self._send_json(HTTPStatus.OK, publication.__dict__)
                return
            if segments == ["api", "tasks"]:
                payload = self._read_json()
                task = self._create_task_from_payload(payload, require_repository_for_opencode=True)
                self._send_json(HTTPStatus.CREATED, self._task_response(task))
                return
            if (
                len(segments) == 4
                and segments[:2] == ["api", "tasks"]
                and segments[3] == "execute"
            ):
                # An unknown task is refused (409) before the body is read.
                self.store.get_task(segments[2])
                workspace_root = os.environ.get(
                    "REVERSE_AGENT_TASK_WORKSPACE_ROOT", ""
                )
                payload = self._read_json(optional=True)
                command_id = str(payload.get("validation_command_id", "")) if payload else ""
                if not workspace_root:
                    try:
                        from .run_store import memory_task_workspace_root
                        db_path = self.store.db_path
                        workspace_root = memory_task_workspace_root(db_path) or os.path.join(
                            os.path.dirname(db_path) or ".", "task_workspaces")
                    except Exception:
                        workspace_root = os.path.join(
                            tempfile.gettempdir(), "issue151_task_workspaces"
                        )
                    os.makedirs(workspace_root, exist_ok=True)
                try:
                    task = self.store.get_task(segments[2])
                except TaskStoreError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "task not found"})
                    return
                if task.orchestration_mode == "sequential_team":
                    dur_svc = DurableExecutionService(
                        store=self.store,
                        router=self.router,
                        lease_provider=getattr(self, "lease_provider", None),
                        binding_resolver=getattr(self, "binding_resolver", None),
                        execution_authority_sha=getattr(
                            self, "execution_authority_sha", ""
                        ),
                        planning_sha=getattr(
                            self, "planning_sha", ""
                        ),
                    )
                    try:
                        outcome = dur_svc.execute_durable_sequential_team(
                            task_id=segments[2],
                            workspace_root=workspace_root,
                            lease_owner="task-api",
                        )
                    except TaskExecutionError as exc:
                        if "task_not_found" in str(exc):
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": "task not found"})
                            return
                        self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                        return
                    except ExecutorRuntimeError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                        return
                    task = self.store.get_task(segments[2])
                    self._send_json(HTTPStatus.OK, self._task_response(task))
                    return
                elif task.orchestration_mode == "single":
                    dur_svc = DurableExecutionService(
                        store=self.store,
                        router=self.router,
                        lease_provider=getattr(self, "lease_provider", None),
                        binding_resolver=getattr(self, "binding_resolver", None),
                        execution_authority_sha=getattr(
                            self, "execution_authority_sha", ""
                        ),
                        planning_sha=getattr(
                            self, "planning_sha", ""
                        ),
                    )
                    try:
                        outcome = dur_svc.execute_durable_single(
                            task_id=segments[2],
                            workspace_root=workspace_root,
                            lease_owner="task-api",
                        )
                    except TaskExecutionError as exc:
                        if "task_not_found" in str(exc):
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": "task not found"})
                            return
                        self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                        return
                    except ExecutorRuntimeError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                        return
                    task = self.store.get_task(segments[2])
                    self._send_json(HTTPStatus.OK, self._task_response(task))
                    return
                else:
                    execution_service = TaskExecutionService(
                        store=self.store,
                        router=self.router,
                        lease_provider=getattr(self, "lease_provider", None),
                        binding_resolver=getattr(self, "binding_resolver", None),
                    )
                    try:
                        outcome = execution_service.execute(
                            task_id=segments[2],
                            workspace_root=workspace_root,
                            validation_command_id=command_id or "git_diff_check",
                        )
                    except TaskExecutionError as exc:
                        if "task_not_found" in str(exc):
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": "task not found"})
                            return
                        self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                        return
                    except ExecutorRuntimeError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                        return
                    task = self.store.get_task(segments[2])
                    self._send_json(HTTPStatus.OK, self._task_response(task))
                    return
            if (
                len(segments) == 4
                and segments[:2] == ["api", "tasks"]
                and segments[3] == "resume"
            ):
                # An unknown task is refused (409) before the body is read.
                self.store.get_task(segments[2])
                try:
                    task = self.store.get_task(segments[2])
                except TaskStoreError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "task not found"})
                    return
                if task.orchestration_mode not in ("sequential_team", "single"):
                    self._send_json(HTTPStatus.CONFLICT, {
                        "error": f"not_durable_mode:{task.orchestration_mode}"
                    })
                    return
                run = self.store._find_active_durable_run(segments[2])
                if run is None:
                    self._send_json(HTTPStatus.CONFLICT, {
                        "error": "no_active_durable_run_to_resume"
                    })
                    return
                dur_svc = DurableExecutionService(
                    store=self.store,
                    router=self.router,
                    lease_provider=getattr(self, "lease_provider", None),
                    binding_resolver=getattr(self, "binding_resolver", None),
                    execution_authority_sha=getattr(
                        self, "execution_authority_sha", ""
                    ),
                    planning_sha=getattr(
                        self, "planning_sha", ""
                    ),
                )
                try:
                    if task.orchestration_mode == "single":
                        outcome = dur_svc.resume_single(
                            task_id=segments[2],
                            lease_owner="task-api-resume",
                        )
                    else:
                        outcome = dur_svc.resume_sequential_team(
                            task_id=segments[2],
                            lease_owner="task-api-resume",
                        )
                except DurableResumeError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                except TaskExecutionError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                task = self.store.get_task(segments[2])
                self._send_json(HTTPStatus.OK, self._task_response(task))
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "route not found"})
        except (DuplicateTaskError, InvalidTransitionError, TaskStoreError) as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except ExecutorRuntimeError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "internal task service error"},
            )

    def _create_task_from_payload(self, payload: dict[str, Any], *, require_repository_for_opencode: bool = False) -> Any:
        title = str(payload.get("title", "")).strip()
        if not title:
            raise TaskStoreError("title_required")
        executor_kind = str(payload.get("executor_kind", "deterministic_fixture"))
        if executor_kind not in ("deterministic_fixture", "opencode", "codex", "claude_code"):
            raise TaskStoreError(f"unsupported_executor_kind:{executor_kind}")
        repository = str(payload.get("repository", "")).strip()
        if require_repository_for_opencode and executor_kind == "opencode" and not repository:
            raise TaskStoreError("repository_required_for_opencode")
        if executor_kind in {"codex", "claude_code"} and (not repository or not payload.get("binding_ref")):
            # Checked before the legacy default so a native task never targets it silently.
            raise TaskStoreError(f"{executor_kind}_repository_and_binding_required")
        if not repository:
            repository = "dddd2024/reverse-agent"
        orchestration_mode = str(payload.get("orchestration_mode", "single"))
        branch = str(payload.get("branch", ""))
        if executor_kind in {"codex", "claude_code"}:
            if not repository or not payload.get("binding_ref"):
                raise TaskStoreError(f"{executor_kind}_repository_and_binding_required")
            if orchestration_mode != "single":
                raise TaskStoreError(f"{executor_kind}_single_mode_only")
            if not branch:
                from .functional_validation import repository_base
                branch = repository_base(repository)
        return self.store.create_task(
            title=title,
            repository=repository,
            executor_kind=executor_kind,
            model_profile_ref=str(payload.get("model_profile_ref", "")),
            binding_ref=str(payload.get("binding_ref", "")),
            permission_profile=str(payload.get("permission_profile", "ASK_FOR_APPROVAL")),
            policy_ref=str(payload.get("policy_ref", "")),
            workspace=str(payload.get("workspace", "")),
            branch=branch,
            idempotency_key=str(payload.get("idempotency_key", "")),
            orchestration_mode=orchestration_mode,
        )

    @staticmethod
    def _expected_revision(payload: Mapping[str, Any]) -> int:
        try:
            revision = int(payload.get("expected_revision", 0))
        except (TypeError, ValueError) as exc:
            raise TaskStoreError("expected_revision_invalid") from exc
        if revision < 1:
            raise TaskStoreError("expected_revision_invalid")
        return revision

    def _list_tasks_response(self) -> dict[str, Any]:
        # The list is polled; each task's events and evidence are read from
        # /api/tasks/<id> when its page opens, so the list carries only counts.
        tasks = self.store.list_tasks(limit=_TASKS_LIMIT, event_limit=0)
        return {
            "tasks": [self._task_response(t, list_view=True) for t in tasks],
            "total": self.store.count_tasks(),
        }

    def _platform_status_response(self) -> dict[str, Any]:
        coordinator = getattr(self, "coordinator", None)
        return {
            "magpie": self.magpie_status() if getattr(self, "magpie_status", None) else {
                "status": "MAGPIE_DISABLED", "reason": "", "last_probe_at": None, "model_count": 0},
            "service": "reverse-agent-platform-v2",
            **({"desktop_assistants": self.desktop_assistants.status()} if self.desktop_assistants else {}),
            "instance": _instance_metadata(self.store, self.autonomy_service),
            "autonomy": self.autonomy_service.status(),
            "coordinator": coordinator.status() if coordinator is not None else {
                "enabled": False,
                "active_window_id": "",
                "active_window_ids": [],
                "last_error": "",
                "mode": "manual_api_only",
            },
            "task_count": self.store.count_tasks(),
            "goal_count": len(self.control_store.list_goals()),
            "capability_count": len(self.capability_registry.list()),
            "live_model_calls": bool(getattr(self, "live_enabled", False)),
            "multi_account": self._multi_account_status(),
        }

    def _platform_accounts_response(self) -> dict[str, Any]:
        """Account pool read model. Read-only: nothing here mutates account state."""
        monitor = getattr(self, "pool_monitor", None)
        if monitor is None:
            return {"source": "none", "summary": None, "accounts": [], "routing": {}, "policy": {},
                    "budget": None, "alerts": {"active": [], "recent": []}, "monitoring": False}
        return monitor.view()

    def _multi_account_status(self) -> dict[str, Any]:
        """Who selects accounts, and whether any are cooling down (read-only).

        Defaults to the legacy ``local`` owner, so a missing or disabled brain
        never changes what the status endpoint reports.
        """
        fallback = {"requested": "local", "owner": "local", "reason": "multi_account_unavailable"}
        try:
            from .multi_account.dispatch import account_routing, get_orchestrator
        except Exception:  # noqa: BLE001
            return fallback
        try:
            routing = account_routing()
        except Exception:  # noqa: BLE001
            return fallback
        view: dict[str, Any] = {
            key: routing.get(key) for key in
            ("requested", "owner", "reason", "magpie_enabled", "switching_acknowledged")}
        try:
            brain = get_orchestrator()
            view["cooling_accounts"] = len(brain.cooldowns.active_map(now=brain._clock()))
            view["tracked_accounts"] = len(brain.account_scores())
        except Exception:  # noqa: BLE001 - telemetry is optional
            pass
        return view

    def _task_owner(self, task_id: str):
        """Keep the task's own goal and authorization together, including after completion."""
        control = self.control_store
        with control._lock:
            try:
                goal = control.get_goal(control.goal_id_for_task(task_id))
                return goal, goal.window_id
            except TaskStoreError as exc:
                if not str(exc).startswith("goal_link_not_found:"):
                    raise
            claim = control._conn.execute(
                "SELECT window_id FROM platform_coordinator_claims WHERE task_id=?", (task_id,)).fetchone()
            return None, claim["window_id"] if claim else ""

    def _task_response(self, task: Any, *, list_view: bool = False, detail_get: bool = False) -> dict[str, Any]:
        events = task.events
        if events and isinstance(events[0], Mapping):
            events = [
                _EventView(**e) for e in events
            ]
        changed = task.changed_files
        if changed and isinstance(changed[0], Mapping):
            changed = [dict(f) for f in changed]
        evidence = task.evidence_refs
        if evidence and isinstance(evidence[0], Mapping):
            evidence = [dict(e) for e in evidence]
        publication = self.control_store.get_publication(task.id)
        publication_view = None
        if publication is not None:
            publication_view = {
                "status": publication.status,
                "branch": publication.branch,
                "commit_sha": publication.commit_sha,
                "pr_number": publication.pr_number,
                "pr_url": publication.pr_url,
                "base_branch": publication.base_branch,
                "failure_classification": publication.failure_classification,
            }
        frontend_task = _map_task_to_frontend(task)
        if list_view:
            # Functional status above was derived from the full evidence.
            frontend_task["activity"] = []
            frontend_task["evidence"] = []
            evidence = []
        linked = {}
        malformed_draft = False
        if detail_get:
            from .local_drafts import draft_detail
            linked["change_capture"], malformed_draft = draft_detail(task)
        if not list_view and task.status == "RUNNING":
            from .local_drafts import desktop_stop_state
            if stop := desktop_stop_state(self.store, task):
                linked["desktop_stop"] = stop
        if not list_view:
            goal, window_id = self._task_owner(task.id)
            if window_id:
                linked["window_id"] = window_id
            if goal:
                linked["goal_id"] = goal.id
            if goal and task.status in {"BLOCKED", "FAILED"}:
                # Do not feed a corrupt draft back through the recovery hint on detail GET.
                recovery = None if malformed_draft else self.goal_service.desktop_recovery(goal, task)
                if recovery and recovery.get("file_count"):
                    linked["has_local_draft"] = True
                if task.failure_classification in {"desktop_stopped", "desktop_interrupted"} and self.store._conn.execute(
                        "SELECT 1 FROM platform_coordinator_claims WHERE task_id=? AND status='ACTIVE'", (task.id,)).fetchone():
                    linked["desktop_stop"] = "stopping"
                if recovery and recovery.get("issue") in {"stopped", "interrupted"}:
                    frontend_task["nextAction"] = "Check assistant"
                    frontend_task["blocker"] = task.failure_classification
                if not recovery and frontend_task["nextAction"] == "Check assistant":
                    frontend_task["nextAction"] = "Investigate failure classification"
        return {
            **linked,
            "id": task.id,
            "title": task.title,
            "repository": task.repository,
            "status": task.status,
            "state": _map_task_status_to_frontend_state(task.status),
            "executor_kind": task.executor_kind,
            "execution_id": task.execution_id,
            "model_profile_ref": task.model_profile_ref,
            "binding_ref": task.binding_ref,
            "permission_profile": task.permission_profile,
            "policy_ref": task.policy_ref,
            "workspace": task.workspace,
            "branch": task.branch,
            "orchestration_mode": task.orchestration_mode,
            "created_at": task.created_at,
            "updated_at": task.updated_at,
            "failure_classification": task.failure_classification,
            "failure_detail": task.failure_detail,
            "validation_command_id": task.validation_command_id,
            "validation_exit_code": task.validation_exit_code,
            "validation_output_digest": task.validation_output_digest,
            "idempotency_key": task.idempotency_key,
            "usage": self.store.usage_summary(task.id),
            **({"local_delivery_state": self.store.local_delivery_state(task)} if not list_view else {}),
            "changed_files": list(changed),
            "evidence": list(evidence),
            "events": [] if list_view else self._events_response(events),
            "event_count": int(getattr(task, "event_count", 0) or 0),
            "publication": publication_view,
            "frontend_task": frontend_task,
        }

    def _events_response(self, events: Sequence[Any]) -> list[dict[str, Any]]:
        return [
            {
                "id": _attr(e, "id", ""),
                "task_id": _attr(e, "task_id", ""),
                "type": _attr(e, "type", "EXECUTOR_FINISHED"),
                "timestamp": _attr(e, "timestamp", ""),
                "title": _attr(e, "title", ""),
                "description": _attr(e, "description", ""),
                "raw_log": _attr(e, "raw_log", ""),
                "metadata": _mapping(e, "metadata"),
            }
            for e in events
        ]

    def _segments(self) -> list[str]:
        path = urlsplit(self.path).path
        return [unquote(part) for part in path.split("/") if part]

    def _goal_change_response(self, goal):
        # The client replaces its selected goal with every mutation response.
        result = goal_to_dict(goal)
        source = self.control_store.local_goal_source(goal.id)
        if source:
            result["local_source"] = source
        return result

    def _read_json(self, *, optional: bool = False) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            if optional:
                return {}
            raise TaskStoreError("request body is required")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise TaskStoreError("invalid Content-Length") from exc
        if length < 0 or length > _MAX_BODY_BYTES:
            raise TaskStoreError("request body exceeds limit")
        if length == 0 and optional:
            return {}
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TaskStoreError("request body must be valid JSON") from exc
        if not isinstance(payload, dict):
            raise TaskStoreError("request JSON must be an object")
        return payload

    def _send_json(self, status: HTTPStatus, payload: object) -> None:
        if isinstance(payload, dict) and int(status) >= 400:
            status_int = int(status)
            if "error_class" not in payload:
                payload = {**payload, "error_class": _error_class(status_int, payload)}
            if "retryable" not in payload:
                payload = {**payload, "retryable": _is_retryable(status_int, payload)}
        body = json.dumps(
            payload, ensure_ascii=False, default=str, separators=(",", ":")
        ).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        request_id = getattr(self, "_request_id", "")
        if request_id:
            self.send_header("X-Nerelan-Request-Id", request_id)
        started_at = getattr(self, "_request_started_at", None)
        if started_at is not None:
            self.send_header("X-Nerelan-Elapsed-Ms", str(int((time.monotonic() - started_at) * 1000)))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _send_forbidden(self) -> None:
        self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden"})

    def _check_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        if origin == self.allowed_origin:
            return True
        self._send_forbidden()
        return False

    def _check_local_client(self) -> bool:
        values = self.headers.get_all("X-Nerelan-Client-Capability", [])
        session = self.local_client_session
        if len(values) == 1 and session is not None and session.accepts(values[0]):
            return True
        self._send_json(HTTPStatus.UNAUTHORIZED, {
            "error": "请通过 Nerelan 启动器重新打开客户端。",
            "code": "local_client_session_required",
        })
        self._discard_bounded_request_body()
        return False

    def _discard_bounded_request_body(self) -> None:
        # Only pre-read rejection paths call this. Do not parse rejected bytes
        # or wait for EOF. Unread POST data can hide the response on Windows.
        if self.command != "POST" or self.headers.get_all("Transfer-Encoding", []):
            return
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
            return
        length = int(lengths[0]) if len(lengths[0]) <= 6 else -1
        if not 0 < length <= _MAX_BODY_BYTES:
            return
        previous = self.connection.gettimeout()
        deadline = time.monotonic() + 0.25
        remaining = length
        try:
            while remaining > 0:
                wait = deadline - time.monotonic()
                if wait <= 0:
                    break
                self.connection.settimeout(wait)
                chunk = self.rfile.read1(min(remaining, 64 * 1024))
                if not chunk:
                    break
                remaining -= len(chunk)
        except (OSError, TimeoutError):
            pass
        finally:
            self.connection.settimeout(previous)

    def _send_cors_headers(self) -> None:
        origin = self.headers.get("Origin")
        if origin and origin == self.allowed_origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Expose-Headers", "X-Nerelan-Request-Id, X-Nerelan-Elapsed-Ms")
            self.send_header("Vary", "Origin")


def owner_window_request(payload: Any) -> dict[str, Any]:
    """Shape-check an Owner window request body; the admission validates the values."""
    if not isinstance(payload, dict):
        raise TaskStoreError("owner_window_request_invalid")
    goal_ids, capabilities = payload.get("goal_ids"), payload.get("capabilities")
    hours = payload.get("hours")
    integers = ("max_tasks", "max_concurrent", "max_retries", "max_token_units", "max_cost_micro_units")
    if (type(payload.get("once", False)) is not bool
            or type(payload.get("continuous", False)) is not bool
            or type(payload.get("separate_run", False)) is not bool
            or not isinstance(payload.get("append_to_window", ""), str)
            or not isinstance(goal_ids, list) or not all(isinstance(g, str) for g in goal_ids)
            or not isinstance(capabilities, list) or not all(isinstance(c, str) for c in capabilities)
            or isinstance(hours, bool) or not isinstance(hours, (int, float))
            or not -1e6 < hours < 1e6  # a huge integer must not overflow float() into a 500
            or any(isinstance(payload.get(key, 0), bool) or not isinstance(payload.get(key, 0), int)
                   for key in integers)
            or any(key not in payload for key in integers[:3])
            or any(payload.get(key, 0) < 0 for key in integers)):
        raise TaskStoreError("owner_window_request_invalid")
    return {"goal_ids": goal_ids, "hours": float(hours), "capabilities": capabilities,
            **{key: payload[key] for key in ("once", "continuous", "separate_run", "append_to_window") if payload.get(key)},
            **{key: int(payload.get(key, 0)) for key in integers}}


class _CallableWrapper:
    """Non-descriptor wrapper so callable class attributes are not converted
    to bound methods when accessed from handler instances.
    """
    def __init__(self, fn: Callable) -> None:
        self._fn = fn

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._fn(*args, **kwargs)


def _handler_factory(
    store: TaskStore,
    router: ExecutorRouter,
    *,
    allowed_origin: str,
    lease_provider: Callable | None = None,
    binding_resolver: Any | None = None,
    github_adapter: Any | None = None,
    execution_authority_sha: str = "",
    planning_sha: str = "",
    control_store: PlatformControlStore | None = None,
    goal_service: GoalService | None = None,
    agent_planner: Any | None = None,
    context_recovery: Any | None = None,
    agent_policy: Any | None = None,
    owner_window_preflight: Callable | None = None,
    owner_window_activate: Callable | None = None,
    owner_window_card_request: Callable | None = None,
    quick_start: Any | None = None,
    autonomy_service: AutonomyService | None = None,
    capability_registry: CapabilityRegistry | None = None,
    publication_controller: PublicationController | None = None,
    coordinator: Any | None = None,
    local_client_session: Any | None = None,
    project_picker: Callable | None = None,
    version_picker: Callable | None = None,
    desktop_assistants: Any | None = None,
    magpie_status: Callable | None = None,
    pool_monitor: Any | None = None,
    goal_quota_resets: Any | None = None,
    workspace_root: str = "",
) -> type[_TaskHandler]:
    class ConfiguredHandler(_TaskHandler):
        pass

    ConfiguredHandler.workspace_root = workspace_root

    ConfiguredHandler.magpie_status = staticmethod(magpie_status) if magpie_status else None
    ConfiguredHandler.pool_monitor = pool_monitor
    ConfiguredHandler.goal_quota_resets = staticmethod(goal_quota_resets) if goal_quota_resets else None
    ConfiguredHandler.delivery_confirmations = {}
    ConfiguredHandler.store = store
    ConfiguredHandler.router = router
    ConfiguredHandler.allowed_origin = allowed_origin
    ConfiguredHandler.local_client_session = local_client_session
    ConfiguredHandler.desktop_assistants = desktop_assistants
    ConfiguredHandler.project_picker = staticmethod(project_picker) if project_picker else None
    ConfiguredHandler.version_picker = staticmethod(version_picker) if version_picker else None
    ConfiguredHandler.live_enabled = False
    ConfiguredHandler.lease_provider = (
        _CallableWrapper(lease_provider) if lease_provider else None
    )
    ConfiguredHandler.binding_resolver = binding_resolver
    ConfiguredHandler.github_adapter = github_adapter
    ConfiguredHandler.execution_authority_sha = execution_authority_sha
    ConfiguredHandler.planning_sha = planning_sha
    configured_control = control_store or PlatformControlStore(store)
    configured_capabilities = capability_registry or CapabilityRegistry(
        pack_dir=os.environ.get("REVERSE_AGENT_CAPABILITY_PACK_DIR") or None
    )
    configured_autonomy = autonomy_service or _configured_autonomy(
        store, configured_control, configured_capabilities
    )
    ConfiguredHandler.control_store = configured_control
    ConfiguredHandler.capability_registry = configured_capabilities
    ConfiguredHandler.autonomy_service = configured_autonomy
    ConfiguredHandler.goal_service = goal_service or GoalService(
        store=store, control_store=configured_control
    )
    ConfiguredHandler.agent_planner = agent_planner
    ConfiguredHandler.context_recovery = context_recovery
    ConfiguredHandler.agent_policy = agent_policy
    ConfiguredHandler.quick_start = quick_start
    ConfiguredHandler.owner_window_activate = (
        _CallableWrapper(owner_window_activate) if owner_window_activate else None
    )
    ConfiguredHandler.owner_window_preflight = (
        _CallableWrapper(owner_window_preflight) if owner_window_preflight else None
    )
    ConfiguredHandler.owner_window_card_request = (
        _CallableWrapper(owner_window_card_request) if owner_window_card_request else None
    )
    ConfiguredHandler.publication_controller = publication_controller or PublicationController(
        store=store, control_store=configured_control, autonomy=configured_autonomy
    )
    ConfiguredHandler.inbox_service = InboxService(
        control_store=configured_control, goal_service=ConfiguredHandler.goal_service
    )
    ConfiguredHandler.roadmap_service = RoadmapService(control_store=configured_control)
    ConfiguredHandler.run_read_model = RunReadModel(
        store=store, control_store=configured_control
    )
    ConfiguredHandler.coordinator = coordinator
    return ConfiguredHandler


def _configured_autonomy(store: TaskStore, control: PlatformControlStore,
                         capabilities: CapabilityRegistry) -> AutonomyService:
    # Owner windows are the only authority; the delegated policy-authority
    # mode (REVERSE_AGENT_POLICY_AUTHORITY_PIN_JSON) was retired in #1575.
    return AutonomyService(control_store=control, capabilities=capabilities)


def _instance_metadata(store: TaskStore, autonomy: AutonomyService | None = None) -> dict[str, str]:
    digest = hashlib.sha256(os.path.normcase(os.path.abspath(store.db_path)).encode("utf-8")).hexdigest()[:12]
    return {"id": f"workspace-{digest}", "kind": "workspace"}


def validate_bind_host(host: str) -> str:
    normalized = host.strip()
    if normalized == "localhost":
        return normalized
    try:
        address = ip_address(normalized)
    except ValueError as exc:
        raise ValueError(
            "task service host must be a loopback address or localhost"
        ) from exc
    if not address.is_loopback:
        raise ValueError(
            "task service host must be a loopback address or localhost"
        )
    return normalized


def _default_task_db_path() -> str:
    """Select host-owned storage independently of the current checkout.

    Explicit overrides retain their existing relative-path/:memory: semantics.
    Existing checkout databases are never discovered or migrated implicitly.
    """
    override = os.environ.get("REVERSE_AGENT_TASK_DB_PATH", "")
    if override:
        return override
    directory = os.environ.get("REVERSE_AGENT_TASK_DB_DIR", "")
    if directory:
        return os.path.join(directory, "tasks.sqlite3")
    home = os.path.expanduser("~")
    if os.name == "nt":
        data_home = os.environ.get("LOCALAPPDATA", "")
        fallback = os.path.join(home, "AppData", "Local")
    else:
        data_home = os.environ.get("XDG_DATA_HOME", "")
        fallback = os.path.join(home, ".local", "share")
    if not data_home or not os.path.isabs(data_home):
        data_home = fallback
    return os.path.join(data_home, _DEFAULT_TASK_DB_PATH)


class LegacyTaskStoreAdoptionError(RuntimeError):
    """The explicitly named legacy store could not be adopted safely."""


def adopt_legacy_task_store(target: str, legacy: str) -> str:
    """Copy an explicitly named legacy TaskStore into an absent target once.

    Only the launcher names ``legacy``; nothing is discovered. The legacy
    database is opened read-only and never modified. SQLite's online backup
    produces a consistent snapshot that includes committed WAL content. The
    copy is integrity-checked and then linked into place without overwriting
    a target that appeared concurrently. A failure leaves the target absent,
    so the caller must fail closed instead of creating an empty store that
    would prevent any later adoption.
    """
    import sqlite3
    from pathlib import Path

    if not legacy or not target or target == ":memory:":
        return "not_requested"
    if not os.path.isfile(legacy):
        return "legacy_absent"
    if os.path.lexists(target) and os.path.normcase(os.path.realpath(legacy)) == os.path.normcase(os.path.realpath(target)):
        return "same_store"
    if not _store_has_history(legacy):
        # Nothing to carry over; adopting would only churn an empty copy.
        return "legacy_empty"
    if os.path.lexists(target):
        # A store created before adoption ever ran (for example by a standalone
        # service start) holds no history; set it aside so adoption can proceed.
        if not _set_aside_empty_store(target):
            return "target_exists"
    _ensure_db_path(target)
    staging = f"{target}.adopting-{os.getpid()}"
    try:
        for leftover in (staging, staging + "-journal"):
            if os.path.lexists(leftover):
                os.remove(leftover)
        source = sqlite3.connect(f"{Path(os.path.abspath(legacy)).as_uri()}?mode=ro", uri=True)
        try:
            destination = sqlite3.connect(staging)
            try:
                source.backup(destination)
                verdict = destination.execute("PRAGMA quick_check").fetchone()
                destination.execute("PRAGMA journal_mode=DELETE")
            finally:
                destination.close()
        finally:
            source.close()
        if verdict is None or verdict[0] != "ok":
            raise LegacyTaskStoreAdoptionError("legacy_task_store_integrity_failed")
        try:
            os.link(staging, target)
        except FileExistsError:
            return "target_exists"
        except OSError:
            if os.path.lexists(target):
                return "target_exists"
            os.rename(staging, target)
        _adopt_model_setup_state(target, legacy)
        return "adopted"
    except LegacyTaskStoreAdoptionError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise LegacyTaskStoreAdoptionError(
            f"legacy_task_store_adoption_failed:{type(exc).__name__}"
        ) from None
    finally:
        if os.path.lexists(staging):
            try:
                os.remove(staging)
            except OSError:
                pass


_HISTORY_TABLES = ("tasks", "platform_goals", "platform_autonomous_windows", "platform_inbox_items",
                   "platform_roadmap_phases", "platform_roadmap_phase_goals")


def _store_has_history(path: str, *, unreadable: bool = True) -> bool:
    """True when any history table has a row; ``unreadable`` is returned on errors."""
    import sqlite3
    from pathlib import Path

    try:
        connection = sqlite3.connect(f"{Path(os.path.abspath(path)).as_uri()}?mode=ro", uri=True)
        try:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            return any(table in tables and connection.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone()
                       for table in _HISTORY_TABLES)
        finally:
            connection.close()
    except sqlite3.Error:
        return unreadable


def _set_aside_empty_store(target: str) -> bool:
    """Rename an existing store without any history aside; True if it was moved.

    Anything unreadable, non-empty or still open (rename fails on Windows) is
    left untouched and treated as an existing store.
    """
    import sqlite3
    import time
    from pathlib import Path

    moved: list[tuple[str, str]] = []
    try:
        if _store_has_history(target, unreadable=True):
            return False
        stamp = time.strftime("%Y%m%dT%H%M%S")
        for suffix in ("", "-wal", "-shm", "-journal"):
            if os.path.lexists(target + suffix):
                aside = f"{target}.empty-{stamp}.bak{suffix}"
                os.rename(target + suffix, aside)
                moved.append((aside, target + suffix))
        return True
    except (OSError, sqlite3.Error):
        for aside, original in reversed(moved):
            try:
                os.rename(aside, original)
            except OSError:
                pass
        return False


# Model setup (credential refs only, no secrets) and the Agent team roster live next to the store.
_ADOPTED_SIDECARS = ("model_setup_state.json", "agent_roster.json")


def _adopt_model_setup_state(target: str, legacy: str) -> None:
    """Carry the legacy model setup and Agent roster along once, never overwriting."""
    for name in _ADOPTED_SIDECARS:
        _adopt_sidecar(target, legacy, name)


def _adopt_sidecar(target: str, legacy: str, name: str) -> None:
    import shutil

    source = os.path.join(os.path.dirname(os.path.abspath(legacy)), name)
    destination = os.path.join(os.path.dirname(os.path.abspath(target)), name)
    if not os.path.isfile(source) or os.path.lexists(destination):
        return
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    staging = f"{destination}.adopting-{os.getpid()}"
    try:
        shutil.copyfile(source, staging)
        try:
            os.link(staging, destination)
        except FileExistsError:
            pass
        except OSError:
            if not os.path.lexists(destination):
                os.rename(staging, destination)
    except OSError:
        pass
    finally:
        if os.path.lexists(staging):
            try:
                os.remove(staging)
            except OSError:
                pass


def _ensure_db_path(db_path: str) -> str:
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    return db_path


class _ClientTaskServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_close(self) -> None:
        session = self.RequestHandlerClass.local_client_session
        if session is not None:
            session.revoke()
        super().server_close()


class TaskService:
    """Task API with private delivery to an explicitly trusted in-process client.

    An injected session remains caller-owned, but each start rotates it; that
    caller must deliver it after start or supply ``trusted_client_receiver``.
    """

    def __init__(
        self,
        *,
        store: TaskStore | None = None,
        router: ExecutorRouter | None = None,
        allowed_origin: str = "http://localhost:4173",
        github_adapter: Any | None = None,
        execution_authority_sha: str = "",
        planning_sha: str = "",
        local_client_session: Any | None = None,
        trusted_client_receiver: Callable[[str], None] | None = None,
    ) -> None:
        if trusted_client_receiver is not None and not callable(trusted_client_receiver):
            raise TypeError("invalid_trusted_client_receiver")
        if local_client_session is None and trusted_client_receiver is None:
            raise ValueError("trusted_client_receiver_required")
        if store is not None:
            self.store = store
        else:
            db_path = _ensure_db_path(_default_task_db_path())
            self.store = TaskStore(db_path=db_path)
        self.router = router or ExecutorRouter()
        self.allowed_origin = allowed_origin
        self.github_adapter = github_adapter
        self.execution_authority_sha = execution_authority_sha
        self.planning_sha = planning_sha
        from .local_client_session import LocalClientSession
        self._local_client_session = (
            local_client_session if local_client_session is not None else LocalClientSession()
        )
        self._trusted_client_receiver = trusted_client_receiver
        self._server: ThreadingHTTPServer | None = None

    def start(
        self,
        *,
        host: str | None = None,
        port: int | None = None,
    ) -> tuple[ThreadingHTTPServer, Thread]:
        if self._server is not None and self._server.socket.fileno() != -1:
            raise RuntimeError("task_service_already_started")
        bind_host = validate_bind_host(
            host or os.environ.get("REVERSE_AGENT_TASK_SERVICE_HOST", "127.0.0.1")
        )
        bind_port = (
            port if port is not None
            else int(os.environ.get("REVERSE_AGENT_TASK_SERVICE_PORT", "8766"))
        )
        server = _ClientTaskServer(
            (bind_host, bind_port),
            _handler_factory(
                self.store,
                self.router,
                allowed_origin=self.allowed_origin,
                github_adapter=self.github_adapter,
                execution_authority_sha=self.execution_authority_sha,
                planning_sha=self.planning_sha,
                local_client_session=self._local_client_session,
            ),
        )
        try:
            self._local_client_session.rotate()
            if self._trusted_client_receiver is not None:
                # Do not propagate even a BaseException supplied by a receiver:
                # its text/context could contain the private capability.
                delivery_failed = False
                try:
                    self._local_client_session.deliver(self._trusted_client_receiver)
                except BaseException:
                    delivery_failed = True
                if delivery_failed:
                    raise RuntimeError("client_session_bootstrap_failed")
            server.daemon_threads = True
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
        except BaseException:
            server.server_close()
            self._local_client_session.revoke()
            raise
        self._server = server
        return server, thread


def run_task_service(
    *,
    host: str | None = None,
    port: int | None = None,
    store: TaskStore | None = None,
    allowed_origin: str | None = None,
    github_adapter: Any | None = None,
) -> None:
    bind_host = validate_bind_host(
        host or os.environ.get("REVERSE_AGENT_TASK_SERVICE_HOST", "127.0.0.1")
    )
    bind_port = port or int(os.environ.get("REVERSE_AGENT_TASK_SERVICE_PORT", "8766"))
    origin = allowed_origin or os.environ.get(
        "REVERSE_AGENT_TASK_SERVICE_ORIGIN", "http://localhost:4173"
    )
    if store is not None:
        svc_store = store
    else:
        db_path = _ensure_db_path(_default_task_db_path())
        svc_store = TaskStore(db_path=db_path)
    from .local_client_session import LocalClientSession
    session = LocalClientSession()
    server = _ClientTaskServer(
        (bind_host, bind_port),
        _handler_factory(
            svc_store,
            ExecutorRouter(),
            allowed_origin=origin,
            github_adapter=github_adapter,
            local_client_session=session,
        ),
    )
    try:
        session.rotate()
        server.daemon_threads = True
        server.serve_forever()
    finally:
        session.revoke()
        server.server_close()


if __name__ == "__main__":
    run_task_service()
