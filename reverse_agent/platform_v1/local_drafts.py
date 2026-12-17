"""Retain an unfinished desktop change without accepting it as a delivered version."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import subprocess

from reverse_agent.executor_neutral.core import _snapshot_workspace
from .artifact_handoff import _load_evidence
from .functional_validation import git_output, prepared_base
from .local_delivery import _git_common_dir
from .local_versions import _saved_version
from .repository_workspace import load_project_workspaces
from .run_store import TaskStoreError

_SHA = re.compile("[0-9a-f]{40}")


def _registry() -> Path:
    value = os.environ.get("REVERSE_AGENT_PROJECT_REGISTRY")
    if not value:
        raise TaskStoreError("local_source_unavailable")
    return Path(value).resolve(strict=True)


def _ref(task) -> str:
    if not all(re.fullmatch(r"[A-Za-z0-9_-]{1,160}", value) for value in (task.id, task.execution_id)):
        raise TaskStoreError("local_source_unavailable")
    return f"refs/nerelan/drafts/{task.id}/{task.execution_id}"


def draft_record(task) -> dict | None:
    record = _load_evidence(task, "LocalDraft", task.execution_id)
    if record is not None and (record.get("task_id") != task.id or record.get("repository") != task.repository
                               or record.get("base_sha") != task.branch):
        raise TaskStoreError("local_source_unavailable")
    return record


def preserve_desktop_draft(control, task, workspace_root: str) -> None:
    """Called after the executor settles, before its one-time claim closes."""
    if (not os.environ.get("REVERSE_AGENT_PROJECT_REGISTRY")
            or task.status not in {"FAILED", "BLOCKED"} or task.executor_kind not in {"codex", "claude_code"}
            or task.orchestration_mode != "single" or not _SHA.fullmatch(task.branch)):
        return
    try:
        from .goal_service import _explicit_cleanup_uncertainty, _unresolved_external_operations
        from .task_diff import _PRIVATE, _blob, _lines
        from .workspace_drift import _git_bytes, _resolve_git_root

        store = control.task_store
        if not control.single_run_for_task(task.id, settled=True) or _explicit_cleanup_uncertainty(task):
            return
        with store._lock:
            if draft_record(task) is not None or _unresolved_external_operations(store._conn, task.id):
                return
        entry = load_project_workspaces(_registry()).get(task.repository)
        if not entry or entry.mode != "local":
            return
        root = Path(workspace_root).resolve(strict=True) / task.id
        base = task.branch
        repo = entry.repo_dir.resolve(strict=True)
        ref = _ref(task)
        if (_resolve_git_root(root) != root or root == repo or not _git_common_dir(repo)
                or _git_common_dir(repo) != _git_common_dir(root) or prepared_base(task, str(root)) != base
                or git_output(root, "rev-parse", "HEAD") != base):
            return
        # Reject protected paths before building the alternate index, including untracked files.
        pending = _git_bytes(root, "status", "--porcelain=v1", "--no-renames", "-z", "--untracked-files=all")
        if any(_PRIVATE.search(row[3:]) for row in pending.decode("utf-8").split("\0") if row):
            return
        _, tree, paths, hygiene = _snapshot_workspace(root, base)
        if hygiene.get("artifact_violations") or len(paths) > 200:
            return
        if any(_PRIVATE.search(path) for path in paths):
            return
        files = []
        for path in paths:
            _lines(_blob(root, tree, path))
        if paths:
            rows = _git_bytes(root, "diff", "--no-ext-diff", "--no-textconv", "--raw", "--numstat",
                              "--no-renames", "-z", base, tree, "--")
            records = iter(rows.decode("utf-8").split("\0"))
            status = {}
            for row in records:
                if row.startswith(":"):
                    status[next(records)] = {"A": "added", "D": "deleted"}.get(row.split()[-1], "modified")
                elif row:
                    added, removed, name = row.split("\t", 2)
                    files.append({"path": name, "status": status[name], "additions": int(added), "deletions": int(removed)})
            if {row["path"] for row in files} != set(paths):
                return
            git_output(root, "update-ref", ref, tree, "0" * 40)
        record = {"task_id": task.id, "repository": task.repository, "base_sha": base,
                  "draft_tree": tree if paths else "", "paths": list(paths)}
        with store._lock, store._conn:
            store._conn.execute("BEGIN IMMEDIATE")
            latest = store.get_task(task.id)
            if (latest.execution_id != task.execution_id or latest.status != task.status
                    or latest.branch != base or latest.repository != task.repository):
                return
            store._bind_artifact_evidence(task.id, category="LocalDraft", label=task.execution_id, document=record)
            if paths:
                store.set_changed_files(task.id, files)
    except Exception:
        # A lost or unsafe workspace must never re-open the claim or turn failure into success.
        logging.getLogger(__name__).warning("Could not retain desktop draft for %s", task.id)


def local_source(control, source_id: str, repository: str) -> dict:
    """Resolve a task id, never a path, branch, revision or patch supplied by the browser."""
    task = control.task_store.get_task(source_id)
    if task.repository != repository:
        raise TaskStoreError("local_source_unavailable")
    try:
        registry = _registry()
        if task.status in {"READY_FOR_REVIEW", "COMPLETED"}:
            _, base = _saved_version(task, registry, "saved")
            return {"source_task_id": task.id, "base_sha": base, "draft_tree": ""}
        from .goal_service import _stranded_source_refusal
        with control._lock:
            goal = control.get_goal(control.goal_id_for_task(task.id))
            if (task.status not in {"FAILED", "BLOCKED"} or goal.status != "BLOCKED"
                    or not control.single_run_for_task(task.id, settled=True)
                    or control.get_window(goal.window_id).stop_reason != "once_ended"
                    or _stranded_source_refusal(control._conn, task.id)):
                raise TaskStoreError("local_source_unavailable")
        entry = load_project_workspaces(registry).get(repository)
        record = draft_record(task)
        if (not entry or entry.mode != "local" or not record or not record["paths"]
                or not _SHA.fullmatch(record["draft_tree"]) or not _SHA.fullmatch(task.branch)
                or git_output(entry.repo_dir, "rev-parse", "--verify", _ref(task) + "^{tree}") != record["draft_tree"]):
            raise TaskStoreError("local_source_unavailable")
        return {"source_task_id": task.id, "base_sha": task.branch, "draft_tree": record["draft_tree"]}
    except (KeyError, ValueError, TypeError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise TaskStoreError("local_source_unavailable") from exc


def checked_source(control, goal) -> dict | None:
    value = control.local_goal_source(goal.id)
    if value and (goal.orchestration_mode != "single" or goal.executor_kind not in {"codex", "claude_code"}
                  or len(goal.tasks) != 1 or local_source(control, value["source_task_id"], goal.repository) != value):
        raise TaskStoreError("local_source_unavailable")
    return value


def restore_desktop_draft(store, task_id, *, worktree, lease):
    task = store.get_task(task_id)
    start = _load_evidence(task, "LocalStart", task.execution_id)
    if not start or not start["draft_tree"]:
        return
    from .contract_recovery import apply_recovery_tree
    source = store.get_task(start["source_task_id"])
    draft = draft_record(source)
    root = Path(worktree).resolve(strict=True)
    if (not draft or source.repository != task.repository or start["base_sha"] != task.branch
            or draft["base_sha"] != task.branch or start["draft_tree"] != draft["draft_tree"]
            or git_output(root, "rev-parse", "--verify", _ref(source) + "^{tree}") != draft["draft_tree"]):
        raise TaskStoreError("local_source_unavailable")
    store._validate_durable_lease(lease.run_id, lease.owner, lease.epoch)
    apply_recovery_tree(root, task.branch, draft["draft_tree"])
