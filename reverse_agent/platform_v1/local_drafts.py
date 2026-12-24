"""Retain an unfinished desktop change without accepting it as a delivered version."""
from __future__ import annotations

from contextlib import contextmanager
import logging
from threading import Event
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


def draft_detail(task) -> tuple[dict, bool]:
    """Return the display receipt and whether the bound draft itself is malformed."""
    unknown = {"state": "unknown", "source": None, "count": None}
    if task.status not in {"FAILED", "BLOCKED"}:
        return unknown, False
    try:
        record = draft_record(task)
    except (TaskStoreError, RecursionError):
        return unknown, True
    if record is None:
        return unknown, False
    paths, tree = record.get("paths"), record.get("draft_tree")
    if (not task.execution_id or not _SHA.fullmatch(task.branch or "")
            or not isinstance(paths, list) or not isinstance(tree, str)
            or any(not isinstance(path, str) or not path.strip() for path in paths)
            or len(set(paths)) != len(paths)
            or (paths and not _SHA.fullmatch(tree)) or (not paths and tree != "")):
        return unknown, True
    # Legacy rows may disagree with a valid draft. They are not recovery authority.
    if len(task.changed_files) != len(paths) or set(paths) != {row["path"] for row in task.changed_files}:
        return unknown, False
    return {"state": "captured_partial" if paths else "captured_empty",
            "source": "local_draft", "count": len(paths)}, False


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
            # A power loss may have left the ref just before the SQLite write.
            prior = git_output(root, "rev-parse", "--verify", "--quiet", ref, missing_ref_ok=True)
            if prior:
                if prior != tree:
                    return
            else:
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
            # A confirmed empty draft supersedes edits restored from a previous attempt.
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
                    or not settled_desktop_task(control, goal.window_id, task.id)
                    or _stranded_source_refusal(control._conn, task.id)):
                raise TaskStoreError("local_source_unavailable")
        entry = load_project_workspaces(registry).get(repository)
        record = draft_record(task)
        if (record and not record["paths"] and not record["draft_tree"] and entry and entry.mode == "local"
                and _SHA.fullmatch(task.branch) and git_output(entry.repo_dir, "rev-parse", "--verify",
                                                               task.branch + "^{commit}") == task.branch):
            return {"source_task_id": task.id, "base_sha": task.branch, "draft_tree": ""}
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


def _local_once(control, task) -> bool:
    if (task.orchestration_mode != "single" or task.executor_kind not in {"codex", "claude_code"}
            or not control.single_run_for_task(task.id, settled=True)):
        return False
    from .goal_service import GoalService
    goal = control.get_goal(control.goal_id_for_task(task.id))
    entry = load_project_workspaces(_registry()).get(task.repository)
    return bool(entry and entry.mode == "local" and goal.repository == task.repository
                and goal.orchestration_mode in {"single", "agent_team"}
                and len(goal.tasks) == 1 and tuple(goal.acceptance_criteria) == GoalService._derive_acceptance(goal.objective)
                and (GoalService._normalize_task(goal.tasks[0], seq=0),)
                == GoalService._derive_tasks(goal, goal.acceptance_criteria))


def desktop_owns_recovery(store, task_id: str) -> bool:
    """A timer must not erase a desktop worker's identity before the exit check."""
    if os.environ.get("REVERSE_AGENT_TRUSTED_CLIENT_UI") != "1":
        return False
    task = store.get_task(task_id, event_limit=0)
    if task.executor_kind not in {"codex", "claude_code"} or task.orchestration_mode != "single":
        return False
    control = store._research_lease_control()
    if not control or not store._conn.execute(
            "SELECT 1 FROM platform_coordinator_claims WHERE task_id=? AND status='ACTIVE'", (task_id,)).fetchone():
        return False
    try:
        return _local_once(control, task)
    except (ValueError, RuntimeError, OSError, TaskStoreError):
        # Preserve the owner on a temporary registry read failure.
        return control.single_run_for_task(task_id, settled=True)


@contextmanager
def desktop_execution(control, task_id):
    """Offer stop only while our local coordinator owns this once-only native task."""
    if os.environ.get("REVERSE_AGENT_TRUSTED_CLIENT_UI") != "1":
        yield
        return
    store = control.task_store
    signal = None
    try:
        task = store.get_task(task_id, event_limit=0)
        if _local_once(control, task):
            with store._lock:
                signal = Event()
                store._desktop_stops[task_id] = signal
    except (OSError, RuntimeError, ValueError, TaskStoreError):
        pass
    try:
        yield
    finally:
        if signal is not None:
            with store._lock:
                if store._desktop_stops.get(task_id) is signal:
                    del store._desktop_stops[task_id]


def desktop_stop_state(store, task) -> str:
    with store._lock:
        signal = store._desktop_stops.get(task.id)
        if signal is None or task.status != "RUNNING":
            return ""
        return "stopping" if signal.is_set() else "available"


def stop_desktop_task(control, task_id: str) -> dict:
    store = control.task_store
    with store._lock:
        task = store.get_task(task_id, event_limit=0)
        if (not desktop_stop_state(store, task)
                or not control.single_run_for_task(task_id, settled=True)):
            raise TaskStoreError("desktop_stop_unavailable")
        signal = store._desktop_stops[task_id]
        if not signal.is_set():
            store.add_event(task_id, event_type="DESKTOP_STOP_REQUESTED", title="Stop and retain changes")
            signal.set()
        return {"task_id": task_id, "status": "stopping"}


def _host_exited(owner: str) -> bool:
    """A missed heartbeat or an inaccessible process is not proof that the host exited."""
    import ctypes
    from ctypes import wintypes

    match = re.fullmatch(r"coordinator-([1-9][0-9]{0,9})-[0-9a-f]{8}", owner)
    if os.name != "nt" or not match or int(match[1]) > 0xffffffff or int(match[1]) == os.getpid():
        return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, int(match[1]))  # SYNCHRONIZE only
    if not handle:
        return ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER: no such PID
    try:
        return kernel.WaitForSingleObject(handle, 0) == 0
    finally:
        kernel.CloseHandle(handle)


def _close_dead_attempt(control, claim, root) -> bool:
    """Fence one local job after Windows closed the former host's kill-on-close job object."""
    from .goal_service import _explicit_cleanup_uncertainty
    from .run_store import _utc_now
    from .unknown_claim_isolation import held_task

    store = control.task_store
    task_id, owner = claim["task_id"], claim["owner"]
    with store._lock, store._conn:
        conn = store._conn
        conn.execute("BEGIN IMMEDIATE")
        task = store.get_task(task_id)
        if (task.status not in {"RUNNING", "VALIDATING", "INTERRUPTED", "FAILED", "BLOCKED"}
                or _explicit_cleanup_uncertainty(task) or held_task(conn, task_id)
                or not control.single_run_for_task(task_id, settled=True)
                or not conn.execute(
                    "SELECT 1 FROM platform_coordinator_claims c JOIN platform_goals g ON g.window_id=c.window_id "
                    "JOIN platform_goal_task_links l ON l.goal_id=g.id AND l.goal_revision=g.revision "
                    "WHERE c.task_id=? AND c.window_id=? AND c.owner=? AND c.epoch=? AND c.status='ACTIVE' "
                    "AND l.task_id=c.task_id AND g.repository=?",
                    (task_id, claim["window_id"], owner, claim["epoch"], task.repository)).fetchone()):
            return False
        runs = conn.execute("SELECT * FROM durable_runs WHERE task_id=?", (task_id,)).fetchall()
        if len(runs) != 1:
            return False
        run = runs[0]
        released = (task.status in {"FAILED", "BLOCKED"} and not run["lease_owner"]
                    and not run["lease_expiry_ms"] and run["recovery_classification"] in {"normal", "orphan_stale_lease"})
        if (run["execution_id"] != task.execution_id or run["repository_base_sha"] != task.branch
                or run["worktree_head_sha"] != task.branch
                or not _SHA.fullmatch(task.branch) or prepared_base(task, str(root)) != task.branch
                or Path(run["worktree_path"]).resolve() != root
                or (not released and (run["lease_owner"] != owner or run["recovery_classification"] != "normal"))
                or conn.execute("SELECT 1 FROM quota_partial_checkpoints WHERE run_id=?", (run["run_id"],)).fetchone()):
            return False
        ops = conn.execute("SELECT * FROM durable_external_operations WHERE task_id=?", (task_id,)).fetchall()
        if len(ops) != 1:
            return False
        op = ops[0]
        if (op["run_id"] != run["run_id"] or op["operation_key"] != f"single-exec-{task_id}"
                or op["state"] not in {"PENDING", "SUCCESS", "RECONCILED"}
                or (op["state"] == "PENDING" and (released or op["external_operation_id"]))):
            return False
        now = _utc_now()
        if op["state"] == "PENDING":
            conn.execute("UPDATE durable_external_operations SET state='RECONCILED',result_state='failure',"
                         "updated_at=? WHERE operation_id=? AND state='PENDING'", (now, op["operation_id"]))
        conn.execute("UPDATE durable_runs SET lease_owner='',lease_expiry_ms=0,"
                     "recovery_classification='orphan_stale_lease',interrupted_at=?,updated_at=? WHERE run_id=?",
                     (now, now, run["run_id"]))
        if task.status not in {"FAILED", "BLOCKED"}:
            conn.execute("UPDATE tasks SET status='FAILED',failure_classification='desktop_interrupted',"
                         "failure_detail='',failure_at=?,updated_at=? WHERE id=?", (now, now, task_id))
            store._append_event(task_id=task_id, event_type="EXECUTOR_FINISHED", title="Desktop session ended",
                                description="Execution interrupted before it finished", raw_log="",
                                metadata={"run_id": run["run_id"], "failure_classification": "desktop_interrupted"})
        return True


def recover_desktop_drafts(control, workspace_root) -> tuple[str, ...]:
    """Recover vanished jobs or missing stop snapshots. Never launch an executor here."""
    from .goal_service import _stranded_source_refusal
    from .unknown_claim_isolation import held_task
    if os.environ.get("REVERSE_AGENT_TRUSTED_CLIENT_UI") != "1" or not os.environ.get("REVERSE_AGENT_PROJECT_REGISTRY"):
        return ()
    store = control.task_store
    recovered = []
    with store._lock:
        claims = store._conn.execute(
            "SELECT c.* FROM platform_coordinator_claims c JOIN platform_autonomous_windows w ON c.window_id=w.id "
            "JOIN tasks t ON t.id=c.task_id WHERE w.max_tasks=1 AND w.max_retries=0 AND "
            "(c.status='ACTIVE' OR (c.status IN ('COMPLETE','RETIRED') "
            "AND t.failure_classification IN ('desktop_stopped','desktop_interrupted') "
            "AND t.status='FAILED' AND NOT EXISTS (SELECT 1 FROM task_evidence e WHERE "
            "e.task_id=c.task_id AND e.category='LocalDraft' AND e.label=t.execution_id)))").fetchall()
    for claim in claims:
        tid = claim["task_id"]
        try:
            if not _local_once(control, store.get_task(tid, event_limit=0)):
                continue
            if claim["status"] in {"COMPLETE", "RETIRED"}:
                # A subsequent admission may already have retired the stale claim.
                # Only retry local storage. Leave its usage and accounting untouched.
                with store._lock:
                    if held_task(store._conn, tid) or _stranded_source_refusal(store._conn, tid):
                        continue
            elif (not _host_exited(claim["owner"])
                  or not _close_dead_attempt(control, claim, Path(workspace_root).resolve() / tid)):
                continue
            # Keep the claim until the snapshot is durable. A second interrupted recovery
            # can repeat this step without dispatching or charging another attempt.
            preserve_desktop_draft(control, store.get_task(tid), workspace_root)
            if draft_record(store.get_task(tid, event_limit=0)) is None:
                continue
            if claim["status"] == "ACTIVE":
                control._finalize_task_claim(
                    window_id=claim["window_id"], task_id=tid, owner=claim["owner"], epoch=claim["epoch"],
                    claim_status="FAILED", count_completion=False, receipt_reason="desktop_session_ended",
                    receipt_result="interrupted")
            control.refresh_goal_status(control.goal_id_for_task(tid))
            recovered.append(tid)
        except (OSError, RuntimeError, ValueError, TaskStoreError):
            logging.getLogger(__name__).warning("Desktop recovery held for %s", tid)
    return tuple(recovered)


def settled_desktop_task(control, window_id: str, task_id: str) -> bool:
    # After a long shutdown the original approval may have expired. Continuation
    # requires a fresh approval, never reuse or extend the original one.
    return (control.get_window(window_id).stop_reason in {"once_ended", "once_expired"}
            and not control._conn.execute(
                "SELECT 1 FROM platform_coordinator_claims WHERE task_id=? AND status='ACTIVE'", (task_id,)).fetchone())
