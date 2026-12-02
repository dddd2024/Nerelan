"""Post-executor LF restoration for native executors (#1830).

Real local Git repositories and real child processes only; no model or
provider calls.
"""

import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1.codex_executor import CodexExecutor
from reverse_agent.platform_v1.opencode_executor import (
    OpenCodeExecutor,
    OwnedCliProcessResult,
    PreparedWorkspaceContext,
    RoleContext,
)
import reverse_agent.platform_v1.opencode_executor as opencode_executor
from reverse_agent.platform_v1.run_store import TaskStore


def git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, text=True, capture_output=True, check=True
    ).stdout


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    git(repo, "config", "core.autocrlf", "false")
    (repo / "lf.txt").write_bytes(b"alpha\nbeta\n")
    (repo / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
    (repo / "binary.dat").write_bytes(b"\x00\x01PK\x00\r\n")
    git(repo, "add", "lf.txt", "crlf.txt", "binary.dat")
    git(repo, "commit", "-m", "eol fixture")
    return repo, git(repo, "rev-parse", "HEAD").strip()


EVENTS = [
    {"type": "thread.started", "thread_id": "fixture-thread"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "fixture result"}},
    {"type": "turn.completed"},
]
SUCCESS_SCRIPT = (
    "import sys,json;sys.stdin.read();print("
    + repr("\n".join(json.dumps(event) for event in EVENTS))
    + ")"
)
CRLF_REWRITE_SCRIPT = (
    "from pathlib import Path\n"
    "Path('lf.txt').write_bytes(b'alpha\\r\\nBETA\\r\\n')\n"
    "Path('crlf.txt').write_bytes(b'one\\r\\ntwo\\r\\nthree\\r\\n')\n"
    "Path('new.txt').write_bytes(b'new\\r\\nfile\\r\\n')\n"
    "Path('binary.dat').write_bytes(b'\\x00\\x01PK\\x00\\r\\nmore')\n"
)
LF_ONLY_SCRIPT = (
    "from pathlib import Path\n"
    "Path('lf.txt').write_bytes(b'alpha\\nBETA\\n')\n"
)


def codex_executor(repo, base, script, *, timeout=10):
    def factory(argv, **kwargs):
        assert kwargs["shell"] is False
        return subprocess.Popen([sys.executable, "-u", "-c", script], **kwargs)

    return CodexExecutor(
        model_id="gpt-5.4",
        repo_dir=str(repo),
        base_ref=base,
        codex_exe=sys.executable,
        timeout=timeout,
        process_factory=factory,
        readiness_probe=lambda _: "managed_login_ready",
        parent_env={"PATH": str(Path(sys.executable).parent)},
    )


def test_codex_crlf_rewrite_is_restored_before_validation(tmp_path, repository):
    repo, base = repository
    executor = codex_executor(repo, base, CRLF_REWRITE_SCRIPT + SUCCESS_SCRIPT)
    seen = []
    store = SimpleNamespace(get_task=lambda _: SimpleNamespace(title="Fixture instruction"))
    result = executor.execute(
        "eol-task",
        store,
        workspace_root=str(tmp_path / "workspaces"),
        event_callback=lambda _, event: seen.append(event),
    )
    workspace = Path(result.workspace)
    assert result.success is True
    assert result.validation_exit_code == 0
    assert (workspace / "lf.txt").read_bytes() == b"alpha\nBETA\n"
    numstat = git(workspace, "diff", "--numstat", "--no-renames", base, "--", "lf.txt")
    assert numstat.split("\t")[:2] == ["1", "1"]
    assert (workspace / "crlf.txt").read_bytes() == b"one\r\ntwo\r\nthree\r\n"
    assert (workspace / "new.txt").read_bytes() == b"new\r\nfile\r\n"
    assert (workspace / "binary.dat").read_bytes() == b"\x00\x01PK\x00\r\nmore"
    events = [event for event in seen if event["type"] == "LINE_ENDINGS_NORMALIZED"]
    assert len(events) == 1
    assert events[0]["metadata"]["normalized_files"] == ["lf.txt"]
    assert events[0]["metadata"]["role"] == "executor"
    lf_changed = [f for f in result.changed_files if f["path"] == "lf.txt"]
    assert lf_changed and lf_changed[0]["additions"] == 1 and lf_changed[0]["deletions"] == 1


def test_codex_lf_only_edit_records_no_normalization_event(tmp_path, repository):
    repo, base = repository
    executor = codex_executor(repo, base, LF_ONLY_SCRIPT + SUCCESS_SCRIPT)
    seen = []
    store = SimpleNamespace(get_task=lambda _: SimpleNamespace(title="Fixture instruction"))
    result = executor.execute(
        "eol-noop",
        store,
        workspace_root=str(tmp_path / "workspaces"),
        event_callback=lambda _, event: seen.append(event),
    )
    assert result.success is True
    assert (Path(result.workspace) / "lf.txt").read_bytes() == b"alpha\nBETA\n"
    assert not [event for event in seen if event["type"] == "LINE_ENDINGS_NORMALIZED"]


def test_opencode_local_executor_restores_lf_before_validation(tmp_path, repository, monkeypatch):
    repo, base = repository
    (repo / "lf.txt").write_bytes(b"alpha\r\nBETA\r\n")
    store = TaskStore(":memory:")
    task = store.create_task(title="Fixture", executor_kind="opencode", model_profile_ref="m")
    executor = OpenCodeExecutor(
        model_id="sensetime/sensenova-6.7-flash-lite",
        opencode_exe="/fake/opencode",
        parent_env={"PATH": "C:\\safe-bin"},
    )

    def fake_owned(argv, *, cwd, env, timeout):
        assert Path(cwd).resolve() == repo.resolve()
        return OwnedCliProcessResult(
            returncode=0, stdout="", stderr="", timed_out=False, cleanup_confirmed=True
        )

    monkeypatch.setattr(opencode_executor, "_run_owned_cli_process", fake_owned)
    prepared = PreparedWorkspaceContext(repo, base, f"exec-{task.id}", "/fake/opencode", False, None)
    seen = []
    result = executor.execute_role_prepared(
        prepared,
        store,
        role_context=RoleContext("executor", task.id, repo),
        event_callback=lambda _, event: seen.append(event),
    )
    assert result.success is True
    assert result.validation_exit_code == 0
    assert (repo / "lf.txt").read_bytes() == b"alpha\nBETA\n"
    assert [f["path"] for f in result.changed_files] == ["lf.txt"]
    assert result.changed_files[0]["additions"] == 1
    assert result.changed_files[0]["deletions"] == 1
    events = [event for event in seen if event["type"] == "LINE_ENDINGS_NORMALIZED"]
    assert len(events) == 1
    assert events[0]["metadata"]["normalized_files"] == ["lf.txt"]


def test_opencode_server_validation_normalizes_before_collecting_changes(tmp_path, repository):
    repo, base = repository
    (repo / "lf.txt").write_bytes(b"alpha\r\nBETA\r\n")
    executor = OpenCodeExecutor(model_id="sensetime/sensenova-6.7-flash-lite")
    seen = []
    result = executor._validate_server_success(
        task_id="server-eol",
        worktree=repo,
        execution_id="exec-server-eol",
        role="executor",
        event_callback=lambda _, event: seen.append(event),
        base_sha=base,
    )
    assert result.success is True
    assert (repo / "lf.txt").read_bytes() == b"alpha\nBETA\n"
    assert [f["path"] for f in result.changed_files] == ["lf.txt"]
    assert result.changed_files[0]["additions"] == 1
    assert result.changed_files[0]["deletions"] == 1
    events = [event for event in seen if event["type"] == "LINE_ENDINGS_NORMALIZED"]
    assert len(events) == 1
    assert events[0]["metadata"]["normalized_files"] == ["lf.txt"]
