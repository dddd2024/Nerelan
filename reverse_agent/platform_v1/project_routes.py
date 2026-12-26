"""Desktop project and version POST handlers for the authenticated Task API."""
from __future__ import annotations

from _thread import LockType
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from .run_store import TaskStoreError

if TYPE_CHECKING:
    from .task_service import _TaskHandler


def handle_project_post(handler: _TaskHandler, segments: list[str], picker_lock: LockType) -> bool:
    """Return False only when dispatch should continue in the task handler."""
    if len(segments) == 4 and segments[:2] == ["api", "tasks"] and segments[3] == "export-local":
        _export_local(handler, segments[2], picker_lock)
    elif segments == ["api", "projects", "create-app"]:
        _create_app(handler)
    elif len(segments) == 4 and segments[:2] == ["api", "tasks"] and segments[3] == "preview-local":
        _preview_local(handler, segments[2])
    elif segments == ["api", "projects", "choose-local"]:
        _choose_local_project(handler, picker_lock)
    elif segments == ["api", "projects"]:
        _register_project(handler)
    elif segments == ["api", "projects", "unregister"]:
        _unregister_project(handler)
    else:
        return False
    return True


def _export_local(handler: _TaskHandler, task_id: str, picker_lock: LockType) -> None:
    from .local_versions import export_local_version
    from .repository_workspace import RepositoryWorkspaceError
    payload = handler._read_json()
    if (set(payload) != {"version"} or payload["version"] not in ("saved", "original", "try")
            or urlsplit(handler.path).query):
        handler._send_json(HTTPStatus.BAD_REQUEST, {"error": "local_version_invalid"})
        return
    if handler.version_picker is None:
        handler._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "project_picker_unavailable"})
        return
    if not picker_lock.acquire(blocking=False):
        handler._send_json(HTTPStatus.CONFLICT, {"error": "project_picker_busy"})
        return
    try:
        task = handler.store.get_task(task_id)
        if payload["version"] == "try":
            from .local_versions import try_local_version
            from .project_picker import confirm_trial
            result = try_local_version(task, handler._project_registry_path(), confirm_trial)
        else:
            result = export_local_version(task, handler._project_registry_path(),
                                          payload["version"], handler.version_picker)
    except RepositoryWorkspaceError as exc:
        handler._send_json(HTTPStatus.CONFLICT, {"error": exc.code})
        return
    finally:
        picker_lock.release()
    handler._send_json(HTTPStatus.OK, result)


def _create_app(handler: _TaskHandler) -> None:
    from .local_apps import create_app
    from .repository_workspace import RepositoryWorkspaceError
    payload = handler._read_json()
    if set(payload) != {"operation_id"} or urlsplit(handler.path).query:
        raise TaskStoreError("app_request_invalid")
    if handler.project_picker is None:
        raise TaskStoreError("project_picker_unavailable")
    try:
        entry = create_app(handler._project_registry_path(), payload["operation_id"])
    except RepositoryWorkspaceError as exc:
        handler._send_json(HTTPStatus.CONFLICT, {"error": exc.code})
        return
    handler._send_json(HTTPStatus.OK, {"project": entry.to_dict(), "validation_label": entry.validation_label})


def _preview_local(handler: _TaskHandler, task_id: str) -> None:
    from .local_apps import preview_app
    from .repository_workspace import RepositoryWorkspaceError
    if handler._read_json() or urlsplit(handler.path).query or handler.version_picker is None:
        raise TaskStoreError("app_request_invalid")
    try:
        result = preview_app(handler.store.get_task(task_id), handler._project_registry_path())
    except RepositoryWorkspaceError as exc:
        handler._send_json(HTTPStatus.CONFLICT, {"error": exc.code})
        return
    handler._send_json(HTTPStatus.OK, result)


def _choose_local_project(handler: _TaskHandler, picker_lock: LockType) -> None:
    from .repository_workspace import RepositoryWorkspaceError, register_desktop_project

    if handler._read_json() or urlsplit(handler.path).query:
        handler._send_json(HTTPStatus.BAD_REQUEST, {"error": "project_selection_host_only"})
        return
    if handler.project_picker is None:
        handler._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "project_picker_unavailable"})
        return
    if not picker_lock.acquire(blocking=False):
        handler._send_json(HTTPStatus.CONFLICT, {"error": "project_picker_busy"})
        return
    try:
        path = handler._project_registry_path()
        choice = handler.project_picker()
        if choice is None:
            handler._send_json(HTTPStatus.OK, {"project": None})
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
        handler._send_json(HTTPStatus.CONFLICT, {"error": exc.code})
        return
    finally:
        picker_lock.release()
    project = entry.to_dict()
    project.pop("validation_commands")
    handler._send_json(HTTPStatus.OK, {"project": project, "validation_label": entry.validation_label})


def _register_project(handler: _TaskHandler) -> None:
    from .repository_workspace import (
        RepositoryWorkspaceError,
        normalize_repository_identity,
        register_project_workspace,
    )

    payload = handler._read_json()
    if not isinstance(payload, dict):
        handler._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json_object"})
        return
    # Never accept arbitrary shell validation_commands from HTTP clients (AGENTS.md).
    if payload.get("validation_commands") or "validation_profile" in payload:
        handler._send_json(
            HTTPStatus.FORBIDDEN,
            {"error": "validation_commands_host_config_only"},
        )
        return
    try:
        reg_path = handler._project_registry_path()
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
        handler._send_json(HTTPStatus.BAD_REQUEST, {"error": "repository_workspace_mismatch"})
        return
    except RepositoryWorkspaceError as exc:
        status = HTTPStatus.CONFLICT if exc.code == "project_already_registered" else HTTPStatus.BAD_REQUEST
        handler._send_json(status, {"error": exc.code})
        return
    handler._send_json(HTTPStatus.OK, {"project": entry.to_dict()})


def _unregister_project(handler: _TaskHandler) -> None:
    from .repository_workspace import (
        RepositoryWorkspaceError,
        normalize_repository_identity,
        unregister_project_workspace,
    )

    payload = handler._read_json()
    if not isinstance(payload, dict):
        handler._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json_object"})
        return
    try:
        reg_path = handler._project_registry_path()
        repo_id = normalize_repository_identity(str(payload.get("repository") or ""))
        removed = unregister_project_workspace(reg_path, repo_id, from_client=True)
    except ValueError:
        handler._send_json(HTTPStatus.BAD_REQUEST, {"error": "repository_workspace_mismatch"})
        return
    except RepositoryWorkspaceError as exc:
        protected = exc.code in {"github_project_unregister_host_config_only", "host_configured_project_unregister_forbidden"}
        handler._send_json(HTTPStatus.FORBIDDEN if protected else HTTPStatus.BAD_REQUEST, {"error": exc.code})
        return
    handler._send_json(HTTPStatus.OK, {"removed": removed})
