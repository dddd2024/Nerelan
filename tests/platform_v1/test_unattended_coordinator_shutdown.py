from datetime import datetime, timedelta, timezone
import json
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1.autonomy import AutonomyService
from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.goal_service import GoalService
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError
from reverse_agent.platform_v1.task_runtime import ExecutorRouter
from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator


def _ready_fixture(store: TaskStore, task_id: str):
    store.transition_to(task_id, "PREPARING_WORKSPACE")
    store.transition_to(task_id, "RUNNING_FIXTURE")
    store.transition_to(task_id, "VALIDATING")
    store.transition_to(task_id, "READY_FOR_REVIEW_FIXTURE")
    return SimpleNamespace(success=True)


def _runtime_with_one_task(tmp_path, *, task_executor=None, dispatch_permit=None, db_path=":memory:",
                           budget=None):
    store = TaskStore(str(db_path))
    control = PlatformControlStore(store)
    autonomy = AutonomyService(
        control_store=control,
        capabilities=CapabilityRegistry(),
    )
    goals = GoalService(store=store, control_store=control)
    now = datetime.now(timezone.utc)
    window = autonomy.activate(
        {
            "policy_id": "coordinator-shutdown",
            "policy_revision": 1,
            "owner_identity": "owner",
            "starts_at": (now - timedelta(seconds=2)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(),
            "repositories": ["dddd2024/Nerelan"],
            "capabilities": ["execute_task"],
            "max_concurrent_tasks": 1,
            "max_tasks": 2,
            "max_retries": 1,
            "confirmation": "ACTIVATE",
            **(budget or {}),
        }
    )
    goal = goals.create(
        {
            "objective": "Exercise coordinator shutdown lifecycle",
            "repository": "dddd2024/Nerelan",
            "idempotency_key": "coordinator-shutdown-goal",
            "executor_kind": "deterministic_fixture",
            "orchestration_mode": "single",
        }
    )
    goals.plan(
        goal.id,
        expected_revision=1,
        tasks=[
            {
                "id": "T001",
                "title": "shutdown race task",
                "instruction": "exercise the bounded shutdown path",
            }
        ],
    )
    goals.approve(goal.id, expected_revision=1)
    goals.launch(goal.id, expected_revision=1, window_id=window.id)
    task_id = control.list_goal_tasks(goal.id)[0]["task_id"]
    coordinator = UnattendedCoordinator(
        store=store,
        control_store=control,
        autonomy=autonomy,
        router=ExecutorRouter(),
        workspace_root=tmp_path,
        task_executor=task_executor,
        poll_interval=60.0,
        dispatch_permit=dispatch_permit,
    )
    return store, control, coordinator, task_id


def test_idle_start_stop_converges_to_stopped(tmp_path):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(
        control_store=control,
        capabilities=CapabilityRegistry(),
    )
    coordinator = UnattendedCoordinator(
        store=store,
        control_store=control,
        autonomy=autonomy,
        router=ExecutorRouter(),
        workspace_root=tmp_path,
        poll_interval=60.0,
    )

    assert coordinator.status()["lifecycle"] == "STOPPED"
    coordinator.start()
    owned = coordinator._thread
    assert owned is not None
    assert owned.is_alive()
    assert coordinator.status()["lifecycle"] == "RUNNING"

    coordinator.stop(timeout=2.0)

    status = coordinator.status()
    assert status["lifecycle"] == "STOPPED"
    assert status["enabled"] is False
    assert status["accepting_work"] is False
    assert coordinator._thread is None


def test_short_stop_timeout_retains_owned_thread_until_drained_and_blocks_restart(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    store_holder: dict[str, TaskStore] = {}

    def execute(task_id: str):
        entered.set()
        assert release.wait(timeout=5.0)
        return _ready_fixture(store_holder["store"], task_id)

    store, _control, coordinator, _task_id = _runtime_with_one_task(
        tmp_path,
        task_executor=execute,
    )
    store_holder["store"] = store

    coordinator.start()
    assert entered.wait(timeout=5.0)
    owned = coordinator._thread
    assert owned is not None and owned.is_alive()

    coordinator.stop(timeout=0.001)

    status = coordinator.status()
    assert coordinator._thread is owned
    assert owned.is_alive()
    assert status["lifecycle"] == "DRAINING"
    assert status["enabled"] is True
    assert status["accepting_work"] is False
    assert status["inflight_batch"] is True
    assert status["last_error"] == "coordinator_stop_timeout"

    coordinator.start()
    assert coordinator._thread is owned
    assert coordinator.status()["lifecycle"] == "DRAINING"
    assert coordinator.status()["last_error"] == "coordinator_still_draining"

    coordinator.stop(timeout=0.0)
    assert coordinator._thread is owned
    assert coordinator.status()["lifecycle"] == "DRAINING"

    release.set()
    owned.join(timeout=5.0)
    assert not owned.is_alive()

    status = coordinator.status()
    assert status["lifecycle"] == "STOPPED"
    assert status["enabled"] is False
    assert status["inflight_batch"] is False
    assert coordinator._thread is None

    coordinator.start()
    fresh = coordinator._thread
    assert fresh is not None
    assert fresh is not owned
    assert fresh.is_alive()
    coordinator.stop(timeout=2.0)
    assert coordinator.status()["lifecycle"] == "STOPPED"


def test_stop_intent_before_tick_prevents_admission(tmp_path):
    calls: list[str] = []

    def execute(task_id: str):
        calls.append(task_id)
        raise AssertionError("executor must not run after stop intent")

    _store, control, coordinator, task_id = _runtime_with_one_task(
        tmp_path,
        task_executor=execute,
    )

    coordinator.stop(timeout=0.0)

    assert coordinator.tick() == 0
    assert calls == []
    claim = control._conn.execute(
        "SELECT status FROM platform_coordinator_claims WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    assert claim is None


def test_stop_winning_after_claim_abandons_before_dispatch(tmp_path, monkeypatch):
    calls: list[str] = []

    def execute(task_id: str):
        calls.append(task_id)
        raise AssertionError("post-stop claimed task must not dispatch")

    store, control, coordinator, task_id = _runtime_with_one_task(
        tmp_path,
        task_executor=execute,
    )
    original_claim = control.claim_task
    claim_acquired = threading.Event()
    allow_claim_return = threading.Event()

    def delayed_claim(**kwargs):
        result = original_claim(**kwargs)
        claim_acquired.set()
        assert allow_claim_return.wait(timeout=5.0)
        return result

    monkeypatch.setattr(control, "claim_task", delayed_claim)
    results: list[int] = []
    tick_thread = threading.Thread(target=lambda: results.append(coordinator.tick()))
    tick_thread.start()
    assert claim_acquired.wait(timeout=5.0)

    coordinator.stop(timeout=0.0)
    allow_claim_return.set()
    tick_thread.join(timeout=5.0)
    assert not tick_thread.is_alive()

    assert results == [0]
    assert calls == []
    assert store.get_task(task_id).status == "QUEUED"
    claim = control._conn.execute(
        "SELECT owner, status FROM platform_coordinator_claims WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    assert claim is not None
    assert dict(claim) == {"owner": coordinator.owner, "status": "FAILED"}
    assert control.window_budget_summary(
        control.active_window().id
    )["active_reservation_count"] == 0
    status = coordinator.status()
    assert status["lifecycle"] == "STOPPED"
    assert status["last_batch"]["accepted"] is False
    assert status["last_batch"]["claimed_size"] == 1
    assert status["last_batch"]["task_ids"] == [task_id]
    assert status["last_batch"]["reasons"] == [
        "coordinator_stop_requested_before_dispatch"
    ]


@pytest.mark.parametrize("expires", ["initial", "quota_prepared", "writer_wait", "claim_commit", "batch", "worker"])
def test_external_permit_releases_only_undispatched_fresh_work(tmp_path, monkeypatch, expires):
    from reverse_agent.platform_v1 import unattended_coordinator as module

    permit = threading.Event()
    permit.set()
    if expires == "initial":
        permit.clear()
    db_path = tmp_path / "tasks.sqlite3"
    calls = []
    store, control, coordinator, task_id = _runtime_with_one_task(
        tmp_path, task_executor=lambda task: calls.append(("execute", task)),
        dispatch_permit=permit.is_set, db_path=db_path,
        budget={"max_token_units": 100, "per_task_token_reservation": 60,
                "max_cost_micro_units": 100, "per_task_cost_reservation": 60},
    )
    coordinator.dispatch_settler = lambda task, claimed: calls.append(("rate", claimed))
    window = control.active_window()
    # A real provider-capable task would be UNKNOWN under ordinary abandonment.
    store._conn.execute("UPDATE tasks SET executor_kind='opencode' WHERE id=?", (task_id,))

    if expires == "quota_prepared":
        coordinator.quota_preparer = lambda task: permit.clear()
    if expires == "claim_commit":
        check_scope = control.check_strict_task_admission

        def prepare_commit(*args):
            check_scope(*args)
            if store._conn.in_transaction:
                permit.clear()

        monkeypatch.setattr(control, "check_strict_task_admission", prepare_commit)
    if expires == "batch":
        original_claim = control.claim_task

        def claim_and_expire(**kwargs):
            result = original_claim(**kwargs)
            permit.clear()
            return result

        monkeypatch.setattr(control, "claim_task", claim_and_expire)
    if expires == "worker":
        heartbeat = module.execute_with_claim_heartbeat

        def start_worker(*args, **kwargs):
            permit.clear()
            return heartbeat(*args, **kwargs)

        monkeypatch.setattr(module, "execute_with_claim_heartbeat", start_worker)

    writer = None
    runner = None
    results = []
    try:
        if expires == "writer_wait":
            writer = sqlite3.connect(db_path)
            about_to_claim = threading.Event()
            allow_claim = threading.Event()
            writer_waiting = threading.Event()
            original_claim = control.claim_task

            def claim_while_locked(**kwargs):
                about_to_claim.set()
                assert allow_claim.wait(5.0)
                return original_claim(**kwargs)

            def trace(statement):
                if about_to_claim.is_set() and statement == "BEGIN IMMEDIATE":
                    writer_waiting.set()

            store._conn.set_trace_callback(trace)
            monkeypatch.setattr(control, "claim_task", claim_while_locked)
            runner = threading.Thread(target=lambda: results.append(coordinator.tick()))
            runner.start()
            assert about_to_claim.wait(5.0)
            writer.execute("BEGIN IMMEDIATE")
            allow_claim.set()
            assert writer_waiting.wait(5.0)
            permit.clear()
            writer.rollback()
            runner.join(5.0)
            assert not runner.is_alive()
        else:
            results.append(coordinator.tick(background=(expires == "batch")))

        assert results == [0]
        assert calls == ([] if expires == "initial" else [("rate", False)])
        task = store.get_task(task_id)
        assert (task.status, task.failure_classification) == ("QUEUED", "")
        actual = control.get_window(window.id)
        assert (actual.tasks_started, actual.tasks_completed, actual.retries_used) == (0, 0, 0)
        assert (actual.observed_token_units, actual.observed_cost_micro_units,
                actual.unknown_observation_count) == (0, 0, 0)
        assert actual.status == "ACTIVE"
        assert store.list_usage_observations(task_id) == ()
        rows = store._conn.execute(
            "SELECT c.status, r.state, r.reserved_token_units, r.reserved_cost_micro_units, "
            "r.observed_token_units, r.observed_cost_micro_units, r.settlement_json "
            "FROM platform_coordinator_claims c JOIN platform_budget_reservations r "
            "ON c.task_id=r.task_id AND c.epoch=r.claim_epoch WHERE c.task_id=?", (task_id,),
        ).fetchall()
        if expires in {"batch", "worker"}:
            [row] = rows
            assert tuple(row)[:6] == ("RETIRED", "RECONCILED", 60, 60, 0, 0)
            assert json.loads(row["settlement_json"])["cost_basis"] == "confirmed_zero"
            receipt = store._conn.execute(
                "SELECT decision, reason, result FROM platform_operation_receipts WHERE subject_id=? "
                "AND operation_type='task_execution'", (task_id,),
            ).fetchone()
            assert tuple(receipt) == ("denied", "coordinator_claim_released", "dispatch_permit_denied:RECONCILED")
            assert coordinator.status()["last_batch"]["reasons"] == ["dispatch_permit_denied"]
            assert not coordinator.status()["last_batch"].get("failures")
        else:
            assert not rows
        assert not control.active_reservation_task_ids(window.id)
    finally:
        if writer is not None:
            writer.close()
        if runner is not None:
            runner.join(5.0)
        store._conn.close()


def test_expiring_permit_does_not_refund_a_running_executor(tmp_path):
    permit = threading.Event()
    permit.set()
    calls = []

    def execute(task):
        calls.append(("execute", task))
        permit.clear()
        return _ready_fixture(store, task)

    store, control, coordinator, task_id = _runtime_with_one_task(
        tmp_path, task_executor=execute, dispatch_permit=permit.is_set, db_path=tmp_path / "tasks.sqlite3",
    )
    coordinator.dispatch_settler = lambda task, claimed: calls.append(("rate", claimed))
    try:
        assert coordinator.tick() == 1
        assert coordinator.tick() == 0
        assert calls == [("rate", True), ("execute", task_id)]
        window = control.active_window()
        assert (window.tasks_started, window.tasks_completed) == (1, 1)
        assert store.get_task(task_id).status == "READY_FOR_REVIEW_FIXTURE"
    finally:
        store._conn.close()


@pytest.mark.parametrize("launch", ["observed", "authorized"])
def test_release_fences_stale_owner_and_started_dispatch(tmp_path, launch):
    db_path = tmp_path / "tasks.sqlite3"
    store, control, coordinator, task_id = _runtime_with_one_task(tmp_path, db_path=db_path)
    other_store = TaskStore(str(db_path))
    other = PlatformControlStore(other_store)
    window = control.active_window()
    args = dict(window_id=window.id, task_id=task_id, owner=coordinator.owner)
    try:
        epoch, _ = control.claim_task(**args, lease_ms=2000, dispatch_permit=lambda: True)
        with pytest.raises(TaskStoreError, match="^coordinator_claim_fenced$"):
            other.release_unstarted_task_claim(**{**args, "owner": "another-owner"}, epoch=epoch)
        control.release_unstarted_task_claim(**args, epoch=epoch)
        with pytest.raises(TaskStoreError, match="^coordinator_claim_fenced$"):
            other.release_unstarted_task_claim(**args, epoch=epoch)
        assert control.get_window(window.id).tasks_started == 0
        next_epoch, _ = other.claim_task(**args, lease_ms=2000, dispatch_permit=lambda: True)
        assert next_epoch > epoch
        with pytest.raises(TaskStoreError, match="^coordinator_claim_fenced$"):
            control.release_unstarted_task_claim(**args, epoch=epoch)
        if launch == "observed":
            other_store.add_event(task_id, event_type="EXECUTOR_RUNNING", title="Already dispatched")
        else:
            other.begin_permitted_task_dispatch(**args, epoch=next_epoch, dispatch_permit=lambda: True)
        with pytest.raises(TaskStoreError, match="^coordinator_claim_dispatch_unconfirmed$"):
            control.release_unstarted_task_claim(**args, epoch=next_epoch)
        assert control.get_window(window.id).tasks_started == 1
        assert control.active_reservation_task_ids(window.id) == {task_id}
    finally:
        other_store._conn.close()
        store._conn.close()


@pytest.mark.parametrize("status", ["INTERRUPTED", "QUOTA_WAIT"])
def test_external_permit_does_not_admit_existing_attempts(tmp_path, status):
    store, control, coordinator, task_id = _runtime_with_one_task(
        tmp_path, dispatch_permit=lambda: True, db_path=tmp_path / "tasks.sqlite3",
    )
    try:
        store._conn.execute("UPDATE tasks SET status=? WHERE id=?", (status, task_id))
        window = control.active_window()
        with pytest.raises(TaskStoreError, match="^dispatch_permit_requires_fresh_task$"):
            control.claim_task(window_id=window.id, task_id=task_id, owner=coordinator.owner,
                               lease_ms=2000, dispatch_permit=lambda: True)
        assert coordinator.tick() == 0
        assert control.get_window(window.id).retries_used == 0
        assert store.get_task(task_id).status == status
    finally:
        store._conn.close()


def test_background_loop_reconciles_leases_that_expire_after_start(tmp_path):
    # Short test 2026-10-21: a host restart while a task's lease was still live left the
    # task RUNNING forever, because expiry reconciliation ran only once at start().
    store, _control, coordinator, _task_id = _runtime_with_one_task(tmp_path)
    coordinator.poll_interval = coordinator.reconcile_interval = 0.1
    calls = []
    periodic = threading.Event()
    def reconcile(*, fail_closed_on_durable=False):
        calls.append(threading.current_thread().name)
        if len(calls) >= 3:
            periodic.set()
        return ()
    coordinator.reconcile = reconcile
    coordinator.tick = lambda *, background=False: 0
    try:
        coordinator.start()
        assert periodic.wait(5), calls
        # Startup reconciles in the caller; later passes run in the coordinator thread.
        assert calls[0] != "reverse-agent-unattended"
        assert set(calls[1:]) == {"reverse-agent-unattended"}
    finally:
        coordinator.stop()
        store._conn.close()


def test_default_reconcile_interval_is_bounded_below_by_poll_interval(tmp_path):
    store, _control, coordinator, _task_id = _runtime_with_one_task(tmp_path)
    try:
        assert coordinator.reconcile_interval == 60.0
    finally:
        store._conn.close()


def test_failing_periodic_reconcile_never_ends_the_coordinator_loop(tmp_path):
    store, _control, coordinator, _task_id = _runtime_with_one_task(tmp_path)
    coordinator.poll_interval = coordinator.reconcile_interval = 0.1
    ticks = []
    ticked = threading.Event()
    calls = []
    def reconcile(*, fail_closed_on_durable=False):
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("durable service unavailable")
        return ()
    def tick(*, background=False):
        ticks.append(1)
        if len(ticks) >= 3:
            ticked.set()
        return 0
    coordinator.reconcile, coordinator.tick = reconcile, tick
    try:
        coordinator.start()
        assert ticked.wait(5), (calls, ticks)
        assert len(calls) >= 2  # the loop survived failing reconciles and kept ticking
    finally:
        coordinator.stop()
        store._conn.close()


def test_resume_refusal_reason_is_kept_and_other_errors_stay_opaque():
    from reverse_agent.platform_v1.durable_execution import DurableResumeError
    from reverse_agent.platform_v1.unattended_coordinator import _failure_detail
    assert _failure_detail(DurableResumeError("authority_sha_mismatch:a!=b")) == \
        "DurableResumeError:authority_sha_mismatch:a!=b"
    assert len(_failure_detail(DurableResumeError("x" * 1000))) == len("DurableResumeError:") + 300
    assert _failure_detail(RuntimeError("provider said something")) == "RuntimeError"
