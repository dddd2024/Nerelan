"""Real Goal/Git/SQLite/test-process integration; only model execution is local fake."""
import json
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace

import pytest

from test_goal_functional_checks import goal_checks, launch_checks, planned_check
from reverse_agent.platform_v1.binding_resolver import OpenCodeBindingResolution
from reverse_agent.platform_v1.durable_execution import (
    DurableExecutionService, _CrashSimulated, reset_crash_seam, set_crash_after_checkpoint)
from reverse_agent.platform_v1.functional_validation import (
    FUNCTIONAL_COMMAND_ID, RESULT_CATEGORY, functional_evidence, require_reviewable_patch, run_task_validation)
from reverse_agent.platform_v1.opencode_executor import _collect_final_product_files, handoff_dir
from reverse_agent.platform_v1.run_read_model import RunReadModel
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError
from reverse_agent.platform_v1.task_execution import TaskExecutionService
from reverse_agent.platform_v1.task_runtime import ExecutorResult, ExecutorRouter
from reverse_agent.platform_v1.task_service import _map_task_to_frontend


class LocalImplementation:
    def __init__(self, source, base, code):
        self.source, self.base, self.code = source, base, code
        self.calls = []
        self.prepared = None

    def prepare_worktree_once(self, task_id, workspace_root, callback=None):
        worktree = Path(workspace_root) / task_id
        worktree.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(self.source), "worktree", "add", "--detach", str(worktree), self.base],
                       check=True, capture_output=True)
        self.prepared = SimpleNamespace(worktree=worktree, base_sha=self.base, execution_id=f"exec-{task_id}")
        if callback is not None:
            callback(task_id, {"type": "WORKSPACE_READY", "title": "Prepared local acceptance worktree",
                "metadata": {"workspace": str(worktree), "base_sha": self.base, "execution_id": self.prepared.execution_id}})
        return self.prepared

    def execute_role_prepared(self, prepared, store, *, role_context, event_callback=None):
        role = role_context.role
        self.calls.append(role)
        if role in {"coder", "executor"}:
            (prepared.worktree / "app.py").write_text(self.code, encoding="utf-8")
        else:
            handoff = handoff_dir(prepared.worktree)
            handoff.mkdir(parents=True, exist_ok=True)
            name = "plan.md" if role == "planner" else "review.md"
            (handoff / name).write_text("# Plan\nImplement value two and verify the acceptance test.\n" if role == "planner"
                                      else "# Review\nThe code is ready for the server-owned acceptance check.\n", encoding="utf-8")
        return ExecutorResult(success=True, validation_exit_code=0, validation_command_id="git_diff_check",
            validation_output_digest="", validation_output_summary="Only executor hygiene claim",
            changed_files=_collect_final_product_files(prepared.worktree), workspace=str(prepared.worktree),
            execution_id=prepared.execution_id)

    def execute(self, task_id, store, *, workspace_root, event_callback=None):
        prepared = self.prepare_worktree_once(task_id, workspace_root, event_callback)
        return self.execute_role_prepared(prepared, store, role_context=SimpleNamespace(role="executor"))


def setup_execution(fixture, mode, code):
    root, base, store, control, goals, goal, _ = fixture
    if mode == "sequential_team":
        goals.amend(goal.id, expected_revision=goal.revision, objective=goal.objective, orchestration_mode=mode)
        goal = control.get_goal(goal.id)
        fixture = (*fixture[:5], goal, fixture[6])
    launched = launch_checks(fixture)
    task_id = control.list_goal_tasks(launched.id)[0]["task_id"]
    executor = LocalImplementation(root, base, code)
    router = ExecutorRouter()
    router.replace("opencode", lambda **kwargs: executor)
    return task_id, executor, router


def durable(store, router):
    return DurableExecutionService(store=store, router=router, binding_resolver=LocalBinding(),
        execution_authority_sha="test-functional-authority", planning_sha="test-functional-plan")


class LocalBinding:
    def resolve(self, binding_ref, *, task_executor):
        assert binding_ref == "local-test-binding" and task_executor == "opencode"
        return OpenCodeBindingResolution(binding_ref=binding_ref, connection_id="test-connection",
            executor_id="opencode", provider_id="local", model_id="local/test", base_url="",
            auth_method="none", external_session_status="not_required")


def ordinary(store, router):
    return TaskExecutionService(store=store, router=router, binding_resolver=LocalBinding())


def test_unreviewable_producer_patch_fails_before_checks(goal_checks, tmp_path):
    _, _, store, _, *_ = goal_checks
    code = "value = 2\n" + ("# " + "x" * 100 + "\n") * 11000
    task_id, _, router = setup_execution(goal_checks, "single", code)
    outcome = durable(store, router).execute_durable_single(task_id, workspace_root=str(tmp_path / "worktrees"))
    assert not outcome.success
    task = store.get_task(task_id)
    assert task.status == "FAILED"
    assert task.failure_detail == "functional_observation_failed:review_diff_too_large"
    [proof] = [row for row in task.evidence_refs if row["category"] == RESULT_CATEGORY]
    result = json.loads(proof["detail"])
    assert result["checks"] == [] and result["failure_kind"] == "host_observation"
    assert result["tree_before"]


def test_producer_cannot_modify_paths_outside_frozen_plan(goal_checks, tmp_path):
    root, base, store, control, goals, goal, window = goal_checks
    goals.plan(goal.id, expected_revision=1, tasks=[{**planned_check(), "allowed_paths": ["test_app.py"]}])
    goals.approve(goal.id, expected_revision=1)
    goals.launch(goal.id, expected_revision=1, window_id=window.id)
    task_id = control.list_goal_tasks(goal.id)[0]["task_id"]
    router = ExecutorRouter()
    router.replace("opencode", lambda **kwargs: LocalImplementation(root, base, "value = 2\n"))
    outcome = durable(store, router).execute_durable_single(task_id, workspace_root=str(tmp_path / "worktrees"))
    assert not outcome.success
    task = store.get_task(task_id)
    assert task.status == "FAILED"
    assert task.failure_detail == "functional_observation_failed:artifact_path_outside_allowlist"
    [proof] = [row for row in task.evidence_refs if row["category"] == RESULT_CATEGORY]
    assert json.loads(proof["detail"])["checks"] == []



@pytest.mark.parametrize(("scenario", "goal_checks"), [
    ("scoped_edit", "owner/functional"),
    ("scope_then_check", "owner/functional"),
    ("generic_failure", "owner/functional"),
    ("unrelated_checkout", "owner/unrelated"),
], indirect=["goal_checks"])
def test_retry_lesson_requires_bound_scope_failure_and_repo_registry(goal_checks, tmp_path, scenario):
    from reverse_agent.platform_v1.context_builder import (
        durable_context_metadata, executor_context, lesson_effectiveness_report, presented_lesson_ids,
    )

    root, _, store, control, goals, goal, window = goal_checks
    relative_registry = Path("docs/experience/verified-lessons.json")
    if scenario != "unrelated_checkout":
        registry = root / relative_registry
        registry.parent.mkdir(parents=True)
        registry.write_bytes((Path(__file__).resolve().parents[2] / relative_registry).read_bytes())
        subprocess.run(["git", "-C", str(root), "add", "--", relative_registry.as_posix()], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "Register verified lessons"], check=True)
    base = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    goals.plan(goal.id, expected_revision=1, tasks=[{
        **planned_check(), "allowed_paths": ["app.py"],
        "validation_checks": [{"profile_id": "python_pytest", "working_directory": ".", "targets": ["test_app.py"]}],
    }])
    goals.approve(goal.id, expected_revision=1)
    goals.launch(goal.id, expected_revision=1, window_id=window.id)
    original_id = control.list_goal_tasks(goal.id)[0]["task_id"]

    class LocalValidationEdit(LocalImplementation):
        def execute_role_prepared(self, prepared, store, **kwargs):
            if scenario != "generic_failure":
                with (prepared.worktree / "test_app.py").open("a", encoding="utf-8") as target:
                    target.write("\n# An edit to an existing validation target\n")
            return super().execute_role_prepared(prepared, store, **kwargs)

    router = ExecutorRouter()
    code = "value = 3\n" if scenario == "generic_failure" else "value = 2\n"
    router.replace("opencode", lambda **kwargs: LocalValidationEdit(root, base, code))
    outcome = durable(store, router).execute_durable_single(original_id, workspace_root=str(tmp_path / "scope-worktrees"))
    assert not outcome.success
    source = store.get_task(original_id)
    assert source.failure_classification == "deterministic_validation_failure"
    proof = functional_evidence(source)
    if scenario == "generic_failure":
        assert proof["reason"] == "functional_check_failed"
    else:
        assert proof["reason"] == "functional_observation_failed:artifact_path_outside_allowlist"
        assert proof["checks"] == []

    retry = store.create_task(title="Retry implementation", repository=goal.repository,
                             executor_kind=source.executor_kind, binding_ref=source.binding_ref)
    control.escalate_goal_task(goal.id, goal_revision=goal.revision, plan_task_id="T001",
                              from_task_id=source.id, to_task_id=retry.id, from_role="", to_role="",
                              reason="failed:deterministic_validation_failure")
    ctx = executor_context(store, task_id=retry.id, workspace=root, expected_head=base)
    lesson = "validation-targets-outside-write-scope"
    if scenario in {"scoped_edit", "scope_then_check"}:
        assert presented_lesson_ids(ctx) == (lesson,)
        metadata = durable_context_metadata(ctx, base)
        store.add_event(retry.id, event_type="EXECUTOR_RUNNING", title="Durable context rebuilt", metadata=metadata)
        metrics = lesson_effectiveness_report(store, repo_root=root)["lessons"][lesson]
        assert metrics["presented_count"] == 1 and metrics["resolved_count"] == 0

        # Raw event metadata does not substitute for the bound host result.
        store._conn.execute("DELETE FROM task_evidence WHERE task_id=? AND category=?", (source.id, RESULT_CATEGORY))
        store.add_event(retry.id, event_type="EXECUTOR_RUNNING", title="Unattributed failure label",
                        metadata={"failure_classification": proof["reason"].upper()})
        assert presented_lesson_ids(executor_context(store, task_id=retry.id, workspace=root, expected_head=base)) == ()

        # Exercise both a genuine recurrence and a different failure after presentation.
        from reverse_agent.platform_v1.functional_validation import freeze_contract

        planned = control.get_goal(goal.id)
        freeze_contract(store, retry, goal=planned, plan_task=goals._normalize_task(planned.tasks[0], seq=0),
                        base_commit=base)
        if scenario == "scope_then_check":
            router.replace("opencode", lambda **kwargs: LocalImplementation(root, base, "value = 3\\n"))
        assert not durable(store, router).execute_durable_single(
            retry.id, workspace_root=str(tmp_path / "repeat-scope-worktrees"),
        ).success
        expected_reason = "functional_check_failed" if scenario == "scope_then_check" else proof["reason"]
        assert functional_evidence(store.get_task(retry.id))["reason"] == expected_reason
        for options in ({}, {"repo_root": root}):
            metrics = lesson_effectiveness_report(store, **options)["lessons"][lesson]
            assert metrics["presented_count"] == metrics["resolved_count"] == 1
            assert metrics["recurrence_count"] == int(scenario == "scoped_edit")

        unrelated = tmp_path / "unrelated-report-root"
        unrelated.mkdir()
        subprocess.run(["git", "-C", str(unrelated), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(unrelated), "remote", "add", "origin",
                        "https://github.com/owner/another.git"], check=True)
        assert lesson_effectiveness_report(store, repo_root=unrelated) == {"total_presentations": 0, "lessons": {}}
    else:
        assert presented_lesson_ids(ctx) == ()


def test_scope_is_relative_to_the_approved_predecessor(goal_checks):
    root, base, *_ = goal_checks

    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], encoding="utf-8").strip()

    with (root / "test_app.py").open("a", encoding="utf-8") as check:
        check.write("# Added by the approved predecessor\n")
    git("add", "--", "test_app.py")
    git("commit", "-m", "predecessor")
    predecessor = git("rev-parse", "HEAD")
    (root / "app.py").write_text("value = 2\n", encoding="utf-8")
    git("add", "--", "app.py")
    tree = git("write-tree")
    require_reviewable_patch(root, base, tree, allowed_paths=("app.py",), scope_base=predecessor)
    with pytest.raises(TaskStoreError, match="artifact_path_outside_allowlist"):
        require_reviewable_patch(root, base, tree, allowed_paths=("app.py",))


def test_path_allowlist_preserves_leading_space_in_git_names(goal_checks):
    root, base, *_ = goal_checks
    (root / " app.py").write_text("outside = True\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "--", " app.py"], check=True)
    tree = subprocess.check_output(["git", "-C", str(root), "write-tree"], encoding="utf-8").strip()
    with pytest.raises(TaskStoreError, match="artifact_path_outside_allowlist"):
        require_reviewable_patch(root, base, tree, allowed_paths=("app.py",))


@pytest.mark.parametrize("engine,mode", [("ordinary", "single"), ("ordinary", "sequential_team"),
                                        ("durable", "single"), ("durable", "sequential_team")])
@pytest.mark.parametrize("code,expected", [("value = 2\n", True), ("value = 3\n", False)])
def test_goal_execution_and_persistent_readback_prove_actual_tests(goal_checks, tmp_path, engine, mode, code, expected):
    _, _, store, control, *_ = goal_checks
    task_id, executor, router = setup_execution(goal_checks, mode, code)
    service = durable(store, router) if engine == "durable" else ordinary(store, router)
    method = getattr(service, ("execute_durable_" + mode) if engine == "durable" else (
        "execute" if mode == "single" else "execute_sequential_team"))
    outcome = method(task_id, workspace_root=str(tmp_path / "worktrees"))
    assert outcome.success is expected, outcome
    assert outcome.validation_command_id == FUNCTIONAL_COMMAND_ID
    assert executor.calls == (["executor"] if mode == "single" else ["planner", "coder", "reviewer"])
    assert not handoff_dir(executor.prepared.worktree).exists()
    reopened = TaskStore(store.db_path)
    try:
        task = reopened.get_task(task_id)
        assert task.status == ("READY_FOR_REVIEW" if expected else "FAILED")
        proof = functional_evidence(task)
        assert proof["verified"] is expected, proof
        assert proof["checks"][0]["test_report"]["tests"] == 1
        assert _map_task_to_frontend(task)["testStatus"] == ("PASS" if expected else "FAIL")
        run = RunReadModel(store=reopened, control_store=control).run_detail(task_id)
        assert run["validation"]["functional"]["verified"] is expected
        assert any(row["category"] == RESULT_CATEGORY for row in task.evidence_refs)
    finally:
        reopened._conn.close()


@pytest.mark.parametrize("mode", ["single", "sequential_team"])
@pytest.mark.parametrize("checkpoint", ["POST_CODER", "POST_REVIEWER", "POST_VALIDATION"])
def test_restart_keeps_accepted_roles_and_checks_exact_artifact(goal_checks, tmp_path, mode, checkpoint):
    _, _, store, *_ = goal_checks
    task_id, executor, router = setup_execution(goal_checks, mode, "value = 2\n")
    service = durable(store, router)
    set_crash_after_checkpoint(checkpoint)
    try:
        with pytest.raises(_CrashSimulated):
            getattr(service, "execute_durable_" + mode)(task_id, workspace_root=str(tmp_path / "worktrees"))
    finally:
        reset_crash_seam()
    before = list(executor.calls)
    now = int(time.time() * 1000)
    store._conn.execute("UPDATE durable_runs SET lease_expiry_ms = ? WHERE task_id = ?", (now - 10000, task_id))
    service.reconcile_expired_runs(now_ms=now, max_age_ms=1000)
    reopened = TaskStore(store.db_path)
    try:
        recovered = durable(reopened, router)
        outcome = getattr(recovered, "resume_" + mode)(task_id, lease_owner="restart-owner")
        assert outcome.success is True, outcome
        assert executor.calls[:len(before)] == before
        assert executor.calls.count("coder") <= 1 and executor.calls.count("executor") <= 1
        assert functional_evidence(reopened.get_task(task_id))["verified"] is True
        assert reopened.get_task(task_id).status == "READY_FOR_REVIEW"
    finally:
        reopened._conn.close()


def test_terminal_resume_rejects_artifact_changed_after_validation(goal_checks, tmp_path):
    _, _, store, *_ = goal_checks
    task_id, executor, router = setup_execution(goal_checks, "single", "value = 2\n")
    service = durable(store, router)
    assert service.execute_durable_single(task_id, workspace_root=str(tmp_path / "worktrees")).success
    (executor.prepared.worktree / "app.py").write_text("value = 99\n", encoding="utf-8")
    result = service.resume_single(task_id)
    assert result.success is False and result.failure_detail == "functional_checkpoint_artifact_changed"
    assert executor.calls == ["executor"]


def test_missing_result_evidence_cannot_promote_exit_zero(goal_checks, tmp_path):
    _, _, store, *_ = goal_checks
    task_id, _, router = setup_execution(goal_checks, "single", "value = 2\n")
    assert ordinary(store, router).execute(task_id, workspace_root=str(tmp_path / "worktrees")).success
    store._conn.execute("DELETE FROM task_evidence WHERE task_id = ? AND category = ?", (task_id, RESULT_CATEGORY))
    task = store.get_task(task_id)
    assert task.validation_exit_code == 0
    assert functional_evidence(task)["verified"] is False
    assert _map_task_to_frontend(task)["testStatus"] == "PENDING"
    assert RunReadModel._validation(task)["status"] == "UNVERIFIED"


def test_lease_handoff_during_checks_rejects_stale_evidence(goal_checks, tmp_path, monkeypatch):
    _, base, store, *_ = goal_checks
    task_id, executor, router = setup_execution(goal_checks, "single", "value = 2\n")
    service = durable(store, router)
    lease = service.acquire_lease(task_id=task_id, lease_owner="first-owner")
    prepared = executor.prepare_worktree_once(task_id, tmp_path / "worktrees")
    executor.execute_role_prepared(prepared, store, role_context=SimpleNamespace(role="executor"))
    original = store._fenced_add_evidence
    def superseded(*args, **kwargs):
        store._conn.execute("UPDATE durable_runs SET lease_epoch = lease_epoch + 1, lease_owner = 'second-owner' WHERE run_id = ?", (lease.run_id,))
        return original(*args, **kwargs)
    monkeypatch.setattr(store, "_fenced_add_evidence", superseded)
    with pytest.raises(TaskStoreError, match="lease_fenced"):
        run_task_validation(store, task_id, worktree=prepared.worktree, base_commit=base,
                            execution_id=prepared.execution_id, lease=lease)
    assert not any(row["category"] == RESULT_CATEGORY for row in store.get_task(task_id).evidence_refs)
    assert store.get_task(task_id).validation_output_digest == ""


def test_failed_validation_checkpoint_never_recovers_as_success(goal_checks, tmp_path):
    _, _, store, *_ = goal_checks
    task_id, executor, router = setup_execution(goal_checks, "single", "value = 3\n")
    service = durable(store, router)
    set_crash_after_checkpoint("POST_VALIDATION")
    try:
        with pytest.raises(_CrashSimulated):
            service.execute_durable_single(task_id, workspace_root=str(tmp_path / "worktrees"))
    finally:
        reset_crash_seam()
    now = int(time.time() * 1000)
    store._conn.execute("UPDATE durable_runs SET lease_expiry_ms = ? WHERE task_id = ?", (now - 10000, task_id))
    service.reconcile_expired_runs(now_ms=now, max_age_ms=1000)
    result = service.resume_single(task_id, lease_owner="restart-owner")
    assert result.success is False and store.get_task(task_id).status == "FAILED"
    assert functional_evidence(store.get_task(task_id))["verified"] is False
    assert executor.calls == ["executor"]


@pytest.mark.parametrize("engine", ["ordinary", "durable"])
def test_preparation_from_a_moved_source_base_cannot_claim_implementation(goal_checks, tmp_path, engine):
    root, _, store, *_ = goal_checks
    task_id, executor, router = setup_execution(goal_checks, "single", "value = 2\n")
    (root / "app.py").write_text("value = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "--", "app.py"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "concurrent base change"], check=True, capture_output=True)
    executor.base = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], encoding="utf-8").strip()
    service = ordinary(store, router) if engine == "ordinary" else durable(store, router)
    result = getattr(service, "execute" if engine == "ordinary" else "execute_durable_single")(
        task_id, workspace_root=str(tmp_path / "worktrees"))
    assert result.success is False and result.failure_detail == "functional_base_mismatch"
    assert functional_evidence(store.get_task(task_id))["verified"] is False


def test_missing_preparation_identity_does_not_fall_back_to_current_head(goal_checks, tmp_path, monkeypatch):
    _, _, store, *_ = goal_checks
    task_id, executor, router = setup_execution(goal_checks, "single", "value = 2\n")
    original = executor.prepare_worktree_once
    monkeypatch.setattr(executor, "prepare_worktree_once", lambda task_id, root, callback=None: original(task_id, root))
    result = ordinary(store, router).execute(task_id, workspace_root=str(tmp_path / "worktrees"))
    assert result.success is False and result.failure_detail == "functional_base_mismatch"


def test_terminal_replay_rejects_task_run_result_binding_mismatch(goal_checks, tmp_path):
    _, _, store, *_ = goal_checks
    task_id, _, router = setup_execution(goal_checks, "single", "value = 2\n")
    service = durable(store, router)
    assert service.execute_durable_single(task_id, workspace_root=str(tmp_path / "worktrees")).success
    store.set_validation_result(task_id, command_id=FUNCTIONAL_COMMAND_ID, exit_code=0, output_digest="c" * 64)
    result = service.resume_single(task_id)
    assert result.success is False and result.failure_detail == "functional_checkpoint_binding_mismatch"


def test_completed_validation_does_not_override_terminal_task_failure(goal_checks, tmp_path):
    _, _, store, *_ = goal_checks
    task_id, _, router = setup_execution(goal_checks, "single", "value = 2\n")
    service = durable(store, router)
    assert service.execute_durable_single(task_id, workspace_root=str(tmp_path / "worktrees")).success
    run_id = store._conn.execute("SELECT run_id FROM durable_runs WHERE task_id = ?", (task_id,)).fetchone()[0]
    store._conn.execute("UPDATE tasks SET status = 'FAILED', failure_classification = 'execution_failed' WHERE id = ?", (task_id,))
    result = service._functional_checkpoint_outcome(task_id, store._get_durable_run(run_id))
    assert result.success is False and result.failure_detail == "functional_terminal_task_requires_new_execution"
    assert store.get_task(task_id).status == "FAILED"


def test_legacy_team_context_without_functional_base_retains_hygiene(goal_checks, tmp_path, monkeypatch):
    root, base, store, *_ = goal_checks
    task = store.create_task(title="Legacy team", repository="owner/functional", executor_kind="opencode",
                             binding_ref="local-test-binding", orchestration_mode="sequential_team")
    executor = LocalImplementation(root, base, "value = 2\n")
    original = executor.prepare_worktree_once
    def legacy_prepare(*args, **kwargs):
        prepared = original(*args, **kwargs)
        del prepared.base_sha
        return prepared
    monkeypatch.setattr(executor, "prepare_worktree_once", legacy_prepare)
    router = ExecutorRouter()
    router.replace("opencode", lambda **kwargs: executor)
    result = ordinary(store, router).execute_sequential_team(task.id, workspace_root=str(tmp_path / "worktrees"))
    assert result.success and result.validation_command_id == "git_diff_check"
    assert functional_evidence(store.get_task(task.id))["verified"] is False
    assert _map_task_to_frontend(store.get_task(task.id))["testStatus"] == "PENDING"


def test_durable_fixture_missing_prepared_base_reports_functional_failure(goal_checks, tmp_path):
    _, _, store, *_ = goal_checks
    task_id, executor, _ = setup_execution(goal_checks, "single", "value = 2\n")
    store._conn.execute("UPDATE tasks SET executor_kind = 'deterministic_fixture', binding_ref = '' WHERE id = ?", (task_id,))
    router = ExecutorRouter()
    router.replace("deterministic_fixture", lambda **kwargs: executor)
    result = durable(store, router).execute_durable_single(task_id, workspace_root=str(tmp_path / "worktrees"))
    assert result.success is False and result.validation_command_id == FUNCTIONAL_COMMAND_ID
    assert result.failure_detail == "functional_base_mismatch"
    assert functional_evidence(store.get_task(task_id))["verified"] is False
