"""Deterministic non-Git directory task snapshot, check, and delivery receipt (#1575)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
import subprocess
from typing import Any, Mapping, Sequence

from reverse_agent.executor_neutral.core import _path_allowed
from .functional_validation import normalize_allowed_paths
from .run_store import TaskStoreError, json_dumps_stable

_SKIPPED_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", "node_modules"})


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _track_mode_bits() -> bool:
    return os.name != "nt"


def snapshot_directory(root: str | Path) -> dict[str, dict[str, Any]]:
    """Deterministic relative POSIX -> {size, sha256, mode_bits} manifest for a non-Git workspace.

    Refuses symlinks and junctions inside scanned workspace trees so checks cannot
    smuggle mutations outside the directory boundary. Skips common VCS/cache/dep
    trees listed in ``_SKIPPED_DIRS`` (``.git``, ``__pycache__``, ``.pytest_cache``,
    ``node_modules``) so tool-generated caches are not hashed into receipts.
    """
    is_junction = getattr(os.path, "isjunction", None)
    base = Path(root).expanduser().resolve(strict=True)
    if not base.is_dir():
        raise TaskStoreError("directory_workspace_invalid")
    manifest: dict[str, dict[str, Any]] = {}
    stack: list[Path] = [base]
    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                if entry.is_symlink() or (callable(is_junction) and is_junction(entry.path)):
                    raise TaskStoreError(f"directory_symlink_forbidden:{entry.name}")
                path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.casefold() not in _SKIPPED_DIRS:
                        stack.append(path)
                elif entry.is_file(follow_symlinks=False):
                    rel = path.relative_to(base).as_posix()
                    st = entry.stat(follow_symlinks=False)
                    manifest[rel] = {
                        "size": st.st_size,
                        "sha256": _sha256_file(path),
                        "mode_bits": (st.st_mode & 0o111) if _track_mode_bits() else 0,
                    }
    return dict(sorted(manifest.items()))


def diff_directory_manifests(
    before: Mapping[str, Mapping[str, Any]],
    after: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, str]]:
    """Sorted list of A/M/D file records between two directory manifests."""
    changes: list[dict[str, str]] = []
    for rel in sorted(set(before) | set(after)):
        b_row = before.get(rel)
        a_row = after.get(rel)
        if b_row is None and a_row is not None:
            changes.append({"path": rel, "status": "A", "sha256": str(a_row.get("sha256", ""))})
        elif a_row is None and b_row is not None:
            changes.append({"path": rel, "status": "D", "sha256": ""})
        elif b_row != a_row and a_row is not None:
            changes.append({"path": rel, "status": "M", "sha256": str(a_row.get("sha256", ""))})
    return changes


def deliver_directory_task(
    workspace_dir: str | Path,
    *,
    before_manifest: Mapping[str, Mapping[str, Any]],
    allowed_paths: Sequence[str] = (),
    check_argv: Sequence[str] = (),
    timeout_seconds: float = 120.0,
) -> dict[str, Any]:
    """Verify non-Git directory modifications, run bounded checks, and issue a delivery receipt."""
    root = Path(workspace_dir).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise TaskStoreError("directory_workspace_invalid")
    after_before_check = snapshot_directory(root)
    changes = diff_directory_manifests(before_manifest, after_before_check)
    if not changes:
        return {
            "mode": "directory",
            "passed": False,
            "verified": False,
            "reason": "directory_changes_empty",
            "changed_files": [],
            "check": None,
            "receipt_digest": "",
        }
    normalized = normalize_allowed_paths(allowed_paths)
    if normalized:
        disallowed = [item["path"] for item in changes if not _path_allowed(item["path"], normalized)]
        if disallowed:
            return {
                "mode": "directory",
                "passed": False,
                "verified": False,
                "reason": f"directory_path_outside_allowlist:{disallowed[0]}",
                "changed_files": changes,
                "disallowed_paths": disallowed,
                "check": None,
                "receipt_digest": "",
            }
    check_summary: dict[str, Any] | None = None
    if check_argv:
        argv = [str(part) for part in check_argv]
        try:
            proc = subprocess.run(
                argv,
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "mode": "directory",
                "passed": False,
                "verified": False,
                "reason": "directory_check_timeout",
                "changed_files": changes,
                "check": {"argv": argv, "exit_code": None, "timed_out": True},
                "receipt_digest": "",
            }
        except OSError:
            return {
                "mode": "directory",
                "passed": False,
                "verified": False,
                "reason": "directory_check_launch_failed",
                "changed_files": changes,
                "check": {"argv": argv, "exit_code": None, "launch_failed": True},
                "receipt_digest": "",
            }
        check_summary = {
            "argv": argv,
            "exit_code": int(proc.returncode),
            "output_digest": hashlib.sha256((proc.stdout + proc.stderr).encode("utf-8", "replace")).hexdigest(),
        }
        if proc.returncode != 0:
            return {
                "mode": "directory",
                "passed": False,
                "verified": False,
                "reason": "directory_check_failed",
                "changed_files": changes,
                "check": check_summary,
                "receipt_digest": "",
            }
    after_check = snapshot_directory(root)
    if after_check != after_before_check:
        return {
            "mode": "directory",
            "passed": False,
            "verified": False,
            "reason": "directory_mutated_during_check",
            "changed_files": changes,
            "check": check_summary,
            "receipt_digest": "",
        }
    manifest_digest = hashlib.sha256(json_dumps_stable(after_check).encode("utf-8")).hexdigest()
    body = {
        "mode": "directory",
        "workspace_dir": str(root),
        "manifest_digest": manifest_digest,
        "changed_files": changes,
        "check": check_summary,
    }
    receipt_digest = hashlib.sha256(json_dumps_stable(body).encode("utf-8")).hexdigest()
    return {
        **body,
        "passed": True,
        "verified": True,
        "reason": "directory_delivery_verified",
        "receipt_digest": receipt_digest,
    }
