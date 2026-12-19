"""Local 30-day cold archive helper (zero cloud/GitHub coupling, no deletes)."""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any

ARCHIVE_DIR_NAME = "archive"
DEFAULT_MAX_AGE_DAYS = 30
_SKIP_TOP_DIRS = frozenset({".git", ARCHIVE_DIR_NAME, ".platform_v1_runtime", ".nerelan_cheatsheets", "node_modules", "__pycache__"})


def is_archived_path(path: str | Path) -> bool:
    """Return True when any path segment is the local ``archive`` directory."""
    raw = str(path).replace("\\", "/")
    parts = [part for part in raw.split("/") if part and part != "."]
    return ARCHIVE_DIR_NAME in parts


def _safe_relative(rel_path: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError("invalid_relative_path")
    cleaned = rel_path.replace("\\", "/")
    parts = cleaned.split("/")
    if cleaned.startswith("/") or any(p in {"", ".", ".."} for p in parts) or any(ord(c) < 32 for c in cleaned):
        raise ValueError("invalid_relative_path")
    if ":" in parts[0]:
        raise ValueError("invalid_relative_path")
    return Path(*parts)


def archive_stale_items(
    root: str | Path,
    *,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    now: float | None = None,
) -> list[str]:
    """Move regular files older than ``max_age_days`` into ``root/archive/``.

    Never deletes user data, never follows symlinks, and never overwrites an
    existing file already inside ``archive/``.
    """
    if isinstance(max_age_days, bool) or max_age_days <= 0:
        raise ValueError("max_age_days_must_be_positive")
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        return []
    cutoff = (time.time() if now is None else float(now)) - (max_age_days * 86_400.0)
    archive_root = root_path / ARCHIVE_DIR_NAME
    moved: list[str] = []

    for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
        current = Path(dirpath)
        rel_dir = current.relative_to(root_path)
        if not rel_dir.parts:
            dirnames[:] = [d for d in dirnames if d not in _SKIP_TOP_DIRS and not (current / d).is_symlink()]
        else:
            dirnames[:] = [d for d in dirnames if d != ARCHIVE_DIR_NAME and not (current / d).is_symlink()]
        for name in filenames:
            src = current / name
            if src.is_symlink() or not src.is_file():
                continue
            try:
                stat = src.stat()
            except OSError:
                continue
            if stat.st_mtime >= cutoff:
                continue
            rel = src.relative_to(root_path)
            dst = archive_root / rel
            if dst.exists():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            moved.append(rel.as_posix())
    return sorted(moved)


def list_archived_items(root: str | Path) -> list[dict[str, Any]]:
    """List files currently stored under ``root/archive/``."""
    archive_root = Path(root).resolve() / ARCHIVE_DIR_NAME
    if not archive_root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(archive_root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        stat = path.stat()
        rel = path.relative_to(archive_root).as_posix()
        items.append({"path": rel, "size_bytes": stat.st_size, "mtime": stat.st_mtime})
    return items


def restore_archived_item(root: str | Path, rel_path: str) -> str:
    """Restore one file from ``root/archive/<rel_path>`` back to ``root/<rel_path>``."""
    root_path = Path(root).resolve()
    rel = _safe_relative(rel_path)
    src = (root_path / ARCHIVE_DIR_NAME / rel).resolve()
    archive_root = (root_path / ARCHIVE_DIR_NAME).resolve()
    if archive_root not in src.parents or not src.is_file() or src.is_symlink():
        raise FileNotFoundError("archived_item_not_found")
    dst = (root_path / rel).resolve()
    if root_path not in dst.parents:
        raise ValueError("invalid_restore_target")
    if dst.exists():
        raise FileExistsError("restore_target_already_exists")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return rel.as_posix()
