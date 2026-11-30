"""Gateway Claude Code gets its own Bash only under Codex's Windows sandbox (#299, provider-free)."""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1 import codex_executor
from reverse_agent.platform_v1.claude_executor import ClaudeCodeExecutor, build_claude_argv, codex_sandbox_prefix
from reverse_agent.platform_v1.task_runtime import ExecutorRuntimeError

MODEL = "group/nerelan-glm-5-3"


def tools(argv):
    return argv[argv.index("--tools") + 1].split(",")


def test_bash_is_added_only_for_a_writable_non_review_run():
    shell = build_claude_argv("claude", MODEL, "workspace-write", relay_mode=True, shell=True)
    assert "Bash" in tools(shell) and shell[shell.index("--allowedTools") + 1] == "Bash"
    assert "--restricted" in shell and "--strict-mcp-config" in shell  # settings files stay ignored
    for argv in (build_claude_argv("claude", MODEL, "workspace-write", relay_mode=True),
                 build_claude_argv("claude", MODEL, "read-only", relay_mode=True, shell=True),
                 build_claude_argv("claude", MODEL, "workspace-write", relay_mode=True, shell=True, review_only=True)):
        assert "Bash" not in tools(argv) and "--allowedTools" not in argv


def test_sandbox_prefix_confines_to_the_worktree_and_named_roots():
    prefix = codex_sandbox_prefix("codex", Path("F:/ws/t1"), [r"C:\Users\o\AppData\Local\Nerelan\claude-home"])
    assert prefix[:5] == ["codex", "sandbox", "-P", ":workspace", "-C"]
    assert 'windows.sandbox="elevated"' in prefix and prefix[-1] == "--"
    assert "sandbox_workspace_write.writable_roots=['C:/Users/o/AppData/Local/Nerelan/claude-home']" in prefix


@pytest.mark.parametrize("root", ["relative/dir", "C:/x'y", 'C:/x"y', "C:/x\ny", "\\\\server\\share"])
def test_sandbox_prefix_rejects_unsafe_roots(root):
    with pytest.raises(ExecutorRuntimeError, match="claude_code_sandbox_root_invalid"):
        codex_sandbox_prefix("codex", Path("F:/ws/t1"), [root])


def _resolution(base="http://127.0.0.1:3425", gateway=True):
    return SimpleNamespace(binding_ref="gw", connection_id="magpie", executor_id="claude_code",
                           provider_id="openai-compatible", model_id=MODEL, base_url=base, auth_method="none",
                           external_session_status="not_applicable", relay_required=False,
                           native_endpoint="/chat/completions", gateway_mode=gateway)


def executor(tmp_path, monkeypatch, *, codex="C:/bin/codex.exe", env=None, sandbox="workspace-write"):
    if codex is None:
        def missing(*args, **kwargs):
            raise ExecutorRuntimeError("codex_cli_missing")
        monkeypatch.setattr(codex_executor, "resolve_codex_cli", missing)
    else:
        monkeypatch.setattr(codex_executor, "resolve_codex_cli", lambda *a, **k: codex)
    parent = {"PATH": "/bin", "LOCALAPPDATA": str(tmp_path), "XDG_DATA_HOME": str(tmp_path), "HOME": str(tmp_path),
              "CODEX_HOME": str(tmp_path / "owner-codex"), **(env or {})}
    run = ClaudeCodeExecutor(binding_resolution=_resolution(), repo_dir=str(tmp_path), base_ref="0" * 40,
                             parent_env=parent, sandbox=sandbox)
    run._relay_env = run._gateway_env()
    return run


@pytest.mark.skipif(os.name != "nt", reason="codex sandbox is the Windows restricted-token sandbox")
def test_a_gateway_run_launches_claude_under_the_codex_sandbox(tmp_path, monkeypatch):
    run = executor(tmp_path, monkeypatch)
    argv = run._argv(SimpleNamespace(cli_path="claude", worktree=tmp_path / "ws"))
    assert argv[:2] == ["C:/bin/codex.exe", "sandbox"]
    claude = argv[argv.index("--") + 1:]
    assert claude[0] == "claude" and "Bash" in tools(claude)
    env = run._child_env()
    assert Path(env["CODEX_HOME"]).name == "codex-home" and env["CODEX_HOME"] != str(tmp_path / "owner-codex")
    assert Path(env["CLAUDE_CONFIG_DIR"]).name == "claude-home"


@pytest.mark.parametrize("case", ["no_codex", "switched_off", "review", "read_only"])
def test_without_the_sandbox_claude_keeps_the_restricted_tool_set(tmp_path, monkeypatch, case):
    run = executor(tmp_path, monkeypatch, codex=None if case == "no_codex" else "C:/bin/codex.exe",
                   env={"REVERSE_AGENT_CLAUDE_CODEX_SANDBOX": "0"} if case == "switched_off" else None,
                   sandbox="read-only" if case == "read_only" else "workspace-write")
    run._review_only = case == "review"
    argv = run._argv(SimpleNamespace(cli_path="claude", worktree=tmp_path / "ws"))
    assert argv[0] == "claude" and "Bash" not in tools(argv)
    assert "CODEX_HOME" not in run._child_env() or run._child_env()["CODEX_HOME"] == str(tmp_path / "owner-codex")


def test_other_platforms_keep_the_restricted_tool_set(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "name", "posix")
    run = executor(tmp_path, monkeypatch)
    assert run._codex_sandbox() is None


def test_a_login_run_never_gets_bash(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_executor, "resolve_codex_cli", lambda *a, **k: "C:/bin/codex.exe")
    run = ClaudeCodeExecutor(model_id="opus", repo_dir=str(tmp_path), base_ref="0" * 40, parent_env={"PATH": "/bin"})
    assert run._codex_sandbox() is None


# Claude Code native resume on the gateway (#1575 phase 2): same rules as Codex.
THREAD = "3e689436-66d3-4ace-a9c5-fb1e47c5c340"


def test_gateway_claude_sessions_persist_and_resume_by_id():
    fresh = build_claude_argv("claude", MODEL, "workspace-write", relay_mode=True, persist=True)
    assert "--no-session-persistence" not in fresh and "--resume" not in fresh
    resumed = build_claude_argv("claude", MODEL, "workspace-write", relay_mode=True, persist=True, resume=THREAD)
    assert resumed[resumed.index("--resume") + 1] == THREAD
    login = build_claude_argv("claude", "opus", "workspace-write")
    assert "--no-session-persistence" in login  # the Owner's own config dir never collects task sessions
    review = build_claude_argv("claude", MODEL, "read-only", relay_mode=True, persist=True, review_only=True)
    assert "--no-session-persistence" in review


@pytest.mark.parametrize("kwargs", [{"persist": False, "resume": THREAD},
                                    {"persist": True, "resume": "not-a-uuid"},
                                    {"persist": True, "resume": THREAD + " --dangerously-skip-permissions"}])
def test_claude_resume_needs_a_persistent_session_uuid(kwargs):
    with pytest.raises(ExecutorRuntimeError, match="claude_code_resume_session_invalid"):
        build_claude_argv("claude", MODEL, "workspace-write", relay_mode=True, **kwargs)


def test_claude_announces_its_session_at_init():
    import json
    from reverse_agent.platform_v1.claude_protocol import ClaudeStreamJson
    seen = []
    parser = ClaudeStreamJson(lambda item: None)
    parser.on_session = seen.append
    parser.feed((json.dumps({"type": "system", "subtype": "init", "session_id": THREAD}) + "\n").encode())
    assert seen == [THREAD]


def test_claude_resume_decision_uses_its_per_project_transcripts(tmp_path):
    from reverse_agent.platform_v1.codex_executor import codex_resume_decision
    from test_codex_native_resume import Store, event
    home = tmp_path / "claude-home"
    (home / "projects" / "F--ws-old").mkdir(parents=True)
    (home / "projects" / "F--ws-old" / f"{THREAD}.jsonl").write_text("{}")
    store = Store({"new": SimpleNamespace(executor_kind="claude_code", binding_ref="gw"),
                   "old": SimpleNamespace(executor_kind="claude_code", binding_ref="gw")},
                  {"new": [event("VALIDATED", source_task_id="old")],
                   "old": [event("EXECUTOR_RUNNING", agent_session_id=THREAD)]})
    plan = codex_resume_decision(store, "new", binding_ref="gw", codex_home=str(home), executor_kind="claude_code")
    assert plan["thread_id"] == THREAD and plan["source_task_id"] == "old"
    # A Codex attempt on the chain is never resumed as a Claude session, and vice versa.
    assert codex_resume_decision(store, "new", binding_ref="gw", codex_home=str(home),
                                 executor_kind="codex")["reason"] == "no_same_binding_attempt"


def test_a_gateway_claude_retry_passes_resume_but_a_review_never_does(tmp_path, monkeypatch):
    run = executor(tmp_path, monkeypatch, codex=None)
    run._resume_thread = THREAD
    argv = run._argv(SimpleNamespace(cli_path="claude", worktree=tmp_path / "ws"))
    assert argv[argv.index("--resume") + 1] == THREAD
    run._review_only = True
    assert "--resume" not in run._argv(SimpleNamespace(cli_path="claude", worktree=tmp_path / "ws"))
