"""A local desktop exit never grants a second dispatch."""
from types import SimpleNamespace
import os
import pytest

from test_owner_window import setup
from test_task_diff import git
from reverse_agent.platform_v1 import durable_execution, goal_service, local_drafts, owner_window
from reverse_agent.platform_v1.repository_preparation import prepare_linked_worktree
from reverse_agent.platform_v1.repository_workspace import register_project_workspace
from reverse_agent.platform_v1.run_store import TaskStoreError


@pytest.fixture
def active(setup, tmp_path, monkeypatch, request):
    return _active(setup, tmp_path, monkeypatch, checked=getattr(request, "param", False))


def _active(setup, tmp_path, monkeypatch, *, checked=False):
    repo = tmp_path / "project"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "local@nerelan.invalid")
    git(repo, "config", "user.name", "Nerelan")
    (repo / "original.txt").write_bytes(b"base\n")
    git(repo, "add", "original.txt")
    if checked:
        (repo / "test_report.py").write_text(
            "from pathlib import Path\n"
            "def test_report():\n"
            "    assert Path('original.txt').read_text().strip() == 'completed edit'\n", encoding="utf-8")
        (repo / ".gitignore").write_bytes(b"__pycache__/\n.pytest_cache/\n")
        git(repo, "add", "test_report.py", ".gitignore")
    git(repo, "commit", "-m", "base")
    base = git(repo, "rev-parse", "HEAD")
    for module in (owner_window, goal_service):
        monkeypatch.setattr(module, "repository_base", lambda _: base)
        monkeypatch.setattr(module, "resolve_repository_workspace",
                            lambda _: SimpleNamespace(repository="owner/repo", repo_dir=repo))
    registry = tmp_path / "projects.json"
    register_project_workspace(registry, repository="owner/repo", repo_dir=repo, mode="local")
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(registry))
    monkeypatch.setenv("REVERSE_AGENT_TRUSTED_CLIENT_UI", "1")
    control, goals = setup.host._control_store, setup.host._goal_service
    store = setup.db
    goal = goals.create({"objective": "Finish my partially edited report", "repository": "owner/repo",
                         "idempotency_key": "exit-test", "executor_kind": "codex", "binding_ref": "pinned",
                         "orchestration_mode": "single"})
    if checked:
        from dataclasses import asdict
        step, = goals._derive_tasks(goal, goals._derive_acceptance(goal.objective))
        goals.plan(goal.id, expected_revision=1, tasks=[dict(asdict(step), validation_checks=[
            {"profile_id": "python_pytest", "working_directory": "."}])])
    else:
        goals.plan(goal.id, expected_revision=1)
    admission = setup.host._owner_window_admission
    req = admission.card_request([goal.id])["request"]
    window = admission.admit_from_card(**req, card_digest=admission.preflight(**req)["card_digest"])
    tid = control.list_goal_tasks(goal.id)[0]["task_id"]
    task = store.get_task(tid)
    owner = f"coordinator-{os.getpid()}-abcdef00" if checked else "coordinator-12345-abcdef00"
    epoch, _ = control.claim_task(window_id=window.id, task_id=tid, owner=owner, lease_ms=900000)
    lease = store._acquire_durable_lease(task_id=tid, execution_id=task.execution_id, lease_owner=owner)
    root = tmp_path / "workspaces"
    root.mkdir()
    wt, _ = prepare_linked_worktree(tid, root, None, repo_dir_value=str(repo), base_ref=base)
    store.add_event(tid, event_type="WORKSPACE_READY", title="prepared", metadata={
        "execution_id": task.execution_id, "workspace": str(wt), "base_sha": base})
    store._set_worktree_identity(lease.run_id, str(wt), base, owner, lease.epoch)
    store._conn.execute("UPDATE durable_runs SET repository_base_sha=? WHERE run_id=?", (base, lease.run_id))
    store._conn.execute("UPDATE tasks SET status='RUNNING' WHERE id=?", (tid,))
    store._record_external_operation(operation_key="single-exec-" + tid,
        idempotency_key=f"single-exec-{tid}-{task.execution_id}",
        request_digest=durable_execution._digest(durable_execution._json_payload({
            "task_id": tid, "execution_id": task.execution_id,
            "workspace_root": str(root), "repo_base": base,
        })), run_id=lease.run_id, task_id=tid, owner=owner, epoch=lease.epoch)
    (wt / "partial.txt").write_bytes(b"half written\n")
    return SimpleNamespace(control=control, goals=goals, goal=goal, tid=tid, store=store, window=window, owner=owner,
                           root=root, repo=repo, wt=wt, base=base, epoch=epoch, lease=lease, checked=checked)


def test_stop_requires_a_matching_active_local_session_and_is_idempotent(active):
    a = active
    with pytest.raises(TaskStoreError):
        local_drafts.stop_desktop_task(a.control, a.tid)
    with local_drafts.desktop_execution(a.control, a.tid):
        assert a.goals.detail(a.goal.id)["task_links"][0]["desktop_stop"] == "available"
        for _ in range(2):
            assert local_drafts.stop_desktop_task(a.control, a.tid) == {"task_id": a.tid, "status": "stopping"}
        assert a.goals.detail(a.goal.id)["task_links"][0]["desktop_stop"] == "stopping"
        assert len([e for e in a.store.get_events(a.tid) if e.type == "DESKTOP_STOP_REQUESTED"]) == 1
        assert a.store.get_task(a.tid).status == "RUNNING"
    assert "desktop_stop" not in a.goals.detail(a.goal.id)["task_links"][0]


@pytest.mark.parametrize("expired", [False, True])
def test_recovery_after_host_exit_or_simulated_reboot_never_redelivers(active, expired, monkeypatch):
    a = active
    monkeypatch.setattr(local_drafts, "_host_exited", lambda owner: owner == a.owner)
    if expired:
        # Advance only this fixture's observations, never change the OS clock.
        a.store._conn.execute("UPDATE durable_runs SET lease_expiry_ms=1")
        a.store._conn.execute("UPDATE platform_coordinator_claims SET expires_at_ms=1")
        a.store._reconcile_expired_runs(now_ms=10, max_age_ms=5)
        a.control.active_windows(now="2099-01-01T00:00:00Z")
        assert a.store.get_task(a.tid).status == "RUNNING"
        assert a.store._conn.execute("SELECT lease_owner FROM durable_runs").fetchone()[0] == a.owner
    assert local_drafts.recover_desktop_drafts(a.control, a.root) == (a.tid,)
    assert not local_drafts.recover_desktop_drafts(a.control, a.root)
    assert a.store.count_tasks() == 1
    saved = a.store.get_task(a.tid)
    assert saved.status == "FAILED" and saved.failure_classification == "desktop_interrupted"
    draft = local_drafts.draft_record(saved)
    assert draft and draft["paths"] == ["partial.txt"]
    assert git(a.repo, "show", draft["draft_tree"] + ":partial.txt") == "half written"
    assert git(a.repo, "status", "--short") == ""
    assert a.goals.detail(a.goal.id)["assistant_recovery"]["source_task_id"] == a.tid
    assert local_drafts.local_source(a.control, a.tid, saved.repository)["draft_tree"] == draft["draft_tree"]
    assert a.control.get_window(a.window.id).retries_used == 0
    assert a.store._conn.execute("SELECT status FROM platform_coordinator_claims").fetchone()[0] == "FAILED"
    assert a.store._conn.execute("SELECT state FROM platform_budget_reservations").fetchone()[0] == "UNKNOWN"
    assert a.store._conn.execute("SELECT state FROM durable_external_operations").fetchone()[0] == "RECONCILED"


@pytest.mark.parametrize("cause", ["alive", "held", "wrong_owner", "different_path", "continuous", "non_desktop"])
def test_unconfirmed_or_out_of_scope_attempts_remain_untouched(active, cause, monkeypatch):
    a = active
    monkeypatch.setattr(local_drafts, "_host_exited", lambda _: cause != "alive")
    if cause == "held":
        a.store._conn.execute("UPDATE durable_external_operations SET external_operation_id='not-local'")
    if cause == "wrong_owner":
        a.store._conn.execute("UPDATE durable_runs SET lease_owner='someone-else'")
    if cause == "different_path":
        a.store._conn.execute("UPDATE durable_runs SET worktree_path=?", (str(a.repo),))
    if cause == "continuous":
        a.store._conn.execute("UPDATE platform_autonomous_windows SET max_tasks=0")
    if cause == "non_desktop":
        monkeypatch.delenv("REVERSE_AGENT_TRUSTED_CLIENT_UI")
    assert local_drafts.recover_desktop_drafts(a.control, a.root) == ()
    assert a.store.get_task(a.tid).status == "RUNNING"
    assert not local_drafts.draft_record(a.store.get_task(a.tid))
    assert a.store._conn.execute("SELECT state FROM durable_external_operations").fetchone()[0] == "PENDING"
    assert a.store._conn.execute("SELECT status FROM platform_coordinator_claims").fetchone()[0] == "ACTIVE"


def test_owner_checks_never_consider_this_process_or_unrecognized_owners_dead():
    assert not local_drafts._host_exited(f"coordinator-{os.getpid()}-1234abcd")
    assert not local_drafts._host_exited("unknown")


def test_stopped_without_edits_can_only_start_from_the_confirmed_base(active, monkeypatch):
    a = active
    (a.wt / "partial.txt").unlink()
    monkeypatch.setattr(local_drafts, "_host_exited", lambda _: True)
    assert local_drafts.recover_desktop_drafts(a.control, a.root) == (a.tid,)
    offer = a.goals.detail(a.goal.id)["assistant_recovery"]
    assert offer["file_count"] == 0 and offer["source_task_id"] == a.tid
    assert local_drafts.local_source(a.control, a.tid, a.goal.repository) == {
        "source_task_id": a.tid, "base_sha": a.base, "draft_tree": ""}


def test_custom_plan_never_gets_the_ordinary_stop_shortcut(active):
    a = active
    a.store._conn.execute("UPDATE platform_goals SET acceptance_json='[]' WHERE id=?", (a.goal.id,))
    with local_drafts.desktop_execution(a.control, a.tid):
        with pytest.raises(TaskStoreError):
            local_drafts.stop_desktop_task(a.control, a.tid)


def _fail_single(active, monkeypatch, reason, pending):
    from reverse_agent.platform_v1 import durable_execution
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter

    a = active
    svc = durable_execution.DurableExecutionService(store=a.store, router=ExecutorRouter(),
        execution_authority_sha="authorized", planning_sha="planned")
    monkeypatch.setattr(durable_execution, "resolve_repository_workspace", lambda _: a.repo)
    monkeypatch.setattr(svc, "_acquire_or_find_lease", lambda *args: a.lease)

    def interrupt(*args, **kwargs):
        if not pending:
            op = a.store._conn.execute("SELECT operation_id FROM durable_external_operations").fetchone()[0]
            a.store._reconcile_external_operation(operation_id=op, external_operation_id=op, result_state="failure",
                run_id=a.lease.run_id, owner=a.owner, epoch=a.lease.epoch)
        a.store.classify_failure(a.tid, classification=reason)
        return SimpleNamespace(success=False)

    monkeypatch.setattr(svc, "_execute_single_with_lease", interrupt)
    with local_drafts.desktop_execution(a.control, a.tid):
        svc.execute_durable_single(a.tid, workspace_root=str(a.root), lease_owner=a.owner)


@pytest.mark.parametrize("case", [
    "reverted", "edited", "capture_error", "write_error", "cleanup_unconfirmed", "pending", "foreign",
])
def test_draft_replaces_stale_files_only_on_confirmed_capture(active, monkeypatch, case):
    a = active
    stale = a.store.set_changed_files(a.tid, [{"path": "partial.txt", "status": "added", "additions": 1}])
    # A continuation can undo the retained edit before timing out.
    (a.wt / "partial.txt").unlink()
    if case == "edited":
        (a.wt / "new.txt").write_bytes(b"new edit\n")
    reason = "cleanup_unconfirmed" if case == "cleanup_unconfirmed" else "codex_timeout"
    _fail_single(a, monkeypatch, reason, case == "pending")
    if case == "capture_error":
        def fail(*args):
            raise OSError("snapshot unavailable")

        monkeypatch.setattr(local_drafts, "_snapshot_workspace", fail)
    if case == "write_error":
        a.store._conn.execute(
            "CREATE TEMP TRIGGER reject_clear BEFORE DELETE ON task_changed_files "
            "BEGIN SELECT RAISE(ABORT, 'storage unavailable'); END"
        )
    if case == "foreign":
        monkeypatch.setattr(local_drafts, "_git_common_dir", lambda path: path)

    local_drafts.preserve_desktop_draft(a.control, a.store.get_task(a.tid), str(a.root))
    task = a.store.get_task(a.tid)
    assert task.status == "FAILED" and task.failure_classification == reason
    assert task.validation_exit_code is None and task.execution_id == stale.execution_id
    assert a.store.count_tasks() == 1
    assert a.store._conn.execute("SELECT COUNT(*) FROM durable_external_operations").fetchone()[0] == 1
    assert git(a.repo, "rev-parse", "HEAD") == a.base and not git(a.repo, "status", "--porcelain")
    record = local_drafts.draft_record(task)
    if case in {"reverted", "edited"}:
        expected = [] if case == "reverted" else ["new.txt"]
        assert record["paths"] == expected
        assert record["draft_tree"] if expected else record["draft_tree"] == ""
        assert [row["path"] for row in task.changed_files] == expected
    else:
        assert record is None and task.changed_files == stale.changed_files


@pytest.mark.parametrize("reason,pending", [("desktop_stopped", False), ("cleanup_unconfirmed", False),
                                             ("desktop_stopped", True)])
def test_only_confirmed_stop_releases_lease_and_offers_immediate_continuation(active, monkeypatch, reason, pending):
    a = active
    _fail_single(a, monkeypatch, reason, pending)
    local_drafts.preserve_desktop_draft(a.control, a.store.get_task(a.tid), str(a.root))
    assert "assistant_recovery" not in a.goals.detail(a.goal.id)
    a.control.complete_task_claim(window_id=a.window.id, task_id=a.tid, owner=a.owner, epoch=a.epoch, result="failed")
    expected = not pending and reason == "desktop_stopped"
    owner = a.store._conn.execute("SELECT lease_owner FROM durable_runs").fetchone()[0]
    assert owner == ("" if expected else a.owner)
    offer = a.goals.detail(a.goal.id).get("assistant_recovery")
    if expected:
        assert offer["issue"] == "stopped" and offer["file_count"] == 1
    else:
        assert not offer


def _reconcile_coordinator(a):
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator
    coordinator = UnattendedCoordinator(store=a.store, control_store=a.control, autonomy=None,
                                        router=ExecutorRouter(), workspace_root=a.root)
    return coordinator.reconcile(fail_closed_on_durable=True)


@pytest.mark.parametrize("owner", ["alive", "unknown", "different"])
def test_full_reconciliation_preserves_original_owner_on_an_expired_unproven_run(active, monkeypatch, owner):
    a = active
    durable_owner = "coordinator-98765-99999999" if owner == "different" else a.owner
    a.store._conn.execute("UPDATE durable_runs SET lease_owner=?,lease_expiry_ms=1", (durable_owner,))
    a.store._conn.execute("UPDATE platform_coordinator_claims SET expires_at_ms=1")
    if owner == "unknown":
        a.store._conn.execute("UPDATE platform_coordinator_claims SET owner='unknown'")
    monkeypatch.setattr(local_drafts, "_host_exited", lambda candidate: owner == "different" and candidate == a.owner)
    _reconcile_coordinator(a)
    assert a.store.get_task(a.tid).status == "RUNNING"
    row = a.store._conn.execute("SELECT lease_owner,recovery_classification FROM durable_runs").fetchone()
    assert tuple(row) == (durable_owner, "normal")
    assert a.store._conn.execute("SELECT state FROM durable_external_operations").fetchone()[0] == "PENDING"
    assert a.store._conn.execute("SELECT status FROM platform_coordinator_claims").fetchone()[0] == "ACTIVE"


@pytest.mark.parametrize("fault", ["git", "sqlite"])
def test_transient_capture_failure_keeps_the_recovery_point_and_retries_only_capture(active, monkeypatch, fault):
    a = active
    monkeypatch.setattr(local_drafts, "_host_exited", lambda _: True)

    def fail(*args, **kwargs):
        raise OSError("temporary storage error")

    with monkeypatch.context() as first:
        if fault == "git":
            first.setattr(local_drafts, "_snapshot_workspace", fail)
        else:
            first.setattr(a.store, "_bind_artifact_evidence", fail)
        assert not local_drafts.recover_desktop_drafts(a.control, a.root)
        assert not local_drafts.draft_record(a.store.get_task(a.tid))
        assert a.store._conn.execute("SELECT status FROM platform_coordinator_claims").fetchone()[0] == "ACTIVE"
        assert "assistant_recovery" not in a.goals.detail(a.goal.id)
    assert local_drafts.recover_desktop_drafts(a.control, a.root) == (a.tid,)
    assert not local_drafts.recover_desktop_drafts(a.control, a.root)
    assert local_drafts.draft_record(a.store.get_task(a.tid))["paths"] == ["partial.txt"]
    assert a.store.count_tasks() == 1
    assert a.store._conn.execute("SELECT COUNT(*) FROM durable_external_operations").fetchone()[0] == 1


def test_confirmation_is_closed_before_post_stream_validation(active):
    from reverse_agent.platform_v1.durable_execution import _DurableFencedExecutorStore
    a = active
    with local_drafts.desktop_execution(a.control, a.tid):
        facade = _DurableFencedExecutorStore(a.store, a.lease.run_id, a.tid, a.owner, a.lease.epoch)
        signal = facade.desktop_stop
        assert signal and not signal.is_set()
        facade.finish_desktop_stream(signal)
        assert not local_drafts.desktop_stop_state(a.store, a.store.get_task(a.tid))
        with pytest.raises(TaskStoreError):
            local_drafts.stop_desktop_task(a.control, a.tid)


def test_manual_stop_with_a_missing_snapshot_retries_storage_only(active):
    a = active
    op = a.store._conn.execute("SELECT operation_id FROM durable_external_operations").fetchone()[0]
    a.store._reconcile_external_operation(operation_id=op, external_operation_id=op, result_state="failure",
        run_id=a.lease.run_id, owner=a.owner, epoch=a.lease.epoch)
    a.store.classify_failure(a.tid, classification="desktop_stopped")
    a.store._release_durable_lease(a.lease.run_id, a.owner, a.lease.epoch)
    a.control.complete_task_claim(window_id=a.window.id, task_id=a.tid, owner=a.owner, epoch=a.epoch, result="failed")
    assert "assistant_recovery" not in a.goals.detail(a.goal.id)
    budget = a.control.get_window(a.window.id)
    assert local_drafts.recover_desktop_drafts(a.control, a.root) == (a.tid,)
    assert local_drafts.recover_desktop_drafts(a.control, a.root) == ()
    assert a.goals.detail(a.goal.id)["assistant_recovery"]["source_task_id"] == a.tid
    assert a.control.get_window(a.window.id) == budget
    assert a.store.count_tasks() == 1


def test_expired_storage_retry_survives_unrelated_admission_and_retirement(active, setup, monkeypatch):
    a = active
    monkeypatch.setattr(local_drafts, "_host_exited", lambda _: True)
    a.store._conn.execute("UPDATE durable_runs SET lease_expiry_ms=1")
    a.store._conn.execute("UPDATE platform_coordinator_claims SET expires_at_ms=1")
    a.control.active_windows(now="2099-01-01T00:00:00Z")

    def temporary_failure(*args, **kwargs):
        raise OSError("storage offline")

    with monkeypatch.context() as first:
        first.setattr(local_drafts, "_snapshot_workspace", temporary_failure)
        _reconcile_coordinator(a)
        assert not local_drafts.draft_record(a.store.get_task(a.tid))

    admission = setup.host._owner_window_admission
    other = setup.planned("unrelated", "codex", "pinned")
    req = admission.card_request([other.id])["request"]
    report = admission.preflight(**req)
    assert report["ok"], report
    other_window = admission.admit_from_card(**req, card_digest=report["card_digest"])

    def accounting():
        return tuple(a.store._conn.execute(
            "SELECT c.status,r.state,r.observed_token_units,r.observed_cost_micro_units "
            "FROM platform_coordinator_claims c JOIN platform_budget_reservations r "
            "ON c.task_id=r.task_id AND c.epoch=r.claim_epoch WHERE c.task_id=?", (a.tid,)).fetchone())

    before = accounting()
    assert before[:2] == ("RETIRED", "UNKNOWN")
    windows = [a.control.get_window(w.id) for w in (a.window, other_window)]
    assert local_drafts.recover_desktop_drafts(a.control, a.root) == (a.tid,)
    assert local_drafts.recover_desktop_drafts(a.control, a.root) == ()
    assert accounting() == before
    assert [a.control.get_window(w.id) for w in windows] == windows
    assert a.store.count_tasks() == 2
    assert a.goals.detail(a.goal.id)["assistant_recovery"]["file_count"] == 1
    tree = local_drafts.draft_record(a.store.get_task(a.tid))["draft_tree"]
    assert git(a.repo, "show", tree + ":partial.txt") == "half written"


def _published_success(a):
    """Use the real native durable producer and local validation, then lose the host
    before its caller can settle the claim. Only the model invocation is a fixture."""
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    svc = durable_execution.DurableExecutionService(store=a.store, router=ExecutorRouter(),
        execution_authority_sha="authorized", planning_sha="planned")
    run = a.store._get_durable_run(a.lease.run_id)
    a.store._accept_checkpoint(run.run_id, "PRE_PLANNER", "", 1, a.owner, a.lease.epoch)
    a.store._set_authority_identity(run.run_id, "authorized", "planned", a.owner, a.lease.epoch)
    (a.wt / "original.txt").write_bytes(b"completed edit\n")
    op = a.store._conn.execute("SELECT * FROM durable_external_operations").fetchone()
    calls = []

    def execute_role(prepared, store, **kwargs):
        calls.append(prepared.worktree)
        return SimpleNamespace(success=True, execution_id=run.execution_id,
            validation_exit_code=0, validation_command_id="git_diff_check",
            validation_output_digest="", changed_files=[], error="", failure_classification="")

    result = svc._dispatch_opencode_durable_single(
        task_id=a.tid, run=run, lease=a.lease, executor=SimpleNamespace(execute_role_prepared=execute_role),
        prepared=SimpleNamespace(worktree=a.wt), workspace_root=str(a.root),
        idempotency_key=op["idempotency_key"], request_digest=op["request_digest"])
    assert result.success and calls == [a.wt], result
    # Observe a dead worker beyond its durable lease; keep the claim unexpired so
    # generic stale-claim retirement cannot make this test pass.
    a.store._conn.execute("UPDATE durable_runs SET lease_expiry_ms=1")
    assert a.store.get_task(a.tid).status == "READY_FOR_REVIEW"
    assert a.store._get_durable_run(run.run_id).accepted_checkpoint == "POST_VALIDATION"
    assert a.store._conn.execute("SELECT status FROM platform_coordinator_claims").fetchone()[0] == "ACTIVE"


def _published_rows(a):
    # Claim, reservation, window, receipts and goal status may change. The
    # producer's result and evidence must be left byte-for-byte as published.
    return {
        table: [tuple(row) for row in a.store._conn.execute("SELECT * FROM " + table)]
        for table in ("tasks", "task_events", "task_changed_files", "task_evidence",
                      "durable_runs", "durable_checkpoint_history", "durable_external_operations",
                      "task_usage_observations")
    }


@pytest.mark.parametrize("active", [False, True], ids=["hygiene", "checked_once"], indirect=True)
def test_once_settlement_does_not_mark_a_new_revision_complete(active, monkeypatch):
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.run_store import TaskStore

    a = active
    _published_success(a)
    monkeypatch.setattr(local_drafts, "_host_exited", lambda owner: owner == a.owner)
    second = TaskStore(a.store.db_path)
    other = PlatformControlStore(second)
    original = a.control.list_goal_tasks
    amended = []

    def while_projecting(goal_id):
        links = original(goal_id)
        if not amended and not a.store._conn.in_transaction:
            # The old success has settled. The UI observes it and the user
            # edits the Goal before this connection projects the old links.
            resolved = other.refresh_goal_status(goal_id)
            assert resolved.status == "COMPLETED"
            amended.append(other.amend_goal(goal_id, expected_revision=resolved.revision, objective="Next edit"))
        return links

    monkeypatch.setattr(a.control, "list_goal_tasks", while_projecting)
    try:
        assert local_drafts.recover_desktop_drafts(a.control, a.root) == (a.tid,)
        assert len(amended) == 1
        current = other.get_goal(a.goal.id)
        assert (current.revision, current.status) == (amended[0].revision, "DRAFT")
        assert current == amended[0]
    finally:
        second._conn.close()


@pytest.mark.parametrize("cause", ["changed_tree", "changed_plan", "missing_proof", "extra_proof", "failed_proof",
                                   "wrong_contract", "unknown_operation"])
def test_checked_once_requires_current_approval_and_exact_validated_tree(setup, tmp_path, monkeypatch, cause):
    from reverse_agent.platform_v1.functional_validation import functional_evidence

    a = _active(setup, tmp_path, monkeypatch, checked=True)
    _published_success(a)
    assert functional_evidence(a.store.get_task(a.tid))["verified"]
    conn = a.store._conn
    if cause == "changed_tree":
        (a.wt / "original.txt").write_bytes(b"edited after the check\n")
    else:
        changes = {
            "changed_plan": "UPDATE platform_goals SET plan_markdown='different'",
            "missing_proof": "UPDATE task_evidence SET category='Other' WHERE category='FunctionalValidation'",
            "failed_proof": "UPDATE task_evidence SET status='FAILED' WHERE category='FunctionalValidation'",
            "extra_proof": ("INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) "
                            "SELECT 'extra',task_id,category,label,value,status,detail,raw_json_digest "
                            "FROM task_evidence WHERE category='FunctionalValidation'"),
            "wrong_contract": "UPDATE task_evidence SET label='old' WHERE category='FunctionalContract'",
            "unknown_operation": "UPDATE durable_external_operations SET state='UNKNOWN'",
        }
        assert conn.execute(changes[cause]).rowcount == 1
    monkeypatch.setattr(local_drafts, "_host_exited", lambda owner: owner == a.owner)
    before = _published_rows(a)
    assert not local_drafts.recover_desktop_drafts(a.control, a.root)
    assert _published_rows(a) == before
    assert conn.execute("SELECT status FROM platform_coordinator_claims").fetchone()[0] == "ACTIVE"
    assert conn.execute("SELECT state FROM platform_budget_reservations").fetchone()[0] == "ACTIVE"
    assert not conn.execute("SELECT 1 FROM platform_operation_receipts "
                            "WHERE reason='coordinator_claim_completed'").fetchone()


@pytest.mark.parametrize("observed", ["missing", "partial", "known_tokens"])
@pytest.mark.parametrize("already_refreshed", [False, True])
@pytest.mark.parametrize("active", [False, True], ids=["hygiene", "checked_once"], indirect=True)
def test_published_success_after_host_exit_settles_existing_once_claim(active, setup, monkeypatch,
                                                                      observed, already_refreshed):
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.functional_validation import functional_evidence
    from reverse_agent.platform_v1.run_store import TaskStore

    a = active
    _published_success(a)
    if observed != "missing":
        task = a.store.get_task(a.tid)
        a.store.append_usage_observation(a.tid, observation_id="native-test-fact", execution_id=task.execution_id,
            role="executor", model_id="gpt-test", provider_id="codex", source_kind="native_summary",
            source_id="mock-native-usage", status="PARTIAL" if observed == "partial" else "OBSERVED",
            input_units=30, output_units=12, cache_read_units=0,
            reasoning_units=0 if observed == "known_tokens" else None,
            cache_write_units=0 if observed == "known_tokens" else None)
    if already_refreshed:
        # The polling desktop detail can publish COMPLETED during the gap.
        assert a.goals.detail(a.goal.id)["status"] == "COMPLETED"
    monkeypatch.setattr(local_drafts, "_host_exited", lambda owner: owner == a.owner)
    other = setup.planned("next-once", "codex", "pinned")
    admission = setup.host._owner_window_admission
    req = admission.card_request([other.id])["request"]
    report = admission.preflight(**req)
    assert not report["ok"] and "owner_window_old_active_claims_hold" in str(report)

    before = _published_rows(a)
    proof = functional_evidence(a.store.get_task(a.tid))
    if a.checked:
        assert proof["verified"] and proof["checks"][0]["test_report"]["accepted"]
    else:
        assert not proof["verified"]  # execution-only success is not functional validation
    monkeypatch.setattr("reverse_agent.platform_v1.functional_validation._run_check",
                        lambda *args, **kw: pytest.fail("recovery must never rerun the approved check"))
    with_reopened = TaskStore(a.store.db_path)
    try:
        reopened = SimpleNamespace(**{**vars(a), "store": with_reopened,
                                     "control": PlatformControlStore(with_reopened)})
        assert a.tid in _reconcile_coordinator(reopened)
        assert a.tid not in _reconcile_coordinator(reopened)
        assert _published_rows(reopened) == before
        assert functional_evidence(reopened.store.get_task(a.tid)) == proof
        row = reopened.store._conn.execute(
            "SELECT c.status,r.state,r.observed_token_units,r.observed_cost_micro_units "
            "FROM platform_coordinator_claims c JOIN platform_budget_reservations r "
            "ON c.task_id=r.task_id AND c.epoch=r.claim_epoch WHERE c.task_id=?", (a.tid,)).fetchone()
        state = "RECONCILED" if observed == "known_tokens" else "UNKNOWN"
        assert tuple(row) == ("COMPLETE", state, 42 if observed == "known_tokens" else None, None)
        assert reopened.store._conn.execute("SELECT COUNT(*) FROM platform_usage_charges").fetchone()[0] == (
            0 if observed == "missing" else 1)
        assert reopened.control.get_goal(a.goal.id).status == "COMPLETED"
        window = reopened.control.get_window(a.window.id)
        assert (window.tasks_started, window.tasks_completed, window.retries_used,
                window.unknown_observation_count, window.status, window.stop_reason) == (
                    1, 1, 0, int(state == "UNKNOWN"), "STOPPED", "once_ended")
        receipts = reopened.store._conn.execute(
            "SELECT result FROM platform_operation_receipts WHERE subject_id=? "
            "AND operation_type='task_execution' AND reason='coordinator_claim_completed'",
            (a.tid,)).fetchall()
        assert [row[0] for row in receipts] == [f"success:{state}"]
        assert git(a.repo, "rev-parse", "HEAD") == a.base
        assert git(a.repo, "status", "--short") == ""
        assert (a.wt / "original.txt").read_bytes() == b"completed edit\n"
        report = admission.preflight(**req)
        assert report["ok"], report
        other_window = admission.admit_from_card(**req, card_digest=report["card_digest"])
        assert other_window.id != window.id
        assert reopened.store.count_tasks() == 2
    finally:
        with_reopened._conn.close()


@pytest.mark.parametrize("cause", ["alive", "lease_live", "foreign_owner", "wrong_epoch", "pending_op",
                                   "unknown_op", "foreign_op", "wrong_operation_key", "wrong_idempotency_key",
                                   "extra_op", "wrong_execution", "missing_event", "wrong_event", "duplicate_event",
                                   "wrong_validation", "checkpoint_missing", "checkpoint_receipt_missing",
                                   "different_worktree", "wrong_revision", "wrong_scope", "extra_goal_link",
                                   "paused_checkpoint", "paused_window", "held_task", "foreign_usage"])
def test_unproven_published_success_is_not_settled(active, monkeypatch, cause):
    a = active
    _published_success(a)
    monkeypatch.setattr(local_drafts, "_host_exited", lambda owner: cause != "alive" and owner == a.owner)
    updates = {
        "lease_live": ("UPDATE durable_runs SET lease_expiry_ms=9999999999999", ()),
        "foreign_owner": ("UPDATE durable_runs SET lease_owner='someone-else'", ()),
        "wrong_epoch": ("UPDATE durable_runs SET lease_epoch=lease_epoch+1", ()),
        "pending_op": ("UPDATE durable_external_operations SET state='PENDING'", ()),
        "unknown_op": ("UPDATE durable_external_operations SET state='UNKNOWN'", ()),
        "foreign_op": ("UPDATE durable_external_operations SET external_operation_id='foreign'", ()),
        "wrong_operation_key": ("UPDATE durable_external_operations SET operation_key='other'", ()),
        "wrong_idempotency_key": ("UPDATE durable_external_operations SET idempotency_key='other'", ()),
        "extra_op": ("INSERT INTO durable_external_operations (operation_id,run_id,task_id,operation_key,"
                     "idempotency_key,request_digest,created_at,updated_at) "
                     "SELECT 'extra-op',run_id,task_id,'other','other','digest',created_at,updated_at "
                     "FROM durable_external_operations", ()),
        "wrong_execution": ("UPDATE durable_runs SET execution_id='different'", ()),
        "missing_event": ("DELETE FROM task_events WHERE type='VALIDATED'", ()),
        "wrong_event": ("UPDATE task_events SET metadata='{}' WHERE type='VALIDATED'", ()),
        "duplicate_event": ("INSERT INTO task_events (id,task_id,type,timestamp,title,description,raw_log,metadata) "
                            "SELECT 'extra-event',task_id,type,timestamp,title,description,raw_log,metadata "
                            "FROM task_events WHERE type='VALIDATED'", ()),
        "wrong_validation": ("UPDATE durable_runs SET validation_exit_code=1", ()),
        "checkpoint_missing": ("UPDATE durable_runs SET accepted_checkpoint='POST_CODER'", ()),
        "checkpoint_receipt_missing": ("DELETE FROM durable_checkpoint_history WHERE checkpoint_name='POST_VALIDATION'", ()),
        "different_worktree": ("UPDATE durable_runs SET worktree_path=?", (str(a.repo),)),
        "wrong_revision": ("UPDATE platform_goals SET revision=revision+1", ()),
        "wrong_scope": ("UPDATE platform_operation_receipts SET evidence_json='{}' "
                        "WHERE operation_type='owner_window_admission'", ()),
        "paused_checkpoint": ("INSERT INTO quota_partial_checkpoints "
                              "(checkpoint_id, run_id, request_epoch, state) VALUES ('other', ?, ?, 'PAUSED')",
                              (a.lease.run_id, a.lease.epoch)),
        "paused_window": ("UPDATE platform_autonomous_windows SET status='PAUSED'", ()),
    }
    if cause in updates:
        a.store._conn.execute(*updates[cause])
    if cause == "extra_goal_link":
        task = a.store.create_task(title="extra", repository="owner/repo", executor_kind="codex", binding_ref="pinned")
        a.store._conn.execute("INSERT INTO platform_goal_task_links "
            "(goal_id,goal_revision,plan_task_id,task_id,dependencies_json,seq) "
            "SELECT goal_id,goal_revision,'conflict-repair:foreign',?,'[]',1 FROM platform_goal_task_links "
            "WHERE task_id=?", (task.id, a.tid))
    if cause == "held_task":
        # A persisted isolation receipt holds this task even if it later looks terminal.
        from reverse_agent.platform_v1.control_store import canonical_json
        receipt = a.control.append_receipt(window_id=a.window.id, operation_type="native_goal_admission",
            capability="execute_task", repository=a.goal.repository, subject_id="isolated", decision="allowed",
            reason="isolation fixture", input_payload={})
        a.store._conn.execute("UPDATE platform_operation_receipts SET confirmation_mode='NATIVE_OWNER',"
                              "evidence_json=? WHERE id=?",
                              (canonical_json({"unknown_claim_isolation": {"snapshot": {
                                  "claims": [{"claim": {"task_id": a.tid}}]}}}), receipt.id))
        from reverse_agent.platform_v1.unknown_claim_isolation import held_task
        assert held_task(a.store._conn, a.tid)
    if cause == "foreign_usage":
        a.store.append_usage_observation(a.tid, observation_id="foreign", execution_id="foreign",
            role="executor", model_id="gpt-test", provider_id="codex", source_kind="native_summary",
            source_id="other", status="UNKNOWN")
    before = _published_rows(a)
    assert a.tid not in _reconcile_coordinator(a)
    assert _published_rows(a) == before
    assert a.store._conn.execute("SELECT status FROM platform_coordinator_claims").fetchone()[0] == "ACTIVE"
    assert a.control.get_window(a.window.id).tasks_completed == 0
    assert a.store._conn.execute("SELECT COUNT(*) FROM platform_operation_receipts "
                                 "WHERE reason='coordinator_claim_completed'").fetchone()[0] == 0


def test_published_success_rechecks_the_claim_after_exit_observation(active, monkeypatch):
    a = active
    _published_success(a)

    def exited(owner):
        # A competing writer changed the observed claim before this recovery's
        # transaction. The old host's exit does not authorize settling the new epoch.
        a.store._conn.execute("UPDATE platform_coordinator_claims SET epoch=2")
        return owner == a.owner

    monkeypatch.setattr(local_drafts, "_host_exited", exited)
    assert a.tid not in _reconcile_coordinator(a)
    assert tuple(a.store._conn.execute("SELECT status,epoch FROM platform_coordinator_claims").fetchone()) == (
        "ACTIVE", 2)
    assert a.control.get_window(a.window.id).tasks_completed == 0


def test_published_success_settlement_rolls_back_if_storage_fails(active, monkeypatch):
    a = active
    _published_success(a)
    monkeypatch.setattr(local_drafts, "_host_exited", lambda owner: owner == a.owner)
    before = _published_rows(a)
    a.store._conn.execute("CREATE TEMP TRIGGER reject_settle BEFORE UPDATE OF state ON platform_budget_reservations "
                          "BEGIN SELECT RAISE(ABORT, 'temporary storage failure'); END")
    assert a.tid not in _reconcile_coordinator(a)
    assert _published_rows(a) == before
    assert a.store._conn.execute("SELECT status FROM platform_coordinator_claims").fetchone()[0] == "ACTIVE"
    assert a.control.get_window(a.window.id).tasks_completed == 0
    assert a.store._conn.execute("SELECT COUNT(*) FROM platform_operation_receipts "
                                 "WHERE reason='coordinator_claim_completed'").fetchone()[0] == 0
    a.store._conn.execute("DROP TRIGGER reject_settle")
    assert a.tid in _reconcile_coordinator(a)
    assert a.tid not in _reconcile_coordinator(a)
    assert _published_rows(a) == before
    assert a.store._conn.execute("SELECT status FROM platform_coordinator_claims").fetchone()[0] == "COMPLETE"
