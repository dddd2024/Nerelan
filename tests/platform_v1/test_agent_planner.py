"""Planner agent: decomposition into role-tagged tasks (zero model calls)."""
from contextlib import closing
import json
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

import pytest

from reverse_agent.platform_v1.agent_planner import (
    AgentPlanner, PlannerOutput, build_planner_prompt, extract_plan, run_planner_cli,
)
from reverse_agent.platform_v1.claude_executor import ClaudeCodeExecutor
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.goal_service import GoalService
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError

PLAN = {"tasks": [
    {"id": "T001", "title": "Design", "instruction": "Design the change", "agent_role": "complex"},
    {"id": "T002", "title": "Implement", "instruction": "Implement it", "agent_role": "coder", "dependencies": ["T001"]},
    {"id": "T003", "title": "Docs", "instruction": "Update docs", "agent_role": "simple", "dependencies": ["T002"]},
], "acceptance_criteria": ["Feature works", "Docs updated"]}


def test_prompt_names_roles_and_demands_json():
    prompt = build_planner_prompt(objective="Add a status page", repository="dddd2024/Nerelan")
    assert "structured ModelReview verdict through the host and creates no repository files" in prompt
    assert "declare the reviewer in dependencies and set artifact_input" in prompt
    assert "either the reviewer output or the reviewed implementation" in prompt
    assert "Include the selected artifact producer in dependencies as well" in prompt
    for token in ("Add a status page", "dddd2024/Nerelan", "simple", "complex", '"tasks"', "difficulty"):
        assert token in prompt


@pytest.mark.parametrize("text", [
    json.dumps(PLAN),
    "Here is the plan:\n```json\n" + json.dumps(PLAN) + "\n```",
    "Plan follows " + json.dumps(PLAN) + " end.",
])
def test_extract_plan_accepts_plain_fenced_and_embedded_json(text):
    plan = extract_plan(text)
    assert [task["agent_role"] for task in plan["tasks"]] == ["complex", "coder", "simple"]
    assert plan["acceptance_criteria"] == ["Feature works", "Docs updated"]


@pytest.mark.parametrize("text", [
    # JSON followed by prose whose braces would defeat the first-'{'..last-'}' slice.
    json.dumps(PLAN) + "\nThat covers {scope} and {more}.",
    # JSON preceded by prose containing braces.
    "Here is my {reasoning}:\n" + json.dumps(PLAN),
])
def test_extract_plan_tolerates_prose_with_braces(text):
    plan = extract_plan(text)
    assert [task["agent_role"] for task in plan["tasks"]] == ["complex", "coder", "simple"]
    assert plan["acceptance_criteria"] == ["Feature works", "Docs updated"]


def test_extract_plan_accepts_fenced_block_with_backticks_in_instruction():
    raw = {"tasks": [{"id": "T001", "title": "Wrap code", "agent_role": "coder",
                      "instruction": "Wrap the snippet in ```python\nx = 1\n``` blocks."}],
           "acceptance_criteria": ["Code wrapped"]}
    text = "```json\n" + json.dumps(raw) + "\n```"
    plan = extract_plan(text)
    assert plan["tasks"][0]["instruction"] == "Wrap the snippet in ```python\nx = 1\n``` blocks."
    assert plan["tasks"][0]["agent_role"] == "coder"


def test_extract_plan_strips_fields_a_planner_may_not_request():
    raw = {"tasks": [{"id": "T001", "title": "x", "instruction": "y", "capability": "validate_task",
                      "validation_command_id": "git_diff_check", "artifact_input": {"plan_task_id": "T0"}}]}
    assert extract_plan(json.dumps(raw))["tasks"] == [
        {"id": "T001", "title": "x", "instruction": "y", "artifact_input": {"plan_task_id": "T0"},
         "difficulty": 3, "kind": "code", "context_need": 0, "needs": ()}]


def test_reviewer_tasks_validate_without_changing_their_input():
    raw = {"tasks": [
        {"id": "T001", "title": "fix", "instruction": "fix", "agent_role": "coder"},
        {"id": "T002", "title": "review", "instruction": "review", "agent_role": "reviewer",
         "capability": "execute_task", "dependencies": ["T001"], "artifact_input": {"plan_task_id": "T001"}}]}
    first, review = extract_plan(json.dumps(raw))["tasks"]
    assert "capability" not in first  # GoalService defaults it to execute_task
    assert review["capability"] == "validate_task"  # derived from the role, never taken from the planner


@pytest.mark.parametrize("text,error", [
    ("", "agent_plan_empty"),
    ("no json here", "agent_plan_not_json"),
    ('{"tasks": []}', "agent_plan_tasks_required"),
    (json.dumps({"tasks": [{"id": f"T{i:03d}", "title": "t", "instruction": "i"} for i in range(1, 14)]}),
     "agent_plan_too_many_tasks"),
])
def test_extract_plan_rejects_bad_output(text, error):
    with pytest.raises(TaskStoreError, match=error):
        extract_plan(text)


def _goals(db_path=":memory:"):
    store = TaskStore(db_path)
    control = PlatformControlStore(store)
    goals = GoalService(store=store, control_store=control)
    goal = goals.create({"objective": "Add a status page", "repository": "dddd2024/Nerelan",
                         "idempotency_key": "plan-goal-1", "executor_kind": "opencode",
                         "orchestration_mode": "agent_team", "binding_ref": ""})
    return goals, goal


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                          text=True).stdout.strip()


def _planner(tmp_path, goals, runner, roster=("claude_code", "claude-opus")):
    repo = tmp_path / "source"
    if not repo.exists():
        repo.mkdir()
        _git(repo, "init")
        (repo / ".gitignore").write_text(".nt/\n", encoding="utf-8")
        (repo / "tracked.txt").write_text("base", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "commit", "-m", "fixture")
    calls = []

    def run(**kwargs):
        calls.append(kwargs)
        return runner(**kwargs)
    return AgentPlanner(goal_service=goals, roster_resolver=lambda role: roster,
                        binding_model=lambda ref: {"claude-opus": "opus", "cheap": "glm-5.2"}[ref],
                        repo_dir_for=lambda repository: str(repo), runner=run,
                        workspace_root=tmp_path / "workspaces"), calls


def test_maintenance_admission_released_after_worker_start_failure(tmp_path, monkeypatch):
    import threading

    goals, goal = _goals(str(tmp_path / "tasks.sqlite3"))
    with closing(goals.store._conn):
        planner, calls = _planner(tmp_path, goals, lambda **_: json.dumps(PLAN))
        start = threading.Thread.start

        def fail_launch(thread):
            if thread.name.startswith("agent-plan-"):
                raise RuntimeError("worker_start_failed")
            start(thread)

        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, "start", fail_launch)
            with pytest.raises(RuntimeError, match="worker_start_failed"):
                planner.start(goal.id, expected_revision=1)
        assert not calls and not goals.control_store.list_goal_planning_usage(goal.id)
        assert goals.control_store.planning_dispatch_status()["inflight_planner_count"] == 0
        assert planner.start(goal.id, expected_revision=1, background=False)["status"] == "PLANNED"
        assert len(calls) == 1


def test_planner_job_saves_role_tagged_plan_without_launching(tmp_path):
    goals, goal = _goals()
    planner, calls = _planner(tmp_path, goals, lambda **_: json.dumps(PLAN))
    status = planner.start(goal.id, expected_revision=1, background=False)
    assert status["status"] == "PLANNED" and status["planner"] == {"executor_kind": "claude_code", "binding_ref": "claude-opus"}
    assert calls[0]["executor_kind"] == "claude_code" and calls[0]["model_id"] == "opus"
    assert Path(calls[0]["repo_dir"]).parent == tmp_path / "workspaces" / "planner"
    assert not Path(calls[0]["repo_dir"]).exists()
    assert "Add a status page" in calls[0]["prompt"]
    saved = goals.control_store.get_goal(goal.id)
    assert saved.status == "PLANNED"
    assert [task.get("agent_role") for task in saved.tasks] == ["complex", "coder", "simple"]
    assert goals.control_store.list_goal_tasks(goal.id) == () or len(goals.control_store.list_goal_tasks(goal.id)) == 0


@pytest.mark.parametrize("cutoff", ["runner_return", "plan_commit"])
def test_planner_cutoff_keeps_usage_without_publishing_the_plan(tmp_path, monkeypatch, cutoff):
    path = str(tmp_path / "tasks.sqlite3")
    goals, goal = _goals(path)
    authorized = True

    def run(**_):
        nonlocal authorized
        if cutoff == "runner_return":
            authorized = False
        usage = {"input_tokens": 7, "output_tokens": 3} if cutoff == "runner_return" else None
        return PlannerOutput(json.dumps(PLAN), usage)

    with closing(goals.store._conn), closing(TaskStore(path)._conn) as observer:
        if cutoff == "plan_commit":
            save = goals.control_store.save_goal_plan

            def revoke_after_write(*args, **kwargs):
                nonlocal authorized
                result = save(*args, **kwargs)
                assert result.status == "PLANNED"
                committed = observer.execute(
                    "SELECT status FROM platform_goals WHERE id = ?", (goal.id,),
                ).fetchone()[0]
                assert committed == "DRAFT"
                authorized = False
                return result

            monkeypatch.setattr(goals.control_store, "save_goal_plan", revoke_after_write)
        planner, calls = _planner(tmp_path, goals, run)
        status = planner.start(goal.id, expected_revision=1, background=False, can_dispatch=lambda: authorized)
        assert (status["status"], status["error"]) == ("FAILED", "research_campaign_dispatch_closed")
        stored = goals.control_store.get_goal(goal.id)
        assert stored.status == "DRAFT" and not stored.artifact_digest and not stored.tasks
        with pytest.raises(TaskStoreError, match="research_campaign_dispatch_closed"):
            planner.start(goal.id, expected_revision=1, background=False, can_dispatch=lambda: authorized)
        assert len(calls) == 1
        usage, = goals.control_store.list_goal_planning_usage(goal.id)
        assert usage["status"] == "FAILED" and usage["cost_micro_units"] is None
        if cutoff == "runner_return":
            assert (usage["usage_status"], usage["input_units"], usage["output_units"]) == ("observed_tokens", 7, 3)
        else:
            assert (usage["usage_status"], usage["input_units"], usage["output_units"]) == ("unknown", None, None)


@pytest.mark.parametrize("guarded", [True, False])
def test_only_unguarded_goal_plan_can_use_a_caller_transaction(tmp_path, guarded):
    path = str(tmp_path / "tasks.sqlite3")
    goals, goal = _goals(path)
    conn = goals.store._conn
    with closing(conn), closing(TaskStore(path)._conn) as observer:
        def visible_status():
            return observer.execute("SELECT status FROM platform_goals WHERE id = ?", (goal.id,)).fetchone()[0]

        conn.execute("BEGIN IMMEDIATE")
        try:
            if guarded:
                with pytest.raises(TaskStoreError, match="guarded_planning_transaction_nested"):
                    goals.plan(goal.id, expected_revision=1, tasks=PLAN["tasks"], can_dispatch=lambda: True)
            else:
                goals.plan(goal.id, expected_revision=1, tasks=PLAN["tasks"])
            assert visible_status() == "DRAFT"
            conn.execute("COMMIT")
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        assert visible_status() == ("DRAFT" if guarded else "PLANNED")


def test_guarded_foreground_planner_leaves_caller_transaction_intact(tmp_path):
    path = str(tmp_path / "tasks.sqlite3")
    goals, goal = _goals(path)
    planner, calls = _planner(tmp_path, goals, lambda **_: json.dumps(PLAN))
    conn = goals.store._conn
    with closing(conn), closing(TaskStore(path)._conn) as observer:
        conn.execute("BEGIN IMMEDIATE")
        try:
            caller_task = goals.store.create_task(title="Caller's pending write")
            rejected = ""
            try:
                planner.start(goal.id, expected_revision=1, background=False, can_dispatch=lambda: True)
            except TaskStoreError as exc:
                rejected = str(exc)
            assert conn.in_transaction
            assert not observer.execute("SELECT id FROM tasks WHERE id = ?", (caller_task.id,)).fetchone()
            assert rejected == "guarded_planning_transaction_nested"
            assert not calls
            assert not goals.control_store.list_goal_planning_usage(goal.id)
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        assert observer.execute("SELECT status FROM platform_goals WHERE id = ?", (goal.id,)).fetchone()[0] == "DRAFT"
        assert not observer.execute("SELECT id FROM tasks WHERE id = ?", (caller_task.id,)).fetchone()


def test_planner_failures_are_finite_and_leave_the_goal_unplanned(tmp_path):
    goals, goal = _goals()
    planner, _ = _planner(tmp_path, goals, lambda **_: "I could not decide")
    assert planner.start(goal.id, expected_revision=1, background=False)["error"] == "agent_plan_not_json"
    assert goals.control_store.get_goal(goal.id).status == "DRAFT"
    bad_role = {"tasks": [{"id": "T001", "title": "x", "instruction": "y", "agent_role": "wizard"}]}
    planner, _ = _planner(tmp_path, goals, lambda **_: json.dumps(bad_role))
    assert planner.start(goal.id, expected_revision=1, background=False)["error"] == "unsupported_agent_role:wizard"


def test_planner_requires_native_planner_and_current_revision(tmp_path):
    goals, goal = _goals()
    planner, _ = _planner(tmp_path, goals, lambda **_: json.dumps(PLAN), roster=("opencode", "cheap"))
    assert planner.start(goal.id, expected_revision=1, background=False)["status"] == "PLANNED"
    goals2, goal2 = _goals()
    planner, _ = _planner(tmp_path, goals2, lambda **_: json.dumps(PLAN), roster=("custom", "cheap"))
    with pytest.raises(TaskStoreError, match="agent_planner_requires_native_executor"):
        planner.start(goal2.id, expected_revision=1, background=False)
    planner, _ = _planner(tmp_path, goals2, lambda **_: json.dumps(PLAN))
    with pytest.raises(TaskStoreError, match="goal_revision_mismatch"):
        planner.start(goal2.id, expected_revision=2, background=False)


def test_read_only_cli_run_parses_claude_stream(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    events = [{"type": "system", "subtype": "init", "session_id": "plan-session"},
              {"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(PLAN)}]
    script = "import sys,json;sys.stdin.read();print(" + repr("\n".join(json.dumps(e) for e in events)) + ")"
    seen = {}

    def factory(**kwargs):
        def process(argv, **popen):
            seen["argv"], seen["cwd"] = argv, popen["cwd"]
            return subprocess.Popen([sys.executable, "-u", "-c", script], **popen)
        return ClaudeCodeExecutor(claude_exe=sys.executable, process_factory=process,
                                  readiness_probe=lambda _: "managed_login_ready",
                                  parent_env={"PATH": str(Path(sys.executable).parent)}, **kwargs)

    output = run_planner_cli(executor_kind="claude_code", model_id="opus", repo_dir=str(repo),
                             prompt="plan it", executor_factory=factory)
    assert extract_plan(output.text)["tasks"][0]["agent_role"] == "complex"
    assert output.usage is None  # no usage in this stream: reported as unknown, never zero
    tools = seen["argv"][seen["argv"].index("--tools") + 1]
    assert tools == "Read,Glob,Grep" and Path(seen["cwd"]).resolve() == repo.resolve()


def test_agent_plan_http_routes(tmp_path):
    import threading
    from http.server import ThreadingHTTPServer
    from urllib.request import Request, urlopen
    from _local_client_fixture import client_headers, client_session
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    from reverse_agent.platform_v1.task_service import _handler_factory

    goals, goal = _goals()
    planner, _ = _planner(tmp_path, goals, lambda **_: json.dumps(PLAN))
    handler = _handler_factory(goals.store, ExecutorRouter(), allowed_origin="http://localhost:5173",
                               execution_authority_sha="fixture-authority", planning_sha="fixture-plan",
                               control_store=goals.control_store, goal_service=goals, agent_planner=planner,
                               local_client_session=client_session())
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        def call(method, path, payload=None):
            req = Request(base + path, method=method, data=None if payload is None else json.dumps(payload).encode(),
                          headers=client_headers({"Content-Type": "application/json"}))
            with urlopen(req, timeout=10) as response:
                return response.status, json.load(response)
        assert call("GET", f"/api/goals/{goal.id}/agent-plan") == (200, {"goal_id": goal.id, "status": "NONE", "error": ""})
        status, started = call("POST", f"/api/goals/{goal.id}/agent-plan", {"expected_revision": 1})
        assert status == 202 and started["status"] in {"RUNNING", "PLANNED"}
        for _ in range(50):
            _, current = call("GET", f"/api/goals/{goal.id}/agent-plan")
            if current["status"] != "RUNNING":
                break
            threading.Event().wait(0.05)
        assert current["status"] == "PLANNED"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_planner_never_overwrites_a_plan_saved_while_it_ran(tmp_path):
    goals, goal = _goals()

    def owner_saves_first(**_):
        goals.plan(goal.id, expected_revision=1, tasks=[{"id": "T001", "title": "Owner", "instruction": "Owner plan"}])
        return json.dumps(PLAN)
    planner, _ = _planner(tmp_path, goals, owner_saves_first)
    status = planner.start(goal.id, expected_revision=1, background=False)
    assert status["status"] == "FAILED" and status["error"] == "goal_changed_during_planning"
    assert [task["title"] for task in goals.control_store.get_goal(goal.id).tasks] == ["Owner"]


def test_planner_only_runs_for_agent_team_goals(tmp_path):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    goals = GoalService(store=store, control_store=control)
    goal = goals.create({"objective": "Fixture goal", "repository": "dddd2024/Nerelan", "idempotency_key": "plan-fixture",
                         "executor_kind": "deterministic_fixture", "orchestration_mode": "single"})
    planner, calls = _planner(tmp_path, goals, lambda **_: json.dumps(PLAN))
    with pytest.raises(TaskStoreError, match="agent_planner_requires_agent_team_goal"):
        planner.start(goal.id, expected_revision=1, background=False)
    assert calls == []


def test_planned_chain_hands_artifacts_to_dependent_tasks(tmp_path):
    checks = [{"profile_id": "python_pytest", "working_directory": "."}]
    chain = {"tasks": [
        {"id": "T001", "title": "Implement", "instruction": "Implement it", "agent_role": "coder", "validation_checks": checks},
        {"id": "T002", "title": "Docs", "instruction": "Document the change", "agent_role": "simple",
         "dependencies": ["T001"], "artifact_input": {"plan_task_id": "T001"}, "validation_checks": checks},
    ], "acceptance_criteria": ["Works and is documented"]}
    goals, goal = _goals()
    planner, _ = _planner(tmp_path, goals, lambda **_: json.dumps(chain))
    status = planner.start(goal.id, expected_revision=1, background=False)
    assert status["status"] == "PLANNED" and status["usage_status"] == "unknown"
    saved = goals.control_store.get_goal(goal.id).tasks
    assert saved[1]["artifact_input"] == {"plan_task_id": "T001"} and saved[0]["validation_checks"]


def test_planned_artifact_without_checks_is_rejected_by_plan_validation(tmp_path):
    bad = {"tasks": [
        {"id": "T001", "title": "Implement", "instruction": "Implement it"},
        {"id": "T002", "title": "Docs", "instruction": "Docs", "dependencies": ["T001"],
         "artifact_input": {"plan_task_id": "T001"}},
    ]}
    goals, goal = _goals()
    planner, _ = _planner(tmp_path, goals, lambda **_: json.dumps(bad))
    status = planner.start(goal.id, expected_revision=1, background=False)
    assert status["status"] == "FAILED" and status["error"].startswith("artifact_input_requires_functional_checks")


def test_prompt_explains_artifact_handoff_and_check_catalog():
    prompt = build_planner_prompt(objective="x", repository="o/r")
    assert "artifact_input" in prompt and "python_pytest" in prompt and "npm_test" in prompt
    assert "targets" in prompt and "within 600 seconds" in prompt  # fast, focused checks


def test_consecutive_runs_use_fresh_real_scratch_and_preserve_source(tmp_path):
    from reverse_agent.platform_v1 import codex_executor, agent_planner
    goals, goal = _goals()
    seen = []

    def detached_runner(**kwargs):
        workspace = Path(kwargs["repo_dir"])
        assert subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=workspace,
                              capture_output=True).returncode == 1
        environment = codex_executor._task_temp_env(workspace, {})
        assert Path(environment["TMP"]).parent == workspace
        assert Path(environment["TMP"]).name.startswith(".nt-")
        seen.append(workspace)
        return agent_planner.PlannerOutput(json.dumps(PLAN), {"input_tokens": 7})

    planner, _ = _planner(tmp_path, goals, detached_runner)
    source = tmp_path / "source"
    (source / "tracked.txt").write_text("owner edits", encoding="utf-8")
    (source / "untracked.txt").write_text("owner work", encoding="utf-8")
    before = _git(source, "status", "--porcelain", "--ignored")
    for _ in range(2):
        status = planner.start(goal.id, expected_revision=1, background=False)
        assert status["status"] == "PLANNED"
        assert status["token_usage"] == {"input_tokens": 7}
    assert len(set(seen)) == 2 and all(not path.exists() for path in seen)
    assert not list(source.glob(".nt*"))
    assert _git(source, "status", "--porcelain", "--ignored") == before
    assert (source / "tracked.txt").read_text() == "owner edits"
    assert (source / "untracked.txt").read_text() == "owner work"
    assert len(_git(source, "worktree", "list", "--porcelain").split("worktree ")) == 2


@pytest.mark.parametrize("explicit", [False, True])
def test_base_is_captured_before_background_dispatch(tmp_path, monkeypatch, explicit):
    from reverse_agent.platform_v1 import agent_planner
    goals, goal = _goals()
    observed = []
    planner, _ = _planner(tmp_path, goals, lambda **kw: (
        observed.append(_git(Path(kw["repo_dir"]), "rev-parse", "HEAD")) or json.dumps(PLAN)))
    source = tmp_path / "source"
    first = _git(source, "rev-parse", "HEAD")

    def advance():
        (source / "tracked.txt").write_text("next", encoding="utf-8")
        _git(source, "add", "tracked.txt")
        _git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "commit", "-m", "next")

    if explicit:
        advance()
    pending = []

    class DeferredThread:
        def __init__(self, *, target, **_):
            pending.append(target)
        def start(self):
            pass

    from types import SimpleNamespace
    monkeypatch.setattr(agent_planner, "threading", SimpleNamespace(Thread=DeferredThread))
    kwargs = {"base_commit": first} if explicit else {}
    assert planner.start(goal.id, expected_revision=1, **kwargs)["status"] == "RUNNING"
    if not explicit:
        advance()
    pending.pop()()
    assert planner.status(goal.id)["status"] == "PLANNED"
    assert observed == [first]
    assert _git(source, "rev-parse", "HEAD") != first


@pytest.mark.parametrize("failure,code", [
    ("parse", "agent_plan_not_json"),
    ("unexpected", "agent_planner_error:ValueError"),
    ("native_task_temp_unavailable:C:/private/output", "agent_planner_error:native_task_temp_unavailable"),
    ("codex_cli_missing:raw output", "agent_planner_error:codex_cli_missing"),
    ("planner_git_failed:private output", "agent_planner_error:planner_git_failed"),
    ("arbitrary_private_message", "agent_planner_error:ExecutorRuntimeError"),
])
def test_failure_cleanup_and_safe_runtime_codes(tmp_path, failure, code):
    from reverse_agent.platform_v1 import codex_executor, task_runtime
    goals, goal = _goals()
    seen = []

    def runner(**kw):
        workspace = Path(kw["repo_dir"])
        seen.append(workspace)
        codex_executor._task_temp_env(workspace, {})
        if failure == "parse":
            return "not json"
        if failure == "unexpected":
            raise ValueError("private output")
        raise task_runtime.ExecutorRuntimeError(failure)

    planner, _ = _planner(tmp_path, goals, runner)
    status = planner.start(goal.id, expected_revision=1, background=False)
    assert status["status"] == "FAILED" and status["error"] == code
    assert len(seen) == 1 and not seen[0].exists()
    assert not list((tmp_path / "source").glob(".nt*"))
    assert goals.control_store.get_goal(goal.id).status == "DRAFT"
    if failure != "parse":
        assert "raw_excerpt" not in status


_GIT_PHASES = {
    ("rev-parse", "--verify"): "resolve-base",
    ("worktree", "add"): "worktree-add",
    ("rev-parse", "HEAD"): "verify-head",
    ("worktree", "remove"): "worktree-remove",
    ("worktree", "prune"): "worktree-prune",
}
_GIT_EVIDENCE_ITEMS = 8
_GIT_EVIDENCE_TEXT = 200
_GIT_ABSOLUTE_PATH = re.compile(r"(?<![\w.~-])(?:[A-Za-z]:)?[\\/](?:[^\s'\"\\/:]+[\\/])*([^\s'\"\\/:]*)")


def _sanitize_git_text(text, private=()):
    """Bounded diagnostic text: secrets redacted, absolute paths reduced to a basename."""
    from reverse_agent.platform_v1.opencode_executor import redact_secrets
    text = redact_secrets(str(text)[:4 * _GIT_EVIDENCE_TEXT])
    for value in private:
        if value:
            text = text.replace(str(value), "<private>")
    text = _GIT_ABSOLUTE_PATH.sub(lambda m: "<path>/" + m.group(1)[:40], text)
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    return " ".join(text.split())[:_GIT_EVIDENCE_TEXT]


def _git_phase(argv):
    from reverse_agent.platform_v1 import repository_preparation
    prefix = tuple(repository_preparation._PLANNER_GIT)
    args = tuple(argv[len(prefix):]) if tuple(argv[:len(prefix)]) == prefix else ()
    return _GIT_PHASES.get(args[:2], "other")


class _GitFailureEvidence:
    """Records only failing native Git facts; forwards every call unchanged."""

    def __init__(self, private=()):
        self.private = tuple(private)
        self.items = []
        self.dropped = 0
        self._lock = threading.Lock()
        self._start = time.monotonic()

    def _record(self, argv, returncode, stderr, exc):
        try:
            item = {"phase": _git_phase(argv), "thread": threading.current_thread().name[:20],
                    "ms": int((time.monotonic() - self._start) * 1000)}
            if returncode is not None:
                item["returncode"] = int(returncode)
                item["stderr"] = _sanitize_git_text(stderr or "", self.private)
            if exc is not None:
                item["exception"] = type(exc).__name__
                if exc.__cause__ is not None:
                    item["cause"] = type(exc.__cause__).__name__
                    item["cause_text"] = _sanitize_git_text(exc.__cause__, self.private)
            with self._lock:
                if len(self.items) < _GIT_EVIDENCE_ITEMS:
                    self.items.append(item)
                else:
                    self.dropped += 1
        except Exception:  # evidence capture must never alter the run
            pass

    def wrap(self, original):
        def run_git(argv, *args, **kwargs):
            try:
                result = original(argv, *args, **kwargs)
            except BaseException as exc:
                self._record(argv, None, None, exc)
                raise
            if getattr(result, "returncode", 0):
                self._record(argv, result.returncode, getattr(result, "stderr", ""), None)
            return result
        return run_git

    def report(self):
        with self._lock:
            return "native git failures: " + json.dumps(
                {"items": list(self.items), "dropped": self.dropped}, sort_keys=True)


def test_git_failure_evidence_is_redacted_and_bounded(tmp_path):
    evidence = _GitFailureEvidence(private=(tmp_path,))
    secret = "token=abcdefgh12345678"
    noisy = (f"fatal: Unable to create '{tmp_path / 'source' / '.git' / 'index.lock'}': File exists. "
             f"{secret}\x00\x1b[31m " + "x" * 5000)

    def original(argv, **_):
        return subprocess.CompletedProcess(argv, 128, "", noisy)

    run_git = evidence.wrap(original)
    from reverse_agent.platform_v1 import repository_preparation
    argv = [*repository_preparation._PLANNER_GIT, "worktree", "add", "--detach", str(tmp_path / "w"), "abc"]
    for _ in range(_GIT_EVIDENCE_ITEMS + 3):
        assert run_git(argv, cwd=tmp_path, timeout=1).returncode == 128  # result forwarded untouched
    ok = subprocess.CompletedProcess(argv, 0, "", "progress")
    assert evidence.wrap(lambda *_a, **_k: ok)(argv) is ok
    assert len(evidence.items) == _GIT_EVIDENCE_ITEMS and evidence.dropped == 3
    item = evidence.items[0]
    assert item["phase"] == "worktree-add" and item["returncode"] == 128
    assert len(item["stderr"]) <= _GIT_EVIDENCE_TEXT
    assert "abcdefgh12345678" not in item["stderr"] and str(tmp_path) not in evidence.report()
    assert "\x00" not in item["stderr"] and "\x1b" not in item["stderr"]
    assert "index.lock" in item["stderr"]

    boom = OSError("cannot spawn")
    err = repository_preparation.ExecutorRuntimeError("repository_preparation_failed")
    err.__cause__ = boom

    def raising(*_a, **_k):
        raise err

    unknown = _GitFailureEvidence()
    with pytest.raises(type(err)) as raised:
        unknown.wrap(raising)(["git", "secret-subcommand", "private"])
    assert raised.value is err
    assert unknown.items[0]["phase"] == "other" and unknown.items[0]["cause"] == "OSError"
    assert "secret-subcommand" not in unknown.report()


@pytest.mark.parametrize("iteration", range(10))
def test_concurrent_goals_have_distinct_workspaces(tmp_path, monkeypatch, iteration):
    from reverse_agent.platform_v1 import codex_executor, repository_preparation
    evidence = _GitFailureEvidence(private=(tmp_path,))
    monkeypatch.setattr(repository_preparation, "_run_git", evidence.wrap(repository_preparation._run_git))
    goals, goal = _goals()
    other = goals.create({"objective": "Other", "repository": goal.repository,
                          "idempotency_key": "other", "executor_kind": "opencode",
                          "orchestration_mode": "agent_team", "binding_ref": ""})
    barrier = threading.Barrier(3)
    release = threading.Event()
    seen = []

    def runner(**kw):
        workspace = Path(kw["repo_dir"])
        codex_executor._task_temp_env(workspace, {})
        seen.append(workspace)
        barrier.wait(timeout=10)
        assert release.wait(timeout=10)
        return json.dumps(PLAN)

    planner, _ = _planner(tmp_path, goals, runner)
    workers = [threading.Thread(target=lambda g=g: planner.start(g.id, expected_revision=1, background=False))
               for g in (goal, other)]
    for worker in workers:
        worker.start()
    try:
        try:
            barrier.wait(timeout=10)
        except threading.BrokenBarrierError:
            pytest.fail(repr([planner.status(g.id) for g in (goal, other)]) + "; " + evidence.report())
        assert len(set(seen)) == 2 and all(path.exists() for path in seen), evidence.report()
    finally:
        release.set()
        for worker in workers:
            worker.join(timeout=15)
    assert all(not worker.is_alive() for worker in workers), evidence.report()
    assert all(planner.status(g.id)["status"] == "PLANNED" for g in (goal, other)), evidence.report()
    assert all(not path.exists() for path in seen), evidence.report()


def test_planner_start_recovers_crashed_workspace(tmp_path):
    goals, goal = _goals()
    planner, _ = _planner(tmp_path, goals, lambda **_: json.dumps(PLAN))
    source = tmp_path / "source"
    root = tmp_path / "workspaces"
    script = (
        "import os,sys; from reverse_agent.platform_v1.repository_preparation import planner_worktree; "
        "ctx=planner_worktree(sys.argv[1],sys.argv[2],'crashed',1); "
        "path,_=ctx.__enter__(); print(path,flush=True); os._exit(0)"
    )
    crashed = Path(subprocess.run([sys.executable, "-c", script, str(source), str(root)],
                                  capture_output=True, text=True, check=True).stdout.strip())
    assert crashed.exists()
    assert planner.start(goal.id, expected_revision=1, background=False)["status"] == "PLANNED"
    assert not crashed.exists()


@pytest.mark.parametrize("base", ["-invalid", "missing-reference", ""])
def test_base_capture_failure_is_safe_and_does_not_invoke_runner(tmp_path, base):
    goals, goal = _goals()
    planner, calls = _planner(tmp_path, goals, lambda **_: pytest.fail("runner must not start"))
    status = planner.start(goal.id, expected_revision=1, background=False, base_commit=base)
    assert status["status"] == "FAILED"
    assert status["error"] in {"agent_planner_error:planner_base_invalid", "agent_planner_error:planner_git_failed"}
    assert not calls
    assert not list((tmp_path / "source").glob(".nt*"))


@pytest.mark.parametrize("args", [(), (object(),), ("private/path",), ("codex_cli_missing raw output",)])
def test_runtime_error_without_known_code_uses_class_name(tmp_path, args):
    from reverse_agent.platform_v1 import task_runtime
    goals, goal = _goals()

    def fail(**_):
        raise task_runtime.ExecutorRuntimeError(*args)

    planner, _ = _planner(tmp_path, goals, fail)
    status = planner.start(goal.id, expected_revision=1, background=False)
    assert status["error"] == "agent_planner_error:ExecutorRuntimeError"
    assert "raw_excerpt" not in status


@pytest.mark.parametrize("persistent", [False, True])
def test_planner_path_retry_keeps_canonical_path_guard(tmp_path, monkeypatch, persistent):
    from reverse_agent.platform_v1 import repository_preparation, task_runtime
    original = repository_preparation.Path.resolve
    calls = []

    def resolve(path, *args, **kwargs):
        if path == tmp_path:
            calls.append(path)
            if persistent or len(calls) == 1:
                return tmp_path / "different"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(repository_preparation.Path, "resolve", resolve)
    if persistent:
        with pytest.raises(task_runtime.ExecutorRuntimeError, match="planner_path_invalid"):
            repository_preparation._planner_path(tmp_path)
    else:
        assert repository_preparation._planner_path(tmp_path) == tmp_path
    assert len(calls) == 2


def test_planner_prompt_sizes_work_for_a_wide_model_pool():
    # #1313: difficulty 4-5 tasks have almost no qualifying models and stall on quota holds.
    from reverse_agent.platform_v1.agent_planner import build_planner_prompt
    prompt = build_planner_prompt(objective="Build a feature", repository="owner/repo")
    assert "most tasks are difficulty 3 or lower" in prompt
    assert "use 5 only for one irreducible core step" in prompt
    assert "split the work rather than lowering a rating" in prompt


def test_read_only_opencode_planner_run_uses_devnull_and_parses_json_plan(tmp_path, monkeypatch):
    from reverse_agent.platform_v1 import opencode_executor as oe
    from reverse_agent.platform_v1.opencode_executor import OpenCodeExecutor

    repo = tmp_path / "repo"
    repo.mkdir()
    events = [
        {"type": "text", "part": {"type": "text", "text": json.dumps(PLAN)}},
        {"type": "step-finish", "id": "sf-1", "tokens": {"input": 120, "output": 45, "reasoning": 0, "cache": {"read": 0, "write": 0}}, "cost": 0.0},
    ]
    script = (
        "import sys; stdin_data = sys.stdin.read(); "
        "assert stdin_data == '', f'expected DEVNULL EOF, got {stdin_data!r}'; "
        "print(" + repr("\n".join(json.dumps(e) for e in events)) + ")"
    )
    seen = {}
    orig_owned = oe._run_owned_cli_process

    def fake_owned(argv, *, cwd, env, timeout=300, stall_seconds="env"):
        seen["argv"] = argv
        seen["cwd"] = cwd
        seen["env"] = env
        return orig_owned([sys.executable, "-u", "-c", script], cwd=cwd, env=env, timeout=15.0)

    monkeypatch.setattr(oe, "_run_owned_cli_process", fake_owned)

    def factory(**kwargs):
        return OpenCodeExecutor(
            opencode_exe=sys.executable,
            parent_env={"PATH": str(Path(sys.executable).parent)},
            **kwargs,
        )

    output = run_planner_cli(
        executor_kind="opencode",
        model_id="copilot/gpt-4.1",
        repo_dir=str(repo),
        prompt="plan it safely",
        executor_factory=factory,
    )
    assert extract_plan(output.text)["tasks"][0]["agent_role"] == "complex"
    assert output.usage == {"input_tokens": 120, "output_tokens": 45}
    cfg = json.loads(seen["env"]["OPENCODE_CONFIG_CONTENT"])
    assert cfg["permission"]["bash"] == {"*": "deny"}
    assert cfg["permission"]["edit"]["*"] == "deny"
    assert Path(seen["cwd"]).resolve() == repo.resolve()


@pytest.mark.parametrize("raw_error,expected_code,expected_transient", [
    ("opencode_cli_not_found", "agent_planner_error:opencode_cli_not_found", False),
    ("model_control_unavailable", "agent_planner_error:model_control_unavailable", True),
    ("opencode_execution_timeout", "agent_planner_error:opencode_execution_timeout", True),
    ("binding_disabled", "agent_planner_error:binding_disabled", False),
])
def test_planner_surfaces_expanded_runtime_codes_and_transient_flag(tmp_path, raw_error, expected_code, expected_transient):
    from reverse_agent.platform_v1 import task_runtime
    goals, goal = _goals()

    def fail(**_):
        raise task_runtime.ExecutorRuntimeError(raw_error)

    planner, _ = _planner(tmp_path, goals, fail)
    status = planner.start(goal.id, expected_revision=1, background=False)
    assert status["status"] == "FAILED"
    assert status["error"] == expected_code
    assert bool(status.get("transient")) is expected_transient


def test_planner_prompt_guards_allowed_paths_against_missing_checks():
    prompt = build_planner_prompt(objective="Scope task", repository="owner/repo")
    assert "Only add allowed_paths to a task with capability \"execute_task\" and non-empty validation_checks" in prompt
    assert "omit allowed_paths from any task without validation_checks" in prompt
    assert "Run existing validation targets outside the approved write paths without editing them" in prompt
    assert "Identify which targets inside allowed_paths may be edited or created" in prompt


def test_repository_preparation_run_git_closes_stdin_with_devnull(tmp_path, monkeypatch):
    from reverse_agent.platform_v1 import repository_preparation as rp

    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(rp.subprocess, "run", fake_run)
    res = rp._run_git(["git", "status"], cwd=tmp_path, timeout=10)
    assert res.stdout == "ok\n"
    assert seen["kwargs"]["stdin"] is subprocess.DEVNULL


def test_deterministic_fast_path_plans_scoped_r1_without_runner_and_reports_confirmed_zero(tmp_path):
    from dataclasses import replace
    from reverse_agent.platform_v1.agent_planner import build_fast_path_plan

    goals, goal = _goals()
    planner, calls = _planner(tmp_path, goals, lambda **_: pytest.fail("fast path must not invoke LLM runner"))
    spec = {
        "difficulty": 2,
        "allowed_paths": ["reverse_agent/platform_v1/foo.py", "tests/platform_v1/test_foo.py"],
        "validation_checks": [{"profile_id": "python_pytest", "working_directory": "."}],
    }
    direct = build_fast_path_plan(goal, fast_path_spec=spec)
    assert direct is not None and direct["plan_source"] == "fast_path_deterministic"
    assert [t["id"] for t in direct["tasks"]] == ["T001", "T002"]
    assert direct["tasks"][1]["kind"] == "review" and direct["tasks"][1]["dependencies"] == ["T001"]
    assert direct["tasks"][0]["difficulty"] == 2
    assert direct["tasks"][1]["difficulty"] == 4
    stronger_review = replace(goal, tasks=({"kind": "review", "difficulty": 5},))
    assert build_fast_path_plan(stronger_review, fast_path_spec=spec)["tasks"][1]["difficulty"] == 5

    status = planner.start(goal.id, expected_revision=1, background=False, fast_path_spec=spec)
    assert status["status"] == "PLANNED"
    assert status["planner"] == {"executor_kind": "host_fast_path", "binding_ref": "deterministic"}
    assert status["usage_status"] == "confirmed_zero"
    assert status["token_usage"] == {"input_tokens": 0, "output_tokens": 0}
    assert goals.control_store.get_goal(goal.id).tasks[1]["difficulty"] == 4
    assert not calls
    persisted = goals.control_store.list_goal_planning_usage(goal.id)
    assert len(persisted) == 1
    assert persisted[0]["usage_status"] == "confirmed_zero"
    assert persisted[0]["input_units"] == 0 and persisted[0]["cost_micro_units"] == 0

    # Ineligible (R2 path, tricky dot normalization, or high difficulty) falls back cleanly to None.
    for blocked in ("AGENTS.md", "..AGENTS.md", "..docs/agents/x.md", "..requirements.txt", "/AGENTS.md", "."):
        assert build_fast_path_plan(goal, fast_path_spec={**spec, "allowed_paths": [blocked]}) is None
    assert build_fast_path_plan(goal, fast_path_spec={**spec, "difficulty": 4}) is None


def test_fast_path_cannot_overwrite_first_plan_saved_at_the_same_revision(tmp_path, monkeypatch):
    from reverse_agent.platform_v1.agent_planner import build_fast_path_plan

    goals, goal = _goals()
    planner, _ = _planner(tmp_path, goals, lambda **_: pytest.fail("fast path must not invoke LLM runner"))
    scope = {"difficulty": 3, "allowed_paths": ["tests/test_x.py"],
             "validation_checks": [{"profile_id": "python_pytest", "working_directory": "."}]}
    draft_plan = build_fast_path_plan(goal, fast_path_spec=scope)
    implement, review = draft_plan["tasks"]
    save = goals.plan

    def save_with_interleaving(goal_id, **kwargs):
        first = save(goal_id, expected_revision=1, tasks=[implement, {**review, "difficulty": 5}])
        assert first.goal.revision == 1 and first.goal.tasks[1]["difficulty"] == 5
        return save(goal_id, **kwargs)

    monkeypatch.setattr(goals, "plan", save_with_interleaving)
    with pytest.raises(TaskStoreError, match="goal_changed_during_planning"):
        planner.start(goal.id, expected_revision=1, background=False, fast_path_spec=scope)
    assert goals.control_store.get_goal(goal.id).tasks[1]["difficulty"] == 5


def test_auto_fast_path_plans_scoped_draft_r1_goal_and_skips_ineligible(tmp_path, monkeypatch):
    goals, _ = _goals()
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "remote", "add", "origin", "https://github.com/dddd2024/Nerelan.git")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "init")
    monkeypatch.delenv("REVERSE_AGENT_PROJECT_REGISTRY", raising=False)
    monkeypatch.setenv("REVERSE_AGENT_REPO_DIR", str(repo))

    calls = []
    planner = AgentPlanner(
        goal_service=goals,
        roster_resolver=lambda role: ("opencode", "cheap"),
        binding_model=lambda ref: "local/cheap",
        repo_dir_for=lambda repository: str(repo),
        runner=lambda **kw: calls.append(kw) or json.dumps(PLAN),
        workspace_root=tmp_path / "workspaces",
    )

    scoped = goals.create({
        "title": "Fix app value",
        "objective": "Only touch `app.py` and `tests/test_app.py`.\nVerify with `tests/test_app.py`.",
        "repository": "dddd2024/Nerelan",
        "idempotency_key": "auto-fast-1",
        "orchestration_mode": "agent_team",
    })
    status = planner.start(scoped.id, expected_revision=1, background=False)
    assert status["status"] == "PLANNED"
    assert status["planner"] == {"executor_kind": "host_fast_path", "binding_ref": "deterministic"}
    assert status["usage_status"] == "confirmed_zero"
    assert calls == []
    saved = goals.control_store.get_goal(scoped.id)
    assert [t["id"] for t in saved.tasks] == ["T001", "T002"]
    assert saved.tasks[0]["allowed_paths"] == ["app.py", "tests/test_app.py"]

    # Re-planning an already PLANNED goal does not re-trigger auto fast-path.
    status_replan = planner.start(scoped.id, expected_revision=1, background=False)
    assert status_replan["status"] == "PLANNED"
    assert len(calls) == 1

    # Opt-out fast_path_spec={} invokes the model planner.
    opt_out = goals.create({
        "title": "Fix app opt out",
        "objective": "Only touch `app.py`.\nVerify with `tests/test_app.py`.",
        "repository": "dddd2024/Nerelan",
        "idempotency_key": "auto-fast-optout",
        "orchestration_mode": "agent_team",
    })
    planner.start(opt_out.id, expected_revision=1, background=False, fast_path_spec={})
    assert len(calls) == 2

    # Unscoped, R2-sensitive, and research goals never use auto fast-path.
    r2_goal = goals.create({
        "title": "Edit AGENTS",
        "objective": "Only touch `AGENTS.md`.\nVerify with `tests/test_app.py`.",
        "repository": "dddd2024/Nerelan",
        "idempotency_key": "auto-fast-r2",
        "orchestration_mode": "agent_team",
    })
    planner.start(r2_goal.id, expected_revision=1, background=False)
    assert len(calls) == 3

    research_goal = goals.create({
        "title": "Research goal",
        "objective": "Only touch `app.py`.\nVerify with `tests/test_app.py`.",
        "repository": "dddd2024/Nerelan",
        "idempotency_key": "auto-fast-research",
        "orchestration_mode": "agent_team",
    })
    goals.store._conn.execute(
        "INSERT INTO platform_research_goal_sources (goal_id, campaign_id, round_number, repository, base_commit) "
        "VALUES (?, 'camp', 1, 'dddd2024/Nerelan', ?)",
        (research_goal.id, _git(repo, "rev-parse", "HEAD")),
    )
    goals.store._conn.commit()
    planner.start(research_goal.id, expected_revision=1, background=False)
    assert len(calls) == 4

    # Frontend npm test without frontend/package.json does not use auto fast-path.
    npm_missing = goals.create({
        "title": "Fix frontend view",
        "objective": "Only touch `frontend/src/App.tsx`.\nRun `npm test`.",
        "repository": "dddd2024/Nerelan",
        "idempotency_key": "auto-fast-npm-missing",
        "orchestration_mode": "agent_team",
    })
    (repo / "frontend" / "src").mkdir(parents=True)
    (repo / "frontend" / "src" / "App.tsx").write_text("export const App = 1;\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "frontend-no-pkg")
    planner.start(npm_missing.id, expected_revision=1, background=False)
    assert len(calls) == 5


def test_agent_plan_http_route_triggers_auto_fast_path_for_scoped_draft(tmp_path):
    import threading
    from http.server import ThreadingHTTPServer
    from urllib.request import Request, urlopen
    from _local_client_fixture import client_headers, client_session
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    from reverse_agent.platform_v1.task_service import _handler_factory

    goals, _ = _goals()
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "remote", "add", "origin", "https://github.com/dddd2024/Nerelan.git")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "init")

    calls = []
    planner = AgentPlanner(
        goal_service=goals,
        roster_resolver=lambda role: ("opencode", "cheap"),
        binding_model=lambda ref: "local/cheap",
        repo_dir_for=lambda repository: str(repo),
        runner=lambda **kw: calls.append(kw) or json.dumps(PLAN),
        workspace_root=tmp_path / "workspaces",
    )
    goal = goals.create({
        "title": "Scoped HTTP goal",
        "objective": "Only touch `app.py`.\nVerify with `tests/test_app.py`.",
        "repository": "dddd2024/Nerelan",
        "idempotency_key": "http-auto-fast",
        "orchestration_mode": "agent_team",
    })
    handler = _handler_factory(
        goals.store, ExecutorRouter(), allowed_origin="http://localhost:5173",
        execution_authority_sha="fixture-authority", planning_sha="fixture-plan",
        control_store=goals.control_store, goal_service=goals, agent_planner=planner,
        local_client_session=client_session(),
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        req = Request(
            f"{base}/api/goals/{goal.id}/agent-plan",
            method="POST",
            data=json.dumps({"expected_revision": 1}).encode(),
            headers=client_headers({"Content-Type": "application/json"}),
        )
        with urlopen(req, timeout=10) as response:
            assert response.status == 202
            body = json.load(response)
        assert body["status"] == "PLANNED"
        assert body["planner"] == {"executor_kind": "host_fast_path", "binding_ref": "deterministic"}
        assert calls == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_native_planner_gateway_bindings_and_structured_output_flags(tmp_path):
    from types import SimpleNamespace
    from reverse_agent.platform_v1.codex_executor import CodexExecutor
    from reverse_agent.platform_v1.claude_executor import ClaudeCodeExecutor
    from reverse_agent.platform_v1.agent_planner import planner_output_json_schema

    schema = planner_output_json_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"tasks", "acceptance_criteria"}
    assert schema["properties"]["tasks"]["items"]["additionalProperties"] is False

    repo = tmp_path / "repo"
    repo.mkdir()

    # 1. Gateway Codex planner accepts namespaced model_id and omits --output-schema.
    gw_codex_res = SimpleNamespace(
        binding_ref="magpie-codex", connection_id="c1", executor_id="codex",
        provider_id="openai-compatible", model_id="group/nerelan-kimi-k3",
        base_url="http://127.0.0.1:3425/v1", auth_method="none",
        relay_required=False, external_session_status="not_required", gateway_mode=True,
    )
    seen_codex_gw = []
    codex_events = [
        {"type": "thread.started", "thread_id": "t-gw"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(PLAN)}},
        {"type": "turn.completed"},
    ]
    codex_script = "import sys,json;sys.stdin.read();print(" + repr("\n".join(json.dumps(e) for e in codex_events)) + ")"
    out_gw = run_planner_cli(
        executor_kind="codex", model_id="group/nerelan-kimi-k3", repo_dir=str(repo), prompt="plan",
        binding_resolution=gw_codex_res,
        executor_factory=lambda **kw: CodexExecutor(
            codex_exe=sys.executable, readiness_probe=lambda _: "managed_login_ready",
            process_factory=lambda argv, **popen: (
                seen_codex_gw.append(argv) or subprocess.Popen([sys.executable, "-u", "-c", codex_script], **popen)
            ),
            **kw,
        ),
    )
    assert extract_plan(out_gw.text)["tasks"][0]["id"] == "T001"
    assert "--output-schema" not in seen_codex_gw[0]

    # 2. Official Codex planner passes --output-schema <temp_file> and deletes it after completion.
    off_codex_res = SimpleNamespace(
        binding_ref="chatgpt-codex", connection_id="c2", executor_id="codex",
        provider_id="codex", model_id="gpt-6.1-sol",
        base_url="", auth_method="external_cli_session",
        relay_required=False, external_session_status="available", gateway_mode=False,
    )
    seen_codex_off = []
    out_off = run_planner_cli(
        executor_kind="codex", model_id="gpt-6.1-sol", repo_dir=str(repo), prompt="plan",
        binding_resolution=off_codex_res,
        executor_factory=lambda **kw: CodexExecutor(
            codex_exe=sys.executable, readiness_probe=lambda _: "managed_login_ready",
            process_factory=lambda argv, **popen: (
                seen_codex_off.append(argv) or subprocess.Popen([sys.executable, "-u", "-c", codex_script], **popen)
            ),
            **kw,
        ),
    )
    assert extract_plan(out_off.text)["tasks"][0]["id"] == "T001"
    assert "--output-schema" in seen_codex_off[0]
    schema_path = seen_codex_off[0][seen_codex_off[0].index("--output-schema") + 1]
    assert not Path(schema_path).exists()

    # 3. Gateway Claude planner accepts namespaced model_id and omits --json-schema.
    gw_claude_res = SimpleNamespace(
        binding_ref="magpie-claude", connection_id="c3", executor_id="claude_code",
        provider_id="anthropic-compatible", model_id="group/nerelan-kimi-k3",
        base_url="http://127.0.0.1:3425/anthropic", auth_method="none",
        relay_required=False, external_session_status="not_required", gateway_mode=True,
    )
    seen_claude_gw = []
    claude_events = [
        {"type": "system", "subtype": "init", "session_id": "c-gw"},
        {"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(PLAN)},
    ]
    claude_script = "import sys,json;sys.stdin.read();print(" + repr("\n".join(json.dumps(e) for e in claude_events)) + ")"
    out_cl_gw = run_planner_cli(
        executor_kind="claude_code", model_id="group/nerelan-kimi-k3", repo_dir=str(repo), prompt="plan",
        binding_resolution=gw_claude_res,
        executor_factory=lambda **kw: ClaudeCodeExecutor(
            claude_exe=sys.executable, readiness_probe=lambda _: "managed_login_ready",
            process_factory=lambda argv, **popen: (
                seen_claude_gw.append(argv) or subprocess.Popen([sys.executable, "-u", "-c", claude_script], **popen)
            ),
            **kw,
        ),
    )
    assert extract_plan(out_cl_gw.text)["tasks"][0]["id"] == "T001"
    assert "--json-schema" not in seen_claude_gw[0]

    # 4. Official Claude planner passes --json-schema and parses structured_output.
    seen_claude_off = []
    claude_struct_events = [
        {"type": "system", "subtype": "init", "session_id": "c-off"},
        {"type": "result", "subtype": "success", "is_error": False, "result": "", "structured_output": PLAN},
    ]
    claude_struct_script = "import sys,json;sys.stdin.read();print(" + repr("\n".join(json.dumps(e) for e in claude_struct_events)) + ")"
    out_cl_off = run_planner_cli(
        executor_kind="claude_code", model_id="opus", repo_dir=str(repo), prompt="plan",
        executor_factory=lambda **kw: ClaudeCodeExecutor(
            claude_exe=sys.executable, readiness_probe=lambda _: "managed_login_ready",
            process_factory=lambda argv, **popen: (
                seen_claude_off.append(argv) or subprocess.Popen([sys.executable, "-u", "-c", claude_struct_script], **popen)
            ),
            **kw,
        ),
    )
    assert extract_plan(out_cl_off.text)["tasks"][0]["id"] == "T001"
    assert "--json-schema" in seen_claude_off[0]


def test_agent_planner_passes_executor_kind_to_binding_context_for_codex(tmp_path):
    from types import SimpleNamespace
    goals, goal = _goals()
    seen_ctx = []
    planner = AgentPlanner(
        goal_service=goals,
        roster_resolver=lambda role: ("codex", "magpie-codex"),
        binding_model=lambda ref: "group/nerelan-kimi-k3",
        repo_dir_for=lambda repository: str(tmp_path / "source"),
        runner=lambda **kw: seen_ctx.append(kw) or json.dumps(PLAN),
        workspace_root=tmp_path / "workspaces",
        binding_context=lambda ref, kind: (SimpleNamespace(binding_ref=ref, executor_id=kind), "lease-prov"),
    )
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init")
    (repo / "a.txt").write_text("x", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "init")

    status = planner.start(goal.id, expected_revision=1, background=False)
    assert status["status"] == "PLANNED"
    assert seen_ctx[0]["binding_resolution"].executor_id == "codex"
    assert seen_ctx[0]["lease_provider"] == "lease-prov"


def test_extract_plan_pydantic_omits_null_optionals_and_opencode_recovers_earlier_json():
    from reverse_agent.platform_v1.agent_planner import _opencode_planner_final_text

    nullable_payload = {
        "tasks": [{
            "id": "T001", "title": "Fix", "instruction": "Do fix", "agent_role": None,
            "difficulty": 2, "kind": "code", "dependencies": [],
            "validation_checks": None, "artifact_input": None,
            "context_need": None, "needs": None, "allowed_paths": None,
        }],
        "acceptance_criteria": ["Passes"],
    }
    extracted = extract_plan(json.dumps(nullable_payload))
    assert "agent_role" not in extracted["tasks"][0]
    assert "allowed_paths" not in extracted["tasks"][0]
    assert "validation_checks" not in extracted["tasks"][0]

    with pytest.raises(TaskStoreError, match="agent_plan_task_invalid"):
        extract_plan(json.dumps({"tasks": [{"id": "T001", "title": "x", "instruction": "y", "dependencies": "bad"}]}))

    stdout = "\n".join([
        json.dumps({"type": "text", "part": {"type": "text", "text": json.dumps(PLAN)}}),
        json.dumps({"type": "text", "part": {"type": "text", "text": "Plan complete."}}),
    ])
    assert extract_plan(_opencode_planner_final_text(stdout))["tasks"][0]["id"] == "T001"



def test_native_planner_shape_comes_from_local_task_fields():
    from reverse_agent.platform_v1.agent_planner import PlannerTaskSchema, planner_output_json_schema

    task = planner_output_json_schema()["properties"]["tasks"]["items"]
    assert task["additionalProperties"] is False
    assert task["required"] == list(task["properties"]) == list(PlannerTaskSchema.model_fields)
    props = task["properties"]
    assert props["dependencies"] == {"type": "array", "items": {"type": "string"}}
    assert props["agent_role"] == {"type": ["string", "null"]}
    assert props["allowed_paths"] == {"type": ["array", "null"], "items": {"type": "string"}}
    assert props["validation_checks"]["items"]["required"] == ["profile_id", "working_directory", "targets"]
    assert props["artifact_input"]["anyOf"][0]["required"] == ["plan_task_id"]
