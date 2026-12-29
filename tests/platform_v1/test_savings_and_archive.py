"""Tests for local 30-day archive and context builder archive filtering."""

from __future__ import annotations

import os
import subprocess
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


def _directory_link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "New-Item -ItemType Junction -Path $env:LINK_PATH -Target $env:LINK_TARGET -ErrorAction Stop"],
            env={**os.environ, "LINK_PATH": str(link), "LINK_TARGET": str(target)},
            check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        assert link.is_junction()
    else:
        link.symlink_to(target, target_is_directory=True)
    assert link.resolve() == target.resolve()


@pytest.mark.parametrize("location", [".", "alias", "archive", "archive/notes"])
def test_archive_never_moves_through_directory_links(tmp_path, location):
    root = tmp_path / "work"
    other = tmp_path / "unrelated"
    _directory_link(root / location, other)
    adjacent = other / "keep.txt"
    adjacent.write_bytes(b"untouched")
    live = root / "notes" / "old.txt"
    live.parent.mkdir(parents=True)
    live.write_bytes(b"local")
    moved = archive_stale_items(root, now=time.time() + 35 * 86400)
    assert adjacent.read_bytes() == b"untouched"
    if location == "alias":
        assert moved == ["notes/old.txt"]
        assert (root / "archive" / "notes" / "old.txt").read_bytes() == b"local"
    else:
        assert moved == []
        assert live.read_bytes() == b"local"
        if location != ".":
            assert not (other / "old.txt").exists() and not (other / "notes" / "old.txt").exists()


@pytest.mark.parametrize("location", ["archive", "archive/notes", "notes"])
def test_list_and_restore_respect_directory_links_on_either_side(tmp_path, location):
    root, other = tmp_path / "work", tmp_path / "unrelated"
    _directory_link(root / location, other)
    archived = root / "archive" / "notes" / "history.txt"
    archived.parent.mkdir(parents=True, exist_ok=True)
    archived.write_bytes(b"only copy")
    if location.startswith("archive"):
        assert list_archived_items(root) == []
    with pytest.raises((FileNotFoundError, ValueError)):
        restore_archived_item(root, "notes/history.txt")
    assert archived.read_bytes() == b"only copy"
    assert not (root / "notes" / "history.txt").exists()


def test_archive_preserves_worktree_git_file_and_protected_restore_paths(tmp_path):
    marker = tmp_path / ".git"
    marker.write_bytes(b"gitdir: example")
    assert archive_stale_items(tmp_path, now=time.time() + 35 * 86400) == []
    assert marker.read_bytes() == b"gitdir: example"
    for path in ["sub/.git/config", "notes/C:target", "archive/nested.txt", "project/node_modules/file"]:
        with pytest.raises(ValueError, match="invalid_relative_path"):
            restore_archived_item(tmp_path, path)


def test_recheck_fresh_edits_and_do_not_replace_concurrent_destinations(tmp_path, monkeypatch):
    from reverse_agent.platform_v1 import local_archive

    original_files = local_archive._files
    old = time.time() - 35 * 86400
    for name in ("edited.txt", "overlap.txt"):
        (tmp_path / name).write_bytes(b"original")
        os.utime(tmp_path / name, (old, old))

    def changed_during_scan(root):
        for src, info in original_files(root):
            if src.name == "edited.txt":
                src.write_bytes(b"new content during scan")
            else:
                (root / "archive").mkdir(exist_ok=True)
                (root / "archive" / src.name).write_bytes(b"already archived")
            yield src, info

    monkeypatch.setattr(local_archive, "_files", changed_during_scan)
    assert archive_stale_items(tmp_path) == []
    assert (tmp_path / "edited.txt").read_bytes() == b"new content during scan"
    assert (tmp_path / "overlap.txt").read_bytes() == b"original"
    assert (tmp_path / "archive" / "overlap.txt").read_bytes() == b"already archived"


def test_invalid_cutoff_does_not_archive_every_file(tmp_path):
    note = tmp_path / "fresh.txt"
    note.write_bytes(b"local")
    with pytest.raises(ValueError, match="invalid_archive_cutoff"):
        archive_stale_items(tmp_path, now=float("nan"))
    assert note.read_bytes() == b"local"


def test_file_symlinks_never_redirect_an_archive_or_restore(tmp_path):
    work, history = tmp_path / "work", tmp_path / "work" / "archive"
    history.mkdir(parents=True)
    (work / "local").write_bytes(b"new")
    try:
        (history / "local").symlink_to(work / "local")
    except OSError:
        if os.name == "nt":
            pytest.skip("file symlinks unavailable, directory junctions tested separately")
        raise
    (history / "kept").write_bytes(b"earlier")
    (history / "redirect").symlink_to(history / "kept")
    (work / "kept").symlink_to(tmp_path / "missing")
    assert archive_stale_items(work, now=time.time() + 35 * 86400) == []
    assert [row["path"] for row in list_archived_items(work)] == ["kept"]
    with pytest.raises(FileNotFoundError):
        restore_archived_item(work, "redirect")
    with pytest.raises(FileExistsError):
        restore_archived_item(work, "kept")
    assert (history / "kept").read_bytes() == b"earlier"
    assert not (tmp_path / "missing").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows directory aliases")
def test_mixed_case_archive_and_dependencies_stay_out_of_context_and_moves(tmp_path):
    from reverse_agent.platform_v1.context_builder import _validate_visible_paths

    for name in ["Archive/stale.txt", "vendor/Node_Modules/package.js", "work/.GiT/config"]:
        path = tmp_path / name
        path.parent.mkdir(parents=True)
        path.write_bytes(b"keep")
    assert _validate_visible_paths(["Archive/stale.txt", "Archive./stale.txt"], tmp_path.resolve()) == ()
    assert archive_stale_items(tmp_path, now=time.time() + 35 * 86400) == []
    for path in [".GiT/config", "notes/.. /file", "folder/file:stream"]:
        with pytest.raises(ValueError, match="invalid_relative_path"):
            restore_archived_item(tmp_path, path)


def _short_name(path: Path) -> str:
    import ctypes

    buffer = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
    assert 0 < size < len(buffer)
    short = Path(buffer.value).name
    if short.casefold() == path.name.casefold():
        pytest.skip("this volume does not generate 8.3 names")
    assert (path.parent / short).samefile(path)
    return short


@pytest.mark.skipif(os.name != "nt", reason="Windows 8.3 aliases")
@pytest.mark.parametrize("name", [".git", "Node_Modules", "Production reports 2025"])
@pytest.mark.parametrize("restore", [True, False])
def test_short_alias_cannot_redirect_a_directory_move(tmp_path, name, restore):
    history = tmp_path / "Archive"
    src, dst = (history, tmp_path) if restore else (tmp_path, history)
    destination = dst / name
    destination.mkdir(parents=True)
    rel = Path(_short_name(destination)) / "local.txt"
    original = src / rel
    original.parent.mkdir(parents=True)
    original.write_bytes(b"keep here")
    if restore:
        with pytest.raises(ValueError, match="invalid_restore_target"):
            restore_archived_item(tmp_path, rel.as_posix())
    else:
        assert archive_stale_items(tmp_path, now=time.time() + 35 * 86400) == []
    assert original.read_bytes() == b"keep here"
    assert not (destination / rel.name).exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows 8.3 aliases")
def test_restore_checks_the_stored_filename_as_well_as_directories(tmp_path):
    note = tmp_path / "archive" / "Quarterly report notes.txt"
    note.parent.mkdir()
    note.write_bytes(b"original")
    with pytest.raises(FileNotFoundError):
        restore_archived_item(tmp_path, _short_name(note))
    assert note.read_bytes() == b"original"


def test_literal_tilde_in_the_original_name_round_trips(tmp_path):
    old = tmp_path / "REAL~1" / "note~2.txt"
    old.parent.mkdir()
    old.write_bytes(b"original")
    rel = old.relative_to(tmp_path).as_posix()
    assert archive_stale_items(tmp_path, now=time.time() + 35 * 86400) == [rel]
    assert [entry["path"] for entry in list_archived_items(tmp_path)] == [rel]
    assert restore_archived_item(tmp_path, rel) == rel
    assert old.read_bytes() == b"original"


@pytest.mark.skipif(os.name != "nt", reason="Windows 8.3 aliases")
def test_caller_supplied_short_parent_is_not_a_redirect_within_the_project(tmp_path):
    parent = tmp_path / "Parent with spaces"
    parent.mkdir()
    work = tmp_path / _short_name(parent) / "project"
    work.mkdir()
    note = work / "draft.txt"
    note.write_bytes(b"old")
    assert archive_stale_items(work, now=time.time() + 35 * 86400) == ["draft.txt"]
    assert restore_archived_item(work, "draft.txt") == "draft.txt"
    assert note.read_bytes() == b"old"


@pytest.mark.parametrize("change", ["edited", "target_replaced", "source_replaced", "unlink_failed"])
def test_failed_link_move_removes_only_its_own_extra_link(tmp_path, monkeypatch, change):
    from types import SimpleNamespace
    from reverse_agent.platform_v1 import local_archive

    src, dst = tmp_path / "live", tmp_path / "stored"
    src.write_bytes(b"initial")
    observed = src.lstat()
    unlink = Path.unlink

    def link_then_change(left, right, **options):
        os.link(left, right, **options)
        assert left.samefile(right)
        if change == "edited":
            left.write_bytes(b"new live content")
        elif change == "target_replaced":
            right.rename(tmp_path / "other-link")
            right.write_bytes(b"separate writer")
        elif change == "source_replaced":
            left.rename(tmp_path / "moved")
            left.write_bytes(b"replacement")

    def unlink_or_raise(path, **options):
        if change == "unlink_failed" and path == src:
            raise PermissionError("cannot remove source")
        unlink(path, **options)

    with monkeypatch.context() as mp:
        # Exercise the link branch with actual filesystem operations even
        # when running on Windows. Never mutate the process-wide os.name.
        mp.setattr(local_archive, "os", SimpleNamespace(name="posix", link=link_then_change, path=os.path))
        mp.setattr(Path, "unlink", unlink_or_raise)
        with pytest.raises(OSError):
            local_archive._move_new(src, dst, observed)
    if change == "target_replaced":
        assert src.read_bytes() == b"initial" and dst.read_bytes() == b"separate writer"
    elif change == "source_replaced":
        assert src.read_bytes() == b"replacement" and dst.read_bytes() == b"initial"
    else:
        assert not dst.exists()
        content = b"new live content" if change == "edited" else b"initial"
        assert src.read_bytes() == content
        local_archive._move_new(src, dst, src.lstat())
        assert not src.exists() and dst.read_bytes() == content
