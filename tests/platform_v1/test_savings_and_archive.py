"""Tests for local 30-day archive, <=25-line secret-safe cheatsheets and zero-model repeated-action discovery."""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest

from reverse_agent.platform_v1.env_cheatsheet import MAX_LINES, contains_secret, read_cheatsheet, write_cheatsheet
from reverse_agent.platform_v1.local_archive import (
    archive_stale_items,
    is_archived_path,
    list_archived_items,
    restore_archived_item,
)
from reverse_agent.platform_v1.repeated_actions import discover_repeated_actions, is_dangerous_action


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


def test_cheatsheet_enforces_25_line_cap_and_blocks_secrets(tmp_path: Path) -> None:
    ok_content = "\n".join(f"line {i}" for i in range(1, MAX_LINES + 1))
    write_cheatsheet(tmp_path, "windows-local", ok_content)
    assert read_cheatsheet(tmp_path, "windows-local") == ok_content + "\n"

    too_long = "\n".join(f"line {i}" for i in range(1, MAX_LINES + 2))
    with pytest.raises(ValueError, match="cheatsheet_exceeds_25_lines"):
        write_cheatsheet(tmp_path, "windows-local", too_long)

    for secret in (
        "OPENAI_API_KEY=sk-proj1234567890abcdef",
        "GITHUB_TOKEN=ghp_1234567890abcdefghijklmnop",
        "Authorization: Bearer abcdefghijklmnop123",
        "AWS key AKIA1234567890ABCDEF",
        "DB_PASSWORD=supersecret",
        "TOKEN=my_plain_token",
        '"PASSWORD": "json-secret-value"',
        "-----BEGIN PRIVATE KEY-----",
    ):
        assert contains_secret(secret) is True
        with pytest.raises(ValueError, match="secret_content_blocked"):
            write_cheatsheet(tmp_path, "unsafe", secret)

    # Read path also blocks secrets if tampered externally.
    tampered = tmp_path / ".nerelan_cheatsheets" / "tampered.md"
    tampered.parent.mkdir(parents=True, exist_ok=True)
    tampered.write_text("token=ghp_1234567890abcdefghijklmnop\n", encoding="utf-8")
    with pytest.raises(ValueError, match="secret_content_blocked"):
        read_cheatsheet(tmp_path, "tampered")


def test_repeated_actions_prompts_only_safe_actions_at_least_3_times(tmp_path: Path) -> None:
    db = tmp_path / "tasks.sqlite3"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE tasks (title TEXT)")
    con.executemany(
        "INSERT INTO tasks (title) VALUES (?)",
        [
            ("运行本地单元测试 A",),
            ("Run pytest tests/a.py",),
            ("跑测试 verify fix",),
            ("本地格式核查 1",),
            ("本地格式核查 2",),
            ("rm -rf old_dir 跑测试",),
            ("删除临时文件并跑测试",),
            ("chmod 777 script.sh 跑测试",),
            ("curl https://example.com 跑测试",),
            ("覆盖原文件并格式核查",),
        ],
    )
    con.commit()
    con.close()

    assert is_dangerous_action("rm -rf temp") is True
    assert is_dangerous_action("curl https://example.com") is True
    assert is_dangerous_action("跑测试 verify fix") is False

    suggestions = discover_repeated_actions(db)
    assert len(suggestions) == 1
    item = suggestions[0]
    assert item["action_key"] == "unit_test_run"
    assert item["count"] == 3
    assert item["prompt"] == "你最近做了 3 次类似操作，以后常用吗？"
    assert item["options"] == ["以后常用", "这次就算了"]


def test_context_builder_skips_archived_paths(tmp_path: Path) -> None:
    from reverse_agent.platform_v1.context_builder import _validate_visible_paths

    (tmp_path / "live.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "archive" / "old").mkdir(parents=True)
    (tmp_path / "archive" / "old" / "stale.py").write_text("y = 2\n", encoding="utf-8")
    visible = _validate_visible_paths(["live.py", "archive/old/stale.py"], tmp_path.resolve())
    assert visible == ("live.py",)
