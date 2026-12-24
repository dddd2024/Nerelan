"""A local desktop exit never grants a second dispatch."""
from types import SimpleNamespace
import os
import pytest

from test_owner_window import setup
from test_task_diff import git
from reverse_agent.platform_v1 import goal_service, local_drafts, owner_window
from reverse_agent.platform_v1.repository_preparation import prepare_linked_worktree
from reverse_agent.platform_v1.repository_workspace import register_project_workspace
from reverse_agent.platform_v1.run_store import TaskStoreError


@pytest.fixture
def active(setup, tmp_path, monkeypatch):
    repo = tmp_path / "project"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "local@nerelan.invalid")
    git(repo, "config", "user.name", "Nerelan")
    (repo / "original.txt").write_bytes(b"base\n")
    git(repo, "add", "original.txt")
    git(repo, "commit", "-m", "base")
    base = git(repo, "rev-parse", "HEAD")
    for module in (owner_window, goal_service):
        monkeypatch.setattr(module, "repository_base", lambda _: base)
    registry = tmp_path / "projects.json"
    register_project_workspace(registry, repository="owner/repo", repo_dir=repo, mode="local")
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(registry))
    monkeypatch.setenv("REVERSE_AGENT_TRUSTED_CLIENT_UI", "1")
    control, goals = setup.host._control_store, setup.host._goal_service
    store = setup.db
    goal = goals.create({"objective": "Finish my partially edited report", "repository": "owner/repo",
                         "idempotency_key": "exit-test", "executor_kind": "codex", "binding_ref": "pinned",
                         "orchestration_mode": "single"})
    goals.plan(goal.id, expected_revision=1)
    admission = setup.host._owner_window_admission
    req = admission.card_request([goal.id])["request"]
    window = admission.admit_from_card(**req, card_digest=admission.preflight(**req)["card_digest"])
    tid = control.list_goal_tasks(goal.id)[0]["task_id"]
    task = store.get_task(tid)
    owner = "coordinator-12345-abcdef00"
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
    store._record_external_operation(operation_key="single-exec-" + tid, idempotency_key="exec-once",
        request_digest="digest", run_id=lease.run_id, task_id=tid, owner=owner, epoch=lease.epoch)
    (wt / "partial.txt").write_bytes(b"half written\n")
    return SimpleNamespace(control=control, goals=goals, goal=goal, tid=tid, store=store, window=window, owner=owner,
                           root=root, repo=repo, wt=wt, base=base, epoch=epoch, lease=lease)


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
