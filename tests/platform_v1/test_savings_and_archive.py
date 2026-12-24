"""Tests for local 30-day archive and context builder archive filtering."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from reverse_agent.platform_v1.local_archive import (
    archive_stale_items,
    is_archived_path,
    list_archived_items,
    restore_archived_item,
)


def test_archive_moves_only_stale_files_and_restores_safely(tmp_path: Path) -> None:
    now = time.time()
    old_file = tmp_path / "drafts" / "old_note.md"
    old_file.parent.mkdir(parents=True)
    old_file.write_text("old note", encoding="utf-8")
    old_ts = now - 35 * 86_400
    os.utime(old_file, (old_ts, old_ts))

    fresh_file = tmp_path / "drafts" / "fresh_note.md"
    fresh_file.write_text("fresh note", encoding="utf-8")
    os.utime(fresh_file, (now - 5 * 86_400, now - 5 * 86_400))

    # Nested protected directories (.git, node_modules) must never be archived.
    nested_git = tmp_path / "child" / ".git" / "config"
    nested_git.parent.mkdir(parents=True)
    nested_git.write_text("[core]\n", encoding="utf-8")
    os.utime(nested_git, (old_ts, old_ts))
    nested_nm = tmp_path / "frontend" / "node_modules" / "pkg.js"
    nested_nm.parent.mkdir(parents=True)
    nested_nm.write_text("module.exports = {}\n", encoding="utf-8")
    os.utime(nested_nm, (old_ts, old_ts))

    moved = archive_stale_items(tmp_path, max_age_days=30, now=now)
    assert moved == ["drafts/old_note.md"]
    assert not old_file.exists()
    assert fresh_file.exists()
    assert nested_git.exists()
    assert nested_nm.exists()

    archived = list_archived_items(tmp_path)
    assert [item["path"] for item in archived] == ["drafts/old_note.md"]
    assert is_archived_path(tmp_path / "archive" / "drafts" / "old_note.md") is True
    assert is_archived_path(tmp_path / "drafts" / "fresh_note.md") is False

    # Restore brings file back intact.
    restored = restore_archived_item(tmp_path, "drafts/old_note.md")
    assert restored == "drafts/old_note.md"
    assert old_file.read_text(encoding="utf-8") == "old note"
    assert list_archived_items(tmp_path) == []


def test_archive_blocks_traversal_and_overwrite(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="invalid_relative_path"):
        restore_archived_item(tmp_path, "../escape.md")

    archived = tmp_path / "archive" / "note.md"
    archived.parent.mkdir(parents=True)
    archived.write_text("archived", encoding="utf-8")
    live = tmp_path / "note.md"
    live.write_text("newer", encoding="utf-8")
    with pytest.raises(FileExistsError):
        restore_archived_item(tmp_path, "note.md")
    assert live.read_text(encoding="utf-8") == "newer"


def test_context_builder_skips_archived_paths(tmp_path: Path) -> None:
    from reverse_agent.platform_v1.context_builder import _validate_visible_paths

    (tmp_path / "live.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "archive" / "old").mkdir(parents=True)
    (tmp_path / "archive" / "old" / "stale.py").write_text("y = 2\n", encoding="utf-8")
    visible = _validate_visible_paths(["live.py", "archive/old/stale.py"], tmp_path.resolve())
    assert visible == ("live.py",)
