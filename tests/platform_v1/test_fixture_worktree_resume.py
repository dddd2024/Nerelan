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
        if scenario == "functional_contract":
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
