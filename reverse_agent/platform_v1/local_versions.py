"""Take away the exact files saved by local delivery, or their pre-change version."""
from __future__ import annotations

import hashlib
import json
import ntpath
import os
from pathlib import Path
import re
import subprocess
import tempfile

from .repository_workspace import RepositoryWorkspaceError, git_identity_environment, load_project_workspaces
from .workspace_drift import _base_entries, _git_bytes


def _saved_version(task, registry: Path, version: str) -> tuple[Path, str]:
    entry = load_project_workspaces(registry).get(task.repository)
    if not entry or entry.mode != "local" or task.status not in {"READY_FOR_REVIEW", "COMPLETED"}:
        raise RepositoryWorkspaceError("local_version_unavailable")
    rows = [item for item in task.evidence_refs if item.get("category") == "LocalDelivery"]
    if len(rows) != 1 or rows[0].get("status") != "DELIVERED":
        raise RepositoryWorkspaceError("local_version_unavailable")
    receipt = json.loads(rows[0]["detail"])
    if not isinstance(receipt, dict):
        raise RepositoryWorkspaceError("local_version_unavailable")
    saved, base = receipt.get("commit_sha"), receipt.get("base_sha")
    if (receipt.get("task_id") != task.id or receipt.get("repository") != task.repository
            or not receipt.get("branch") or receipt["branch"] != rows[0].get("label")
            or saved != rows[0].get("value")
            or not all(isinstance(sha, str) and re.fullmatch("[a-f0-9]{40}", sha) for sha in (saved, base))):
        raise RepositoryWorkspaceError("local_version_unavailable")
    repo = entry.repo_dir.resolve(strict=True)
    # Commit identities come solely from the durable receipt, never HEAD or a mutable file.
    if _git_bytes(repo, "rev-list", "--parents", "-1", saved, "--").decode().split() != [saved, base]:
        raise RepositoryWorkspaceError("local_version_unavailable")
    return repo, saved if version == "saved" else base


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
    launchers = [f.path for f in files if "/" not in f.path and f.path.lower().endswith(".pyw")]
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
        label = "新版" if version == "saved" else "原版"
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
        delivery = next(item for item in task.evidence_refs if item.get("category") == "LocalDelivery")
        checks = json.loads(delivery["detail"]).get("validations")
        if not checks or not all(item.get("returncode") == 0 for item in checks):
            raise RepositoryWorkspaceError("local_trial_unverified")
        candidates = [item.path for item in _base_entries(repo, sha)
                      if "/" not in item.path and item.path.lower().endswith(".pyw")]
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
