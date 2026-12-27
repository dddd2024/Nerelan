"""A durable fixture's accepted result must be validated in its own checkout."""

import subprocess
import time
from pathlib import Path

import pytest

from reverse_agent.platform_v1.durable_execution import (
    DurableExecutionService,
    DurableResumeError,
    _CrashSimulated,
    reset_crash_seam,
    set_crash_after_checkpoint,
)
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.task_runtime import ExecutorRouter, LocalValidationRunner


def _git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=Fixture Test", "-c", "user.email=fixture@example.invalid", *args],
        cwd=cwd, check=True, capture_output=True,
    )


def _service(store, router=None):
    return DurableExecutionService(
        store=store, router=router or ExecutorRouter(),
        execution_authority_sha="fixture-authority", planning_sha="fixture-planning",
    )


@pytest.mark.parametrize(("checkpoint", "scenario"), [
    ("POST_PLANNER", "non_git"),
    ("POST_CODER", "non_git"),
    ("POST_REVIEWER", "non_git"),
    ("POST_REVIEWER", "unrelated_git"),
    ("POST_REVIEWER", "missing_checkout"),
    ("POST_REVIEWER", "different_head"),
    ("POST_REVIEWER", "redirected_checkout"),
    ("POST_REVIEWER", "legacy_no_identity"),
])
def test_resume_validates_only_the_bound_fixture_checkout(
    tmp_path, monkeypatch, checkpoint, scenario,
):
    db_path = str(tmp_path / "tasks.sqlite3")
    store = TaskStore(db_path)
    task = store.create_task(title="Modify the fixture", executor_kind="deterministic_fixture")
    workspace_root = tmp_path / "workspaces"
    checkout = workspace_root / task.id
    try:
        set_crash_after_checkpoint(checkpoint)
        with pytest.raises(_CrashSimulated):
            _service(store).execute_durable_single(
                task.id, workspace_root=str(workspace_root), lease_owner="before-crash",
            )
    finally:
        reset_crash_seam()

    contents = (checkout / "fixture.txt").read_bytes()
    [row] = store._conn.execute("SELECT run_id FROM durable_runs WHERE task_id=?", (task.id,))
    run = store._get_durable_run(row["run_id"])
    assert run.accepted_checkpoint == checkpoint
    assert Path(run.worktree_path) == checkout
    assert run.worktree_head_sha
    # Exercise normal lease recovery without a wall-clock sleep.
    now_ms = max(int(time.time() * 1000), run.lease_expiry_ms + 1)
    store._conn.close()

    restart_cwd = tmp_path / "operator"
    restart_cwd.mkdir()
    expected_error = ""
    if scenario == "unrelated_git":
        _git(restart_cwd, "init", "-q")
        _git(restart_cwd, "commit", "--allow-empty", "-qm", "Unrelated starting point")
    elif scenario == "missing_checkout":
        checkout.rename(tmp_path / "moved-checkout")
        expected_error = "worktree_not_found:"
    elif scenario == "redirected_checkout":
        import shutil
        other = tmp_path / "same-head-copy"
        shutil.copytree(checkout, other)
        checkout.rename(tmp_path / "original")
        try:
            checkout.symlink_to(other, target_is_directory=True)
        except OSError:
            pytest.skip("directory symlinks unavailable")
        expected_error = "fixture_worktree_path_mismatch:"
    elif scenario == "different_head":
        _git(checkout, "commit", "--allow-empty", "-qm", "Different checkout HEAD")
        expected_error = "fixture_worktree_head_mismatch:"
    monkeypatch.chdir(restart_cwd)

    reopened = TaskStore(db_path)
    try:
        _service(reopened).reconcile_expired_runs(now_ms=now_ms, max_age_ms=1000)
        assert reopened.get_task(task.id).status == "INTERRUPTED"
        if scenario == "legacy_no_identity":
            with reopened._conn:
                reopened._conn.execute(
                    "UPDATE durable_runs SET worktree_path='',worktree_head_sha='' WHERE run_id=?",
                    (run.run_id,),
                )
            expected_error = "fixture_worktree_identity_missing:"

        def no_executor(**_kwargs):
            pytest.fail("an accepted fixture must not be dispatched again")

        router = ExecutorRouter()
        router.replace("deterministic_fixture", no_executor)
        resolution = _service(reopened, router)

        original_run = LocalValidationRunner.run
        validation_roots = []

        def record_validation(self, **kwargs):
            validation_roots.append(Path(kwargs["cwd"]).resolve())
            return original_run(self, **kwargs)

        monkeypatch.setattr(LocalValidationRunner, "run", record_validation)
        def validates_resume(event):
            return event.title == "Durable single execution validated (resume)"

        if expected_error:
            with pytest.raises(DurableResumeError, match=expected_error):
                resolution.resume_single(task.id, lease_owner="after-crash")
            assert not validation_roots
            assert reopened.get_task(task.id).status == "INTERRUPTED"
            assert not any(map(validates_resume, reopened.get_events(task.id)))
        else:
            outcome = resolution.resume_single(task.id, lease_owner="after-crash")
            assert outcome.success and outcome.validation_exit_code == 0
            assert reopened.get_task(task.id).status == "READY_FOR_REVIEW_FIXTURE"
            assert validation_roots == [checkout]
            assert (checkout / "fixture.txt").read_bytes() == contents
            [change] = reopened._conn.execute(
                "SELECT path FROM task_changed_files WHERE task_id=?", (task.id,),
            )
            assert change["path"] == "fixture.txt"
            assert sum(map(validates_resume, reopened.get_events(task.id))) == 1
    finally:
        reopened._conn.close()


@pytest.mark.parametrize(("scenario", "expected_error"), [
    ("existing", ""),
    ("removed", ""),
    ("failed_validation", "fixture_post_validation_receipt_invalid:"),
    ("wrong_execution", "fixture_post_validation_receipt_invalid:"),
    ("wrong_command", "fixture_post_validation_receipt_invalid:"),
    ("missing_digest", "fixture_post_validation_receipt_invalid:"),
    ("live_lease", "durable_run_lease_live:"),
    ("wrong_authority", "authority_sha_mismatch:"),
    ("functional_contract", "worktree_not_found:"),
    ("functional_no_identity", "fixture_worktree_identity_missing:"),
])
def test_post_validation_fixture_receipt_is_read_only(
    tmp_path, monkeypatch, scenario, expected_error,
):
    from contextlib import closing
    from types import SimpleNamespace

    from reverse_agent.platform_v1.functional_validation import freeze_contract

    db_path = str(tmp_path / "tasks.sqlite3")
    workspace_root = tmp_path / "workspaces"
    store = TaskStore(db_path)
    with closing(store._conn):
        task = store.create_task(
            title="Modify the fixture", repository="owner/example",
            executor_kind="deterministic_fixture",
        )
        checkout = workspace_root / task.id
        if scenario in {"functional_contract", "functional_no_identity"}:
            freeze_contract(
                store, task, base_commit="a" * 40,
                goal=SimpleNamespace(id="test-goal", revision=1, artifact_digest="b" * 64),
                plan_task=SimpleNamespace(id="T001", capability="execute_task", validation_checks=(
                    {"profile_id": "python_pytest", "working_directory": "."},
                )),
            )
        try:
            set_crash_after_checkpoint("POST_VALIDATION")
            with pytest.raises(_CrashSimulated):
                _service(store).execute_durable_single(
                    task.id, workspace_root=str(workspace_root), lease_owner="before-crash",
                )
        finally:
            reset_crash_seam()
        [row] = store._conn.execute("SELECT run_id FROM durable_runs WHERE task_id=?", (task.id,))
        run = store._get_durable_run(row["run_id"])
        assert run.accepted_checkpoint == "POST_VALIDATION"
        now_ms = max(int(time.time() * 1000), run.lease_expiry_ms + 1)

    if scenario in {"removed", "functional_contract"}:
        checkout.rename(tmp_path / "removed-checkout")
    reopened = TaskStore(db_path)
    with closing(reopened._conn):
        _service(reopened).reconcile_expired_runs(now_ms=now_ms, max_age_ms=1000)
        before = reopened.get_task(task.id)
        assert before.status == "INTERRUPTED"
        malformed = {
            "failed_validation": ("validation_exit_code", 1),
            "wrong_execution": ("execution_id", "different-execution"),
            "wrong_command": ("validation_command_id", "git_status_porcelain"),
            "missing_digest": ("validation_output_digest", ""),
            "wrong_authority": ("execution_authority_sha", "different-authority"),
        }
        if scenario in malformed:
            column, value = malformed[scenario]
            with reopened._conn:
                reopened._conn.execute(f"UPDATE durable_runs SET {column}=? WHERE run_id=?", (value, run.run_id))
        if scenario == "functional_no_identity":
            with reopened._conn:
                reopened._conn.execute(
                    "UPDATE durable_runs SET worktree_path='',worktree_head_sha='' WHERE run_id=?",
                    (run.run_id,),
                )
        if scenario == "live_lease":
            with reopened._conn:
                reopened._conn.execute(
                    "UPDATE durable_runs SET lease_owner=?, lease_expiry_ms=? WHERE run_id=?",
                    ("still-live", now_ms + 60_000, run.run_id),
                )
        before_run = reopened._get_durable_run(run.run_id)
        changes = reopened._conn.total_changes
        events = reopened.get_events(task.id)

        def no_validation_or_dispatch(*_args, **_kwargs):
            pytest.fail("an already accepted validation receipt must not run work again")

        router = ExecutorRouter()
        router.replace("deterministic_fixture", no_validation_or_dispatch)
        monkeypatch.setattr(LocalValidationRunner, "run", no_validation_or_dispatch)
        service = _service(reopened, router)
        if expected_error:
            with pytest.raises(DurableResumeError, match=expected_error):
                service.resume_single(task.id, lease_owner="after-crash")
        else:
            receipt = service.resume_single(task.id, lease_owner="after-crash")
            assert receipt.success and receipt.validation_exit_code == 0
            assert receipt.validation_command_id == "git_diff_check"
            assert receipt.execution_id == task.execution_id
        assert reopened._conn.total_changes == changes
        assert reopened.get_task(task.id) == before
        assert reopened.get_events(task.id) == events
        assert vars(reopened._get_durable_run(run.run_id)) == vars(before_run)


@pytest.mark.parametrize("checkout", [
    "none", "unclaimed", "wrong_root", "not_a_checkout", "missing",
    "fenced_event", "conflicting_result", "conflicting_events",
])
def test_fixture_dispatch_binds_only_the_claimed_task_checkout(tmp_path, monkeypatch, checkout):
    from reverse_agent.platform_v1.task_execution import TaskExecutionError
    from reverse_agent.platform_v1.task_runtime import ExecutorResult

    store = TaskStore(str(tmp_path / "tasks.sqlite3"))
    task = store.create_task(title="Fixture result", executor_kind="deterministic_fixture")
    root = tmp_path / "workspaces"
    child = root / task.id
    child.mkdir(parents=True)
    reported = ""
    if checkout == "wrong_root":
        elsewhere = tmp_path / "unrelated"
        elsewhere.mkdir()
        _git(elsewhere, "init", "-q")
        _git(elsewhere, "commit", "--allow-empty", "-qm", "Unrelated checkout")
        reported = str(elsewhere)
    elif checkout == "not_a_checkout":
        # Git can resolve the parent repository's HEAD from this child.
        # That does not make the child a real task checkout.
        _git(root, "init", "-q")
        _git(root, "commit", "--allow-empty", "-qm", "Ancestor checkout")
        reported = str(child)
    elif checkout == "missing":
        child.rmdir()
        reported = str(child)
    elif checkout in {"unclaimed", "fenced_event", "conflicting_result", "conflicting_events"}:
        # A coincidental checkout is not the fixture's own workspace.
        _git(child, "init", "-q")
        _git(child, "commit", "--allow-empty", "-qm", "Task checkout")
        if checkout == "conflicting_result":
            reported = str(tmp_path / "elsewhere")
    else:
        child.rmdir()

    class InProcessFixture:
        def execute(self, task_id, _store, *, event_callback, **_kwargs):
            if checkout in {"fenced_event", "conflicting_result", "conflicting_events"}:
                if checkout == "conflicting_events":
                    event_callback(task_id, {"type": "WORKSPACE_READY",
                                             "metadata": {"workspace": str(tmp_path / "elsewhere")}})
                event_callback(task_id, {"type": "WORKSPACE_READY", "metadata": {"workspace": str(child)}})
            return ExecutorResult(
                success=True, validation_exit_code=0, validation_command_id="git_diff_check",
                validation_output_digest="synthetic-fixture", validation_output_summary="ok",
                workspace=reported, execution_id=task.execution_id,
            )

    def no_host_validation(*_args, **_kwargs):
        pytest.fail("the stub does not authorize validation against the process checkout")

    router = ExecutorRouter()
    router.replace("deterministic_fixture", lambda **_: InProcessFixture())
    service = _service(store, router)
    monkeypatch.setattr(LocalValidationRunner, "run", no_host_validation)
    rejected = bool(reported) or checkout == "conflicting_events"
    try:
        if rejected:
            with pytest.raises(TaskExecutionError, match="fixture_worktree_identity_missing:"):
                service.execute_durable_single(task.id, workspace_root=str(root), lease_owner="fixture")
        else:
            outcome = service.execute_durable_single(task.id, workspace_root=str(root), lease_owner="fixture")
            assert outcome.success
            assert store.get_task(task.id).status == "READY_FOR_REVIEW_FIXTURE"
        [row] = store._conn.execute("SELECT run_id FROM durable_runs WHERE task_id=?", (task.id,))
        run = store._get_durable_run(row["run_id"])
        assert run.accepted_checkpoint == ("PRE_PLANNER" if rejected else "POST_VALIDATION")
        if checkout == "fenced_event":
            assert Path(run.worktree_path) == child
            assert run.worktree_head_sha
        else:
            assert not run.worktree_path and not run.worktree_head_sha
    finally:
        store._conn.close()


def test_interrupted_workspace_free_fixture_cannot_adopt_operator_checkout(tmp_path, monkeypatch):
    from reverse_agent.platform_v1.task_runtime import ExecutorResult

    store = TaskStore(str(tmp_path / "tasks.sqlite3"))
    task = store.create_task(title="Fixture result", executor_kind="deterministic_fixture")
    root = tmp_path / "workspaces"
    caller = tmp_path / "operator"
    caller.mkdir()
    _git(caller, "init", "-q")
    _git(caller, "commit", "--allow-empty", "-qm", "Operator checkout")

    calls = []

    class InProcessFixture:
        def execute(self, *_args, **_kwargs):
            calls.append(task.id)
            return ExecutorResult(
                success=True, validation_exit_code=0, validation_command_id="git_diff_check",
                validation_output_digest="synthetic-fixture", validation_output_summary="ok",
                execution_id=task.execution_id,
            )

    router = ExecutorRouter()
    router.replace("deterministic_fixture", lambda **_: InProcessFixture())
    service = _service(store, router)
    try:
        set_crash_after_checkpoint("POST_REVIEWER")
        try:
            with pytest.raises(_CrashSimulated):
                service.execute_durable_single(task.id, workspace_root=str(root), lease_owner="fixture")
        finally:
            reset_crash_seam()
        [row] = store._conn.execute("SELECT run_id FROM durable_runs WHERE task_id=?", (task.id,))
        run = store._get_durable_run(row["run_id"])
        assert not run.worktree_path and not run.worktree_head_sha
        service.reconcile_expired_runs(now_ms=run.lease_expiry_ms + 1, max_age_ms=1000)
        assert store.get_task(task.id).status == "INTERRUPTED"

        monkeypatch.chdir(caller)

        def no_host_validation(*_args, **_kwargs):
            pytest.fail("fixture without persisted identity must not fall back to caller")

        monkeypatch.setattr(LocalValidationRunner, "run", no_host_validation)
        for supplied in ("", str(caller)):
            with pytest.raises(DurableResumeError, match="fixture_worktree_identity_missing:"):
                service.resume_single(task.id, workspace_root=supplied, lease_owner="restart")
        assert calls == [task.id]
        assert store.get_task(task.id).status == "INTERRUPTED"
    finally:
        store._conn.close()


@pytest.mark.parametrize("start", ["first", "resume_pre_planner"])
@pytest.mark.parametrize("claim", ["none", "missing", "empty", "non_string", "files_only", "bad_path"])
def test_fixture_never_adopts_a_stale_checkout(tmp_path, monkeypatch, start, claim):
    from reverse_agent.platform_v1.run_store import TaskStoreError
    from reverse_agent.platform_v1.task_execution import TaskExecutionError
    from reverse_agent.platform_v1.task_runtime import ExecutorResult

    store = TaskStore(str(tmp_path / "tasks.sqlite3"))
    task = store.create_task(title="Fixture result", executor_kind="deterministic_fixture")
    root = tmp_path / "workspaces"
    child = root / task.id
    child.mkdir(parents=True)
    _git(child, "init", "-q")
    _git(child, "commit", "--allow-empty", "-qm", "Checkout from another attempt")
    stale = child / "stale.txt"
    stale.write_text("belongs to another attempt\n", encoding="utf-8")

    calls = []
    validations = []
    original_run = LocalValidationRunner.run

    class InProcessFixture:
        def execute(self, task_id, _store, *, event_callback, **_kwargs):
            calls.append(task_id)
            if claim in {"missing", "empty", "non_string"}:
                metadata = {"workspace": ""} if claim == "empty" else (
                    {"workspace": 17} if claim == "non_string" else {}
                )
                event_callback(task_id, {"type": "WORKSPACE_READY", "metadata": metadata})
            files = ([{"path": "stale.txt", "status": "added", "additions": 1,
                       "deletions": 0, "diff_digest": "a" * 64}] if claim == "files_only" else [])
            return ExecutorResult(
                success=True, validation_exit_code=0, validation_command_id="git_diff_check",
                validation_output_digest="a" * 64, validation_output_summary="ok",
                changed_files=files, execution_id=task.execution_id,
                workspace="invalid\x00path" if claim == "bad_path" else "",
            )

    def track_validation(self, **kwargs):
        validations.append(kwargs["cwd"])
        return original_run(self, **kwargs)

    router = ExecutorRouter()
    router.replace("deterministic_fixture", lambda **_: InProcessFixture())
    service = _service(store, router)
    monkeypatch.setattr(LocalValidationRunner, "run", track_validation)
    try:
        def execute():
            if start == "first":
                return service.execute_durable_single(task.id, workspace_root=str(root), lease_owner="before")
            return service.resume_single(task.id, workspace_root=str(root), lease_owner="after")

        if start == "resume_pre_planner":
            set_crash_after_checkpoint("PRE_PLANNER")
            try:
                with pytest.raises(_CrashSimulated):
                    service.execute_durable_single(task.id, workspace_root=str(root), lease_owner="before")
            finally:
                reset_crash_seam()
            assert not calls
            assert store._conn.execute("SELECT COUNT(*) FROM durable_external_operations").fetchone()[0] == 0
            [row] = store._conn.execute("SELECT run_id FROM durable_runs WHERE task_id=?", (task.id,))
            run = store._get_durable_run(row["run_id"])
            assert run.accepted_checkpoint == "PRE_PLANNER"
            assert run.lease_owner == "before" and run.lease_expiry_ms > 0
            assert len(service.reconcile_expired_runs(now_ms=run.lease_expiry_ms + 1, max_age_ms=1000)) == 1
            assert store.get_task(task.id).status == "INTERRUPTED"
            crash_run_id = run.run_id
            crash_epoch = run.lease_epoch

        if claim == "none":
            assert execute().success
        else:
            with pytest.raises(TaskExecutionError, match="fixture_worktree_identity_missing:"):
                execute()
        [row] = store._conn.execute("SELECT run_id FROM durable_runs WHERE task_id=?", (task.id,))
        run = store._get_durable_run(row["run_id"])
        assert run.accepted_checkpoint == ("POST_VALIDATION" if claim == "none" else "PRE_PLANNER")
        assert not run.worktree_path and not run.worktree_head_sha
        if start == "resume_pre_planner":
            assert run.run_id == crash_run_id and run.lease_epoch == crash_epoch + 1
        if claim == "none":
            assert store.get_task(task.id).status == "READY_FOR_REVIEW_FIXTURE"
        else:
            final = store.get_task(task.id)
            assert (final.status, final.failure_classification) == ("FAILED", "executor_dispatch_failed")
            assert not final.validation_command_id and final.validation_exit_code == -1
            assert not run.validation_command_id and not run.validation_output_digest
            assert not run.lease_owner and run.lease_expiry_ms == 0
            assert service.checkpoint_sequence(run.run_id) == ("PRE_PLANNER",)
            [receipt] = store._conn.execute(
                "SELECT run_id, state FROM durable_external_operations WHERE task_id=?", (task.id,),
            )
            assert receipt["run_id"] == run.run_id and receipt["state"] == "SUCCESS"
            # SUCCESS is the dispatch journal receipt, not acceptance of its result.
            changes = store._conn.total_changes
            assert service.reconcile_expired_runs(now_ms=int(time.time() * 1000) + 60_000) == ()
            with pytest.raises(DurableResumeError, match="no_active_durable_run:"):
                service.resume_single(task.id, workspace_root=str(root), lease_owner="repeat")
            with pytest.raises(TaskStoreError, match="durable_claim_task_not_active:"):
                service.execute_durable_single(task.id, workspace_root=str(root), lease_owner="repeat")
            assert store.get_task(task.id) == final
            assert vars(store._get_durable_run(run.run_id)) == vars(run)
            assert store._conn.total_changes == changes
        assert not validations
        assert calls == [task.id]
        assert stale.read_text(encoding="utf-8") == "belongs to another attempt\n"
    finally:
        store._conn.close()


def test_resumed_first_fixture_dispatch_revalidates_and_collects_bound_checkout(tmp_path, monkeypatch):
    from dataclasses import replace

    from reverse_agent.platform_v1.task_runtime import DeterministicFixtureExecutor

    store = TaskStore(str(tmp_path / "tasks.sqlite3"))
    task = store.create_task(title="Real fixture checkout", executor_kind="deterministic_fixture")
    root = tmp_path / "workspaces"
    observed = []
    original_run = LocalValidationRunner.run

    class FixtureWithoutChangedFileReceipt(DeterministicFixtureExecutor):
        def execute(self, *args, **kwargs):
            return replace(super().execute(*args, **kwargs), changed_files=[])

    def record_validation(self, **kwargs):
        observed.append(Path(kwargs["cwd"]).resolve())
        return original_run(self, **kwargs)

    router = ExecutorRouter()
    router.replace("deterministic_fixture", lambda **_: FixtureWithoutChangedFileReceipt())
    service = _service(store, router)
    monkeypatch.setattr(LocalValidationRunner, "run", record_validation)
    try:
        set_crash_after_checkpoint("PRE_PLANNER")
        try:
            with pytest.raises(_CrashSimulated):
                service.execute_durable_single(task.id, workspace_root=str(root), lease_owner="before")
        finally:
            reset_crash_seam()
        assert not observed
        [row] = store._conn.execute("SELECT run_id FROM durable_runs WHERE task_id=?", (task.id,))
        run = store._get_durable_run(row["run_id"])
        assert len(service.reconcile_expired_runs(now_ms=run.lease_expiry_ms + 1, max_age_ms=1000)) == 1
        outcome = service.resume_single(task.id, workspace_root=str(root), lease_owner="after")
        assert outcome.success and outcome.execution_id == task.execution_id
        assert store.get_task(task.id).status == "READY_FOR_REVIEW_FIXTURE"
        checkout = root / task.id
        assert observed == [checkout, checkout]
        after = store._get_durable_run(run.run_id)
        assert Path(after.worktree_path) == checkout and after.accepted_checkpoint == "POST_VALIDATION"
        [file] = store._conn.execute("SELECT path FROM task_changed_files WHERE task_id=?", (task.id,))
        assert file["path"] == "fixture.txt"
    finally:
        store._conn.close()


@pytest.mark.parametrize("checkpoint", ["PRE_PLANNER", "POST_VALIDATION"])
def test_checkout_free_fixture_resume_checks_artifact_before_lease(tmp_path, checkpoint):
    from contextlib import closing

    store = TaskStore(str(tmp_path / "tasks.db"))
    with closing(store._conn):
        task = store.create_task(title="Fixture input", executor_kind="deterministic_fixture")
        service = _service(store)
        try:
            set_crash_after_checkpoint(checkpoint)
            with pytest.raises(_CrashSimulated):
                service.execute_durable_single(task.id, workspace_root=str(tmp_path / "work"), lease_owner="first")
        finally:
            reset_crash_seam()
        run_id, expiry = store._conn.execute("SELECT run_id,lease_expiry_ms FROM durable_runs").fetchone()
        service.reconcile_expired_runs(now_ms=expiry + 1, max_age_ms=1000)
        store._conn.execute(
            "INSERT INTO task_evidence (id,task_id,category,label,value,status,detail,raw_json_digest) "
            "VALUES ('bad',?,'ArtifactContract','approved_goal_artifact','bad','APPROVED','not-json','bad')",
            (task.id,),
        )
        store._conn.commit()
        before = store._get_durable_run(run_id)
        with pytest.raises(DurableResumeError, match="artifact_evidence_invalid"):
            service.resume_single(task.id, lease_owner="after")
        assert store.get_task(task.id).status == "INTERRUPTED"
        assert store._get_durable_run(run_id).lease_epoch == before.lease_epoch
