"""Dependency trees inside a checked workspace directory (#1605).

Node resolves ``require`` through any directory spelled ``node_modules``; on a
case-insensitive file system (Windows, default macOS) ``Node_Modules`` is the
same directory to it. Every match here therefore ignores case, so a
differently-cased tree cannot survive a scrub and forge a check.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil

NODE_MODULES = "node_modules"


def is_node_modules(name: str) -> bool:
    return name.casefold() == NODE_MODULES


def _is_link(path: str) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


def _remove(path: str) -> None:
    if _is_link(path):
        # Only the link goes; a shared dependency tree it points to stays.
        try:
            os.unlink(path)
        except (IsADirectoryError, PermissionError):
            os.rmdir(path)
    elif os.path.isdir(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def remove_node_modules(directory: Path) -> list[str]:
    """Remove every ``node_modules`` entry below ``directory``, whatever its case.

    Returns the removed paths relative to ``directory`` (POSIX form). Links are
    unlinked, never followed, and ``.git`` is not entered.
    """
    top = Path(directory)
    removed = []
    stack = [str(top)]
    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            children = list(entries)
        for entry in children:
            if is_node_modules(entry.name):
                _remove(entry.path)
                removed.append(Path(entry.path).relative_to(top).as_posix())
            elif (entry.name != ".git" and not _is_link(entry.path)
                    and entry.is_dir(follow_symlinks=False)):
                stack.append(entry.path)
    return sorted(removed)
