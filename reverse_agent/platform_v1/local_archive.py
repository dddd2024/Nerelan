"""Local 30-day cold archive helper (zero cloud/GitHub coupling, no deletes)."""

from __future__ import annotations

import math
import os
import stat
import time
from pathlib import Path
from typing import Any, Iterator

ARCHIVE_DIR_NAME = "archive"
DEFAULT_MAX_AGE_DAYS = 30
_PROTECTED = frozenset({
    ".git", ARCHIVE_DIR_NAME, ".platform_v1_runtime", ".nerelan_cheatsheets", "node_modules", "__pycache__",
})


def _name(name: str) -> str:
    # Win32 also accepts a trailing dot or space as an alias for the same name.
    return os.path.normcase(name.rstrip(". ")) if os.name == "nt" else name


def is_archived_path(path: str | Path) -> bool:
    """Return True when any path segment is the local ``archive`` directory."""
    raw = str(path).replace("\\", "/")
    return any(_name(part) == ARCHIVE_DIR_NAME for part in raw.split("/"))


def _allowed(name: str) -> bool:
    return (name not in {"", ".", ".."} and _name(name) not in _PROTECTED
            and ":" not in name and "\\" not in name and not any(ord(c) < 32 for c in name)
            and (os.name != "nt" or not os.path.isreserved(name)))


def _safe_relative(rel_path: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError("invalid_relative_path")
    cleaned = rel_path.replace("\\", "/")
    parts = cleaned.split("/")
    if not all(_allowed(part) for part in parts):
        raise ValueError("invalid_relative_path")
    return Path(*parts)


def _plain(path: Path, *, check_name: bool = False) -> os.stat_result | None:
    # lstat keeps the link visible. Resolving first would silently turn a
    # Windows directory junction into the directory it points to.
    try:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return None
        # Compare the actual long name only after excluding redirects. A
        # literal folder named "REAL~1" is valid, an 8.3 alias for another
        # directory (even .git) would restore to a different path.
        if os.name == "nt" and check_name and _name(path.resolve(strict=True).name) != _name(path.name):
            return None
    except OSError:
        return None
    return info


def _directory(path: Path, *, project: Path | None = None, create: bool = False) -> bool:
    """Check components from the root down before entering or creating a child."""
    for part in (*reversed(path.parents), path):
        child = project is not None and project in part.parents
        if child and create and not os.path.lexists(part):
            part.mkdir(exist_ok=True)
        info = _plain(part, check_name=child)
        if info is None or not stat.S_ISDIR(info.st_mode):
            return False
    return True


def _files(root: Path, *, project: Path | None = None) -> Iterator[tuple[Path, os.stat_result]]:
    if not _directory(root, project=project):
        return
    for current, dirs, files in os.walk(root, followlinks=False):
        folder = Path(current)
        dirs[:] = [d for d in dirs if _allowed(d) and _plain(folder / d) is not None]
        for name in files:
            if not _allowed(name):
                continue
            path = folder / name
            info = _plain(path)
            if info is not None and stat.S_ISREG(info.st_mode):
                yield path, info


def _unchanged(path: Path, observed: os.stat_result) -> bool:
    current = _plain(path) if _directory(path.parent) else None
    return (current is not None and os.path.samestat(current, observed)
            and current.st_mtime_ns == observed.st_mtime_ns and current.st_size == observed.st_size)


def _move_new(src: Path, dst: Path, observed: os.stat_result) -> None:
    if not _unchanged(src, observed):
        raise FileNotFoundError("archive_source_changed")
    # Never let a move fall back to copying over another file or into a
    # directory. On POSIX rename would silently replace a concurrent writer.
    if os.name == "nt":
        src.rename(dst)
    else:
        os.link(src, dst, follow_symlinks=False)
        try:
            if not _unchanged(dst, observed) or not _unchanged(src, observed):
                raise OSError("archive_move_changed")
            src.unlink()
        except OSError:
            # Undo the link only if both names still refer to the original
            # file. A competing writer may have moved or replaced either.
            live = _plain(src) if _directory(src.parent) else None
            linked = _plain(dst) if _directory(dst.parent) else None
            if (live is not None and linked is not None and linked.st_nlink >= 2
                    and os.path.samestat(live, observed) and os.path.samestat(linked, observed)):
                dst.unlink()
            raise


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
    root_path = Path(root).absolute()
    cutoff = (time.time() if now is None else float(now)) - (max_age_days * 86_400.0)
    if not math.isfinite(cutoff):
        raise ValueError("invalid_archive_cutoff")
    archive_root = root_path / ARCHIVE_DIR_NAME
    moved: list[str] = []

    for src, info in _files(root_path):
        if info.st_mtime >= cutoff:
            continue
        rel = src.relative_to(root_path)
        dst = archive_root / rel
        if not _directory(dst.parent, project=root_path, create=True) or os.path.lexists(dst):
            continue
        try:
            _move_new(src, dst, info)
        except (FileExistsError, FileNotFoundError):
            continue
        moved.append(rel.as_posix())
    return sorted(moved)


def list_archived_items(root: str | Path) -> list[dict[str, Any]]:
    """List files currently stored under ``root/archive/``."""
    project = Path(root).absolute()
    archive_root = project / ARCHIVE_DIR_NAME
    return [{"path": path.relative_to(archive_root).as_posix(), "size_bytes": info.st_size,
             "mtime": info.st_mtime} for path, info in sorted(_files(archive_root, project=project))]


def restore_archived_item(root: str | Path, rel_path: str) -> str:
    """Restore one file from ``root/archive/<rel_path>`` back to ``root/<rel_path>``."""
    root_path = Path(root).absolute()
    rel = _safe_relative(rel_path)
    src = root_path / ARCHIVE_DIR_NAME / rel
    info = _plain(src, check_name=True) if _directory(src.parent, project=root_path) else None
    if info is None or not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError("archived_item_not_found")
    dst = root_path / rel
    if not _directory(dst.parent, project=root_path, create=True):
        raise ValueError("invalid_restore_target")
    if os.path.lexists(dst):
        raise FileExistsError("restore_target_already_exists")
    _move_new(src, dst, info)
    return rel.as_posix()
