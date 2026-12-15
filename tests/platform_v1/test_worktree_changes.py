"""Git evidence shared by executors and task coordination, with no provider."""
import hashlib
import subprocess

from reverse_agent.platform_v1 import codex_executor, opencode_executor, task_execution, worktree_changes


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True)


def test_real_git_role_snapshot_and_final_delivery_keep_distinct_evidence(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _git(tmp_path, "config", "core.excludesFile", str(tmp_path / ".git" / "empty-excludes"))
    _git(tmp_path, "config", "user.name", "Fixture")
    _git(tmp_path, "config", "user.email", "fixture@example.invalid")
    (tmp_path / "tracked.txt").write_bytes(b"before\n")
    _git(tmp_path, "add", "--", "tracked.txt")
    _git(tmp_path, "commit", "-m", "fixture")

    (tmp_path / "tracked.txt").write_bytes(b"after\nsecond\n")
    (tmp_path / "new.txt").write_bytes(b"new\n")
    handoff = tmp_path / worktree_changes.HANDOFF_DIR
    handoff.mkdir()
    (handoff / "plan.md").write_bytes(b"runtime only\n")
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    (cache / "local.pyc").write_bytes(b"generated")

    raw = worktree_changes.collect_changed_files(tmp_path)
    assert {item["path"] for item in raw} == {
        "tracked.txt", "new.txt", "__pycache__/local.pyc",
        f"{worktree_changes.HANDOFF_DIR}/plan.md",
    }
    snapshot = worktree_changes.collect_product_diff(tmp_path)
    assert isinstance(snapshot, tuple)
    assert {item["path"] for item in snapshot} == {
        "tracked.txt", "new.txt", "__pycache__/local.pyc",
    }
    assert worktree_changes.collect_final_product_files(tmp_path) == [
        {
            "path": "tracked.txt",
            "status": "modified",
            "additions": 2,
            "deletions": 1,
            "diff_digest": "",
            "content_digest": hashlib.sha256(b"after\nsecond\n").hexdigest(),
        },
        {
            "path": "new.txt",
            "status": "added",
            "additions": 1,
            "deletions": 0,
            "diff_digest": "",
            "content_digest": hashlib.sha256(b"new\n").hexdigest(),
        },
    ]


def test_existing_and_direct_evidence_imports_share_the_same_implementation():
    assert opencode_executor._collect_changed_files is worktree_changes.collect_changed_files
    assert opencode_executor._collect_product_diff is worktree_changes.collect_product_diff
    assert opencode_executor._collect_final_product_files is worktree_changes.collect_final_product_files
    assert codex_executor._collect_final_product_files is worktree_changes.collect_final_product_files
    assert task_execution._collect_product_diff is worktree_changes.collect_product_diff
    assert task_execution._collect_final_product_files is worktree_changes.collect_final_product_files
