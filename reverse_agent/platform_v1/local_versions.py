"""Take away the exact files saved by local delivery, or their pre-change version."""
from __future__ import annotations

import hashlib
import json
import ntpath
import os
from pathlib import Path
import subprocess
import tempfile

from .repository_workspace import RepositoryWorkspaceError, git_identity_environment, load_project_workspaces
from .workspace_drift import _base_entries, _git_bytes


def _delivery_receipt(task) -> dict:
    if task.status not in {"READY_FOR_REVIEW", "COMPLETED"}:
        raise RepositoryWorkspaceError("local_version_unavailable")
    rows = [item for item in task.evidence_refs if item.get("category") == "LocalDelivery"]
    from .delivery_intent import receipt_identity

    receipt = receipt_identity(task, rows[0]) if len(rows) == 1 else None
    if receipt is None:
        raise RepositoryWorkspaceError("local_version_unavailable")
    return receipt


def _passed_checks(receipt: dict) -> bool:
    checks = receipt.get("validations")
    return isinstance(checks, list) and bool(checks) and all(
        isinstance(v, dict) and type(v.get("returncode")) is int and v["returncode"] == 0 for v in checks)


def recorded_goal_save(task, goal_id: str) -> dict | None:
    """The checked Save recorded for this task, never a claim about the current Git tree.

    TaskStore already filtered private/incomplete receipt chains in the same
    snapshot. Do not touch Git, re-run checks or send file paths on a poll.
    """
    if not any(item.get("category") == "LocalDelivery" for item in task.evidence_refs):
        return None
    try:
        receipt = _delivery_receipt(task)
    except RepositoryWorkspaceError:
        return None
    if receipt.get("goal_id") != goal_id or not _passed_checks(receipt):
        return None
    result = {"commit_sha": receipt["commit_sha"]}
    if receipt.get("validation_profile") == "offline_html":
        checks = receipt["validations"]
        rows = checks[0].get("trials")
        if (len(checks) != 1 or not isinstance(rows, list) or not 0 < len(rows) <= 20
                or not all(isinstance(row, dict) and row.get("state") in ("passed", "untested")
                           and all(isinstance(row.get(k), str) and 0 < len(row[k]) <= 240
                                   for k in ("name", "detail")) for row in rows)
                or rows[0]["state"] != "passed"):
            return None
        passed = sum(row["state"] == "passed" for row in rows)
        result["trials"] = {"passed": passed, "untested": len(rows) - passed}
    return result


def _saved_version(task, registry: Path, version: str) -> tuple[Path, str]:
    entry = load_project_workspaces(registry).get(task.repository)
    if not entry or entry.mode != "local":
        raise RepositoryWorkspaceError("local_version_unavailable")
    receipt = _delivery_receipt(task)
    saved, base = receipt["commit_sha"], receipt["base_sha"]
    repo = entry.repo_dir.resolve(strict=True)
    # Commit identities come solely from the durable receipt, never HEAD or a mutable file.
    if _git_bytes(repo, "rev-list", "--parents", "-1", saved, "--").decode().split() != [saved, base]:
        raise RepositoryWorkspaceError("local_version_unavailable")
    return repo, saved if version == "saved" else base


def _launchers(files):
    return [item.path for item in files if "/" not in item.path and item.path.lower().endswith(".pyw")]


def _write_version(repo: Path, sha: str, folder: Path) -> str:
    # Only ordinary tracked files. Avoid checkout hooks, filters, symlinks and
    # archive attributes that could omit or substitute a validated file.
    files = _base_entries(repo, sha)
    if not files or any(f.mode not in {"100644", "100755"} or "\\" in f.path or
                        any(ntpath.isreserved(p) or p.casefold() == ".git" for p in f.path.split("/"))
                        for f in files):
        raise RepositoryWorkspaceError("local_version_unsupported")
    env = {**git_identity_environment(), "GIT_NO_LAZY_FETCH": "1"}
    with tempfile.TemporaryFile() as blobs:
        subprocess.run(["git", "-c", "core.fsmonitor=false", "cat-file", "--batch"], cwd=repo, env=env,
                       input="".join(f.object_id + "\n" for f in files).encode("ascii"),
                       stdout=blobs, stderr=subprocess.DEVNULL, check=True, timeout=90,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        blobs.seek(0)
        for item in files:
            oid, kind, size = blobs.readline(128).split()
            if oid.decode("ascii") != item.object_id or kind != b"blob" or not size.isdigit():
                raise ValueError("missing blob")
            target = folder / item.path
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.resolve().is_relative_to(folder):
                raise ValueError("invalid path")
            remaining = int(size)
            digest = hashlib.sha1(b"blob " + size + b"\0", usedforsecurity=False)
            with target.open("xb") as out:
                while remaining:
                    chunk = blobs.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError("incomplete blob")
                    remaining -= len(chunk)
                    digest.update(chunk)
                    out.write(chunk)
            if digest.hexdigest() != item.object_id or blobs.read(1) != b"\n":
                raise ValueError("invalid content")
    launchers = _launchers(files)
    return launchers[0] if len(launchers) == 1 else ""


def export_local_version(task, registry: Path, version: str, pick_destination) -> dict:
    """Use a native folder choice. Never replace a project or launch its code."""
    if version not in ("original", "saved"):
        raise RepositoryWorkspaceError("local_version_unavailable")
    try:
        repo, sha = _saved_version(task, registry, version)
        selected = pick_destination(version)
        if not selected:
            return {"cancelled": True}
        parent = Path(selected).resolve(strict=True)
        if (not parent.is_dir() or parent.is_relative_to(repo) or parent.is_relative_to(registry.parent)
                or str(parent).startswith("\\\\")):
            raise RepositoryWorkspaceError("local_version_destination")
        label = "版本" if version == "saved" else "原版"
        destination = parent / f"Nerelan-{label}-{sha[:8]}"
        if os.path.lexists(destination):
            raise RepositoryWorkspaceError("local_version_exists")
        with tempfile.TemporaryDirectory(dir=parent, prefix=".nerelan-") as scratch:
            staged = Path(scratch) / "project"
            staged.mkdir()
            launcher = _write_version(repo, sha, staged)
            # On Windows rename refuses an existing target, including an empty directory.
            if os.path.lexists(destination):
                raise RepositoryWorkspaceError("local_version_exists")
            staged.rename(destination)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        raise RepositoryWorkspaceError("local_version_failed") from exc
    opened = False
    if os.name == "nt":
        try:
            os.startfile(str(destination), "explore")
            opened = True
        except OSError:
            pass
    return {"folder": str(destination), "opened": opened, "launcher": launcher, "version": version,
            "task_id": task.id, "commit_sha": sha}


_WINDOWS = os.name == "nt"


def try_local_version(task, registry: Path, confirm) -> dict:
    """Only a checked local delivery and a separate native confirmation may start code."""
    from .trusted_client import client_environment
    import sys

    if not _WINDOWS:
        raise RepositoryWorkspaceError("project_picker_unavailable")
    try:
        repo, sha = _saved_version(task, registry, "saved")
        if not _passed_checks(_delivery_receipt(task)):
            raise RepositoryWorkspaceError("local_trial_unverified")
        candidates = _launchers(_base_entries(repo, sha))
        if len(candidates) != 1:
            raise RepositoryWorkspaceError("local_trial_unsupported")
        launcher = candidates[0]
        if not confirm(str(repo), sha[:8], launcher):
            return {"cancelled": True}
        # Materialize only after consent. Never execute the editable checkout or an old export.
        # Keep the private copy: the user may have saved data in it during the trial.
        parent = registry.parent / "trials"
        parent.mkdir(exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix=f"Nerelan-{sha[:8]}-", dir=parent)).resolve()
        if _write_version(repo, sha, folder) != launcher:
            raise RepositoryWorkspaceError("local_trial_unsupported")
        process = subprocess.Popen([sys.executable, "-E", "-B", str(folder / launcher)], cwd=folder,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=client_environment())
        try:
            process.wait(timeout=0.8)
        except subprocess.TimeoutExpired:
            return {"folder": str(folder), "opened": True, "launcher": launcher, "version": "try",
                    "task_id": task.id, "commit_sha": sha}
        raise RepositoryWorkspaceError("local_trial_closed")
    except (ValueError, KeyError, TypeError, AttributeError, OSError, subprocess.SubprocessError) as exc:
        raise RepositoryWorkspaceError("local_trial_failed") from exc


def project_versions(goals, registry: Path, repository: str) -> dict:
    """Read one registered local project's deliveries and unfinished work from the task store."""
    from .local_drafts import draft_record
    from .run_store import TaskStoreError

    entry = load_project_workspaces(registry).get(repository)
    if not entry or entry.mode != "local":
        raise RepositoryWorkspaceError("local_project_unavailable")
    store = goals.store
    # The order of successful saves is authoritative. A later task update (or
    # continuation of an older version) must not promote the wrong checkout.
    with store._lock:
        rows = store._conn.execute(
            "SELECT t.id,t.status,t.updated_at,coalesce(g.title,substr(t.title,1,100)) AS title,"
            "g.id AS goal_id,g.idempotency_key,g.executor_kind,s.source_task_id,e.seq AS saved "
            "FROM tasks t LEFT JOIN platform_goal_task_links l ON l.task_id=t.id "
            "LEFT JOIN platform_goals g ON l.goal_id=g.id AND g.revision=l.goal_revision AND g.repository=t.repository "
            "LEFT JOIN platform_local_goal_sources s ON s.goal_id=g.id "
            "LEFT JOIN task_evidence e ON e.task_id=t.id AND e.category='LocalDelivery' "
            "WHERE t.repository=? AND (e.seq IS NOT NULL OR t.status IN "
            "('QUEUED','PREPARING_WORKSPACE','RUNNING','VALIDATING','READY_FOR_REVIEW','COMPLETED','BLOCKED','FAILED')) "
            "ORDER BY e.seq DESC,t.updated_at DESC,t.rowid DESC", (repository,)).fetchall()
        pending = store._conn.execute(
            "SELECT g.id,g.title,g.updated_at,g.idempotency_key,g.executor_kind,s.source_task_id FROM platform_goals g "
            "LEFT JOIN platform_local_goal_sources s ON s.goal_id=g.id "
            "WHERE g.repository=? AND g.status IN ('DRAFT','PLANNED','APPROVED') AND g.window_id='' "
            "ORDER BY g.updated_at DESC", (repository,)).fetchall()

    current, original, older, unfinished = None, None, [], []
    # Count in receipt order before any filtering. Never infer the original
    # from the last visible item if the earliest receipt cannot be checked.
    number = sum(row["saved"] is not None for row in rows)
    continued = set()
    replacements = set()
    retries = {}

    def note_continuation(row):
        if row["source_task_id"]:
            continued.add(row["source_task_id"])
        if row["idempotency_key"]:
            replacements.add((row["idempotency_key"], row["executor_kind"], row["source_task_id"]))

    unavailable = 0
    for row in rows:
        item = {"task_id": row["id"], "goal_id": row["goal_id"], "title": row["title"].partition("\n")[0][:100],
                "updated_at": row["updated_at"]}
        if row["saved"] is not None:
            item["number"] = number
            number -= 1
            try:
                task = store.get_task(row["id"], event_limit=0)
                receipt = _delivery_receipt(task)
                checked = _passed_checks(receipt)
                item.update(commit_sha=receipt["commit_sha"], base_sha=receipt["base_sha"], checked=checked,
                            file_count=len(receipt.get("changed_files") or []))
                if item["number"] == 1 or (checked and current is None):
                    repo, sha = _saved_version(task, registry, "saved")
                    if item["number"] == 1 and entry.validation_profile != "offline_html":
                        original = item
                if checked and current is None:
                    item["can_try"] = (entry.validation_profile == "offline_html"
                                       or len(_launchers(_base_entries(repo, sha))) == 1)
                    if entry.validation_profile == "offline_html":
                        item["trials"] = receipt["validations"][0].get("trials", [])
                    current = item
                else:
                    # The export/continue action rechecks the saved object at use time.
                    older.append(item)
            except (ValueError, KeyError, TypeError, RuntimeError, OSError, subprocess.SubprocessError, TaskStoreError):
                # An unreadable save does not reopen the draft used to make it.
                unavailable += 1
        elif row["status"] in {"READY_FOR_REVIEW", "COMPLETED"}:
            if entry.validation_profile == "offline_html":
                task = store.get_task(row["id"], event_limit=0)
                last = next((e for e in reversed(task.evidence_refs) if e.get("category") == "ValidationCommand"), None)
                if last and last.get("status") == "FAILED":
                    try:
                        item["trials"] = json.loads(last["detail"]).get("trials", [])
                    except (KeyError, TypeError, ValueError, AttributeError):
                        pass
            unfinished.append(dict(item, kind="unsaved"))
        elif row["status"] in {"FAILED", "BLOCKED"}:
            if not row["goal_id"]:
                continue
            try:
                task = store.get_task(row["id"], event_limit=0)
                record = draft_record(task)
                goal = goals.control_store.get_goal(row["goal_id"])
                offer = goals.desktop_recovery(goal, task)
                if record and record["paths"]:
                    unfinished.append(dict(item, kind="draft", file_count=len(record["paths"]), can_continue=bool(offer)))
                elif offer:
                    retries[row["id"]] = offer.get("source_task_id")
                    unfinished.append(dict(item, kind="retry"))
                else:
                    continue
            except (TaskStoreError, ValueError, KeyError, TypeError):
                unavailable += 1
                continue
        else:
            unfinished.append(dict(item, kind="active"))
        note_continuation(row)

    for goal in pending:
        unfinished.append({"kind": "plan", "task_id": None, "goal_id": goal["id"],
                           "title": goal["title"], "updated_at": goal["updated_at"]})
        note_continuation(goal)

    # A sign-in failure may have no edits. Its replacement inherits the
    # earlier file source, not the failed task. Match the exact existing
    # AssistantRecovery request key, executor and source for display only.
    for task_id, source in retries.items():
        action = "resume" if source else "switch"
        if any((f"ui-goal-{action}-{task_id}-{executor}", executor, source) in replacements
               for executor in ("codex", "claude_code")):
            continued.add(task_id)

    # Keep earlier attempts in task history. A single chain gets just its latest
    # actionable draft, even if it was interrupted and handed off several times.
    unfinished = [row for row in unfinished if row["task_id"] not in continued]
    unfinished.sort(key=lambda row: row["updated_at"], reverse=True)
    return {"repository": repository, "current": current, "older": older, "original": original,
            "unfinished": unfinished, "unavailable": unavailable}
