"""Codex native session persistence and resume on the keyless gateway (provider-free)."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1.codex_executor import (
    build_codex_argv, build_codex_resume_argv, codex_resume_plan, resume_note,
)
from reverse_agent.platform_v1.codex_protocol import CodexJsonl
from reverse_agent.platform_v1.task_runtime import ExecutorRuntimeError

GATEWAY = "http://127.0.0.1:3425/v1"
MODEL = "group/nerelan-glm-5-3"
THREAD = "01a22c0d-761c-7bd0-8a2e-a8063add66ba"


def test_gateway_and_login_sessions_persist_only_when_opted_in(tmp_path):
    gateway = build_codex_argv("codex", tmp_path, MODEL, "workspace-write", gateway_base=GATEWAY, persist=True)
    login = build_codex_argv("codex", tmp_path, "gpt-6.1-sol", "workspace-write", persist=True)
    assert "--ephemeral" not in gateway
    assert "--ephemeral" not in login  # Option A: opted-in login runs persist for task-isolated resume
    assert "--ephemeral" in build_codex_argv("codex", tmp_path, "gpt-6.1-sol", "workspace-write")
    assert "--ephemeral" in build_codex_argv("codex", tmp_path, MODEL, "workspace-write", gateway_base=GATEWAY)


def test_login_resume_argv_pins_model_sandbox_and_openai_provider():
    argv = build_codex_resume_argv("codex", "gpt-6.1-sol", "workspace-write", THREAD, gateway_base=None)
    assert argv[:3] == ["codex", "exec", "resume"]
    assert argv[argv.index("--model") + 1] == "gpt-6.1-sol"
    assert 'sandbox_mode="workspace-write"' in argv
    assert 'approval_policy="never"' in argv
    assert 'model_provider="openai"' in argv
    assert "--ignore-user-config" in argv and "--ephemeral" not in argv
    assert argv[-2:] == [THREAD, "-"]
    assert "--cd" not in argv


def test_resume_argv_pins_model_sandbox_and_provider():
    argv = build_codex_resume_argv("codex", MODEL, "workspace-write", THREAD, gateway_base=GATEWAY)
    assert argv[:3] == ["codex", "exec", "resume"]
    assert argv[argv.index("--model") + 1] == MODEL  # resume otherwise falls back to the default model
    assert 'sandbox_mode="workspace-write"' in argv
    assert 'approval_policy="never"' in argv
    assert ('windows.sandbox="elevated"' in argv) is (os.name == "nt")  # Windows-only override
    assert f'model_providers.nerelan_gateway.base_url="{GATEWAY}"' in argv
    assert "--ignore-user-config" in argv and "--ephemeral" not in argv
    assert argv[-2:] == [THREAD, "-"]
    assert "--cd" not in argv  # the process cwd is the new worktree


@pytest.mark.parametrize("thread", ["", "not-a-uuid", THREAD + " --dangerously-bypass-approvals-and-sandbox"])
def test_resume_argv_rejects_anything_but_a_session_uuid(thread):
    with pytest.raises(ExecutorRuntimeError):
        build_codex_resume_argv("codex", MODEL, "workspace-write", thread, gateway_base=GATEWAY)


class Store:
    def __init__(self, tasks, events):
        self.tasks, self.events = tasks, events

    def get_task(self, task_id):
        return self.tasks[task_id]

    def get_events(self, task_id):
        return self.events.get(task_id, [])


def event(kind, **metadata):
    return SimpleNamespace(type=kind, metadata=metadata, title="", description="")


def store_for(*, source_kind="codex", source_binding="gw", session=THREAD):
    tasks = {"new": SimpleNamespace(executor_kind="codex", binding_ref="gw"),
             "old": SimpleNamespace(executor_kind=source_kind, binding_ref=source_binding)}
    events = {"new": [event("VALIDATED", source_task_id="old")],
              "old": [event("WORKSPACE_READY", workspace="F:/ws/old"),
                      event("EXECUTOR_RUNNING", agent_session_id=session)]}
    return Store(tasks, events)


def codex_home(tmp_path, thread=THREAD):
    home = tmp_path / "codex-home"
    (home / "sessions" / "2026" / "11" / "30").mkdir(parents=True)
    (home / "sessions" / "2026" / "11" / "30" / f"rollout-2026-11-30T10-00-00-{thread}.jsonl").write_text("{}")
    return str(home)


def test_a_same_binding_retry_resumes_the_recorded_session(tmp_path):
    plan = codex_resume_plan(store_for(), "new", binding_ref="gw", codex_home=codex_home(tmp_path))
    assert plan == {"thread_id": THREAD, "source_task_id": "old", "previous_workspace": "F:/ws/old"}


@pytest.mark.parametrize("store, binding", [
    (store_for(source_binding="other"), "gw"),     # another model or gateway
    (store_for(source_kind="opencode"), "gw"),     # another agent
    (store_for(session="not-a-uuid"), "gw"),       # no usable session id
    (Store({"new": SimpleNamespace(executor_kind="codex", binding_ref="gw")}, {"new": []}), "gw"),  # not a retry
    (store_for(), ""),
])
def test_no_resume_without_matching_evidence(tmp_path, store, binding):
    assert codex_resume_plan(store, "new", binding_ref=binding, codex_home=codex_home(tmp_path)) is None


def test_no_resume_when_the_session_file_is_gone(tmp_path):
    home = codex_home(tmp_path, thread="01a22c0d-0000-7bd0-8a2e-a8063add66ba")
    assert codex_resume_plan(store_for(), "new", binding_ref="gw", codex_home=home) is None
    assert codex_resume_plan(store_for(), "new", binding_ref="gw", codex_home=None) is None


def test_unreadable_evidence_means_a_fresh_session(tmp_path):
    class Broken(Store):
        def get_task(self, task_id):
            raise RuntimeError("store down")
    broken = Broken({}, store_for().events)
    assert codex_resume_plan(broken, "new", binding_ref="gw", codex_home=codex_home(tmp_path)) is None


def test_resume_note_names_both_workspaces_and_the_real_tree_state(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "kept.py").write_text("x = 1\n")
    note = resume_note({"previous_workspace": "F:/ws/old"}, tmp_path)
    assert str(tmp_path) in note and "F:/ws/old" in note
    assert "kept.py" in note
    empty = tmp_path / "empty"
    empty.mkdir()
    subprocess.run(["git", "init", "-q", str(empty)], check=True)
    assert "must be redone" in resume_note({"previous_workspace": ""}, empty)


def test_the_session_id_is_announced_before_the_turn_ends():
    seen = []
    parser = CodexJsonl(lambda item: None)
    parser.on_session = seen.append
    parser.feed((json.dumps({"type": "thread.started", "thread_id": THREAD}) + "\n").encode())
    assert seen == [THREAD]  # a later timeout or kill still leaves a resumable id


def test_resume_skips_an_intervening_attempt_on_another_agent(tmp_path):
    # Production #1830: Codex, Codex, then Claude Code; a Codex retry continues the Codex session.
    store = store_for()
    store.tasks["mid"] = SimpleNamespace(executor_kind="claude_code", binding_ref="claude-gw")
    store.events["new"] = [event("VALIDATED", source_task_id="mid")]
    store.events["mid"] = [event("VALIDATED", source_task_id="old")]
    plan = codex_resume_plan(store, "new", binding_ref="gw", codex_home=codex_home(tmp_path))
    assert plan["source_task_id"] == "old"


def test_a_retry_cycle_ends_the_walk(tmp_path):
    store = store_for(source_binding="other")
    store.events["old"].append(event("VALIDATED", source_task_id="new"))
    assert codex_resume_plan(store, "new", binding_ref="gw", codex_home=codex_home(tmp_path)) is None


def test_a_session_of_another_repository_is_never_resumed(tmp_path):
    store = store_for()
    store.tasks["new"] = SimpleNamespace(executor_kind="codex", binding_ref="gw", repository="owner/a")
    store.tasks["old"] = SimpleNamespace(executor_kind="codex", binding_ref="gw", repository="owner/b")
    assert codex_resume_plan(store, "new", binding_ref="gw", codex_home=codex_home(tmp_path)) is None


def test_only_the_canonical_rollout_file_counts(tmp_path):
    home = tmp_path / "codex-home"
    (home / "sessions").mkdir(parents=True)
    (home / "sessions" / f"notes-{THREAD}.jsonl").write_text("{}")
    (home / "sessions" / f"rollout-2026-11-30T10-00-00-{THREAD}.jsonl").mkdir()  # a directory, not a file
    assert codex_resume_plan(store_for(), "new", binding_ref="gw", codex_home=str(home)) is None


def test_resumed_native_turn_sends_minimal_continuation_prompt(tmp_path, monkeypatch):
    from reverse_agent.platform_v1.codex_executor import CodexExecutor, CodexPreparedContext
    from reverse_agent.platform_v1.codex_protocol import CodexTurn

    home = codex_home(tmp_path)
    old_ws = tmp_path / "old-ws"
    new_ws = tmp_path / "task-new"
    old_ws.mkdir()
    new_ws.mkdir()
    tasks = {
        "task-new": SimpleNamespace(executor_kind="codex", binding_ref="gw", repository="o/r",
                                    title="Finish step 2 and step 3.", evidence_refs=()),
        "old": SimpleNamespace(executor_kind="codex", binding_ref="gw", repository="o/r",
                               title="Step 1", evidence_refs=()),
    }
    events = {
        "task-new": [event("VALIDATED", source_task_id="old")],
        "old": [event("WORKSPACE_READY", workspace=str(old_ws)),
                event("EXECUTOR_RUNNING", agent_session_id=THREAD)],
    }
    store = Store(tasks, events)
    executor = object.__new__(CodexExecutor)
    executor._model_id = "gpt-6.1-sol"
    executor._binding_resolution = None
    executor._parent_env = {"CODEX_HOME": home}
    seen_prompts = []

    monkeypatch.setattr(executor, "_verify_workspace", lambda *a: None)
    monkeypatch.setattr(executor, "_parser", lambda *a: SimpleNamespace(
        turn=CodexTurn(completed=True), finish=lambda: CodexTurn(completed=True)))
    monkeypatch.setattr(executor, "_stream", lambda prepared, prompt, parser: seen_prompts.append(prompt) or 0)
    prepared = CodexPreparedContext(worktree=new_ws, base_sha="a" * 40, execution_id="exec-task-new",
                                    cli_path="codex", executor_kind="codex")
    monkeypatch.setattr("reverse_agent.platform_v1.context_builder.executor_prompt_parts",
                        lambda *a, **kw: ("Finish step 2 and step 3.", "\nREBUILT_CONTEXT_SHOULD_NOT_APPEAR\n"))
    executor.execute_role_prepared(prepared, store, role_context=SimpleNamespace(role="executor", task_id="task-new", workspace=new_ws))
    assert len(seen_prompts) == 1
    sent = seen_prompts[0]
    assert sent.startswith(f"Workspace path is now {new_ws}.\nContinue and complete the remaining steps:\n")
    assert "Finish step 2 and step 3." in sent
    for unwanted in ("earlier edits are not present", "Nerelan resumed this session",
                     "Perform only this admitted task", "OUTPUT LANGUAGE:",
                     "REBUILT_CONTEXT_SHOULD_NOT_APPEAR"):
        assert unwanted not in sent

    # When a retry carries new ContractFixup/ReviewRepair feedback, keep it on resume.
    tasks["task-new"].evidence_refs = ({"category": "ReviewRepair", "detail": "Fix failing check"},)
    seen_prompts.clear()
    executor.execute_role_prepared(prepared, store, role_context=SimpleNamespace(role="executor", task_id="task-new", workspace=new_ws))
    assert len(seen_prompts) == 1
    repaired = seen_prompts[0]
    assert "REBUILT_CONTEXT_SHOULD_NOT_APPEAR" in repaired
    assert "Perform only this admitted task" not in repaired
    assert "OUTPUT LANGUAGE:" not in repaired


def test_the_decision_names_why_a_retry_starts_fresh(tmp_path):
    from reverse_agent.platform_v1.codex_executor import codex_resume_decision
    home = codex_home(tmp_path)
    first = Store({"new": SimpleNamespace(executor_kind="codex", binding_ref="gw")}, {"new": []})
    assert codex_resume_decision(first, "new", binding_ref="gw", codex_home=home) == {"reason": "first_attempt"}
    assert codex_resume_decision(store_for(source_binding="x"), "new", binding_ref="gw",
                                 codex_home=home) == {"reason": "no_same_binding_attempt"}
    assert codex_resume_decision(store_for(session="none"), "new", binding_ref="gw",
                                 codex_home=home)["reason"] == "no_session_id"
    other = codex_home(tmp_path / "other", thread="01a22c0d-0000-7bd0-8a2e-a8063add66ba")
    assert codex_resume_decision(store_for(), "new", binding_ref="gw",
                                 codex_home=other)["reason"] == "session_file_missing"
    assert codex_resume_decision(store_for(), "new", binding_ref="gw",
                                 codex_home=None) == {"reason": "no_persistent_codex_home"}


def test_resume_works_through_the_durable_fenced_facade(tmp_path):
    # Production 2026-11-30: the executor only sees _DurableFencedExecutorStore (get_task bound to its
    # own Task, no get_events); reading the chain through it failed as evidence_unreadable.
    from reverse_agent.platform_v1.durable_execution import _DurableFencedExecutorStore
    from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError
    store = TaskStore(str(tmp_path / "tasks.sqlite3"))
    old = store.create_task(title="attempt 1", repository="owner/repo", executor_kind="codex", binding_ref="gw")
    mid = store.create_task(title="attempt 2", repository="owner/repo", executor_kind="claude_code", binding_ref="c")
    new = store.create_task(title="attempt 3", repository="owner/repo", executor_kind="codex", binding_ref="gw")
    store.add_event(old.id, event_type="WORKSPACE_READY", title="ready", metadata={"workspace": "F:/ws/old"})
    store.add_event(old.id, event_type="EXECUTOR_RUNNING", title="Native session started",
                    metadata={"agent_session_id": THREAD})
    store.add_event(mid.id, event_type="VALIDATED", title="retry", metadata={"source_task_id": old.id})
    store.add_event(new.id, event_type="VALIDATED", title="retry", metadata={"source_task_id": mid.id})
    lease = store._acquire_durable_lease(task_id=new.id, execution_id=new.execution_id, lease_owner="w")
    facade = _DurableFencedExecutorStore(store, lease.run_id, new.id, lease.owner, lease.epoch)
    assert not hasattr(facade, "get_events")
    from reverse_agent.platform_v1.codex_executor import codex_resume_decision
    plan = codex_resume_decision(facade, new.id, binding_ref="gw", codex_home=codex_home(tmp_path))
    assert plan == {"thread_id": THREAD, "source_task_id": old.id, "previous_workspace": "F:/ws/old"}
    with pytest.raises(TaskStoreError, match="durable_resume_task_mismatch"):
        facade.resume_chain(old.id)  # bound to its own Task only
    store._conn.close()


def test_native_children_leave_no_test_caches_in_the_worktree(tmp_path):
    # #1830, 2026-11-30: a sandboxed pytest left .pytest_cache with an owner-only ACL the host
    # could not read; patch hygiene then failed a finished attempt as access_error.
    from reverse_agent.platform_v1.codex_executor import _task_temp_env
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    env = _task_temp_env(tmp_path, {"PATH": "/bin", "PYTEST_ADDOPTS": "--owner-value"})
    assert env["PYTEST_ADDOPTS"] == "-p no:cacheprovider"
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"


def test_claude_progress_notices_allow_a_long_turn():
    from reverse_agent.platform_v1.claude_protocol import ClaudeStreamJson
    assert ClaudeStreamJson()._progress_limit == 64 * 1024 * 1024  # an hour of GLM thinking notices passed 8 MB
