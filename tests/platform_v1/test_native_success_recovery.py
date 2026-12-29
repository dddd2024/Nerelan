"""Synthetic historical native receipt; no real consent, model calls or host restart."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, local
import json
from types import SimpleNamespace

import pytest
from test_native_goal_admission import setup
from test_desktop_interruption import _published_success, _published_rows
from test_native_goal_entry import install_host
from test_task_diff import git

from reverse_agent.platform_v1 import durable_execution, goal_service, local_drafts, native_goal_entry, native_success_recovery
from reverse_agent.platform_v1 import native_goal_admission as native
from reverse_agent.platform_v1.control_store import canonical_json, sha256_json
from reverse_agent.platform_v1.native_success_recovery import recover_expired_native_success
from reverse_agent.platform_v1.repository_preparation import prepare_linked_worktree
from reverse_agent.platform_v1.repository_workspace import register_project_workspace
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError
from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost


@pytest.fixture
def published(setup, tmp_path, monkeypatch):
    host, goal, _ = setup
    repo = tmp_path / "project"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Native Fixture")
    git(repo, "config", "user.email", "native@nerelan.invalid")
    (repo / "original.txt").write_bytes(b"base\n")
    git(repo, "add", "original.txt")
    git(repo, "commit", "-m", "base")
    base = git(repo, "rev-parse", "HEAD")
    registry = tmp_path / "projects.json"
    register_project_workspace(registry, repository=goal.repository, repo_dir=repo, mode="local")
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(registry))
    monkeypatch.delenv("REVERSE_AGENT_TRUSTED_CLIENT_UI", raising=False)
    for module in (native, goal_service):
        monkeypatch.setattr(module, "repository_base", lambda _: base)
        monkeypatch.setattr(module, "resolve_repository_workspace",
                            lambda _: SimpleNamespace(repository=goal.repository, repo_dir=repo))
    root = tmp_path / "workspaces"
    root.mkdir()
    monkeypatch.setenv("REVERSE_AGENT_TASK_WORKSPACE_ROOT", str(root))
    shown = []
    monkeypatch.setattr(native.native_owner_dialog, "confirm_admission",
                        lambda scope: shown.append(json.loads(scope.effective_policy)) or True)
    window = host._native_owner_admit_goal(goal.id)
    store, control, goals = host._task_store, host._control_store, host._goal_service
    tid = control.list_goal_tasks(goal.id)[0]["task_id"]
    task = store.get_task(tid)
    owner = "coordinator-12345-abcdef00"
    epoch, _ = control.claim_task(window_id=window.id, task_id=tid, owner=owner, lease_ms=900000)
    lease = store._acquire_durable_lease(task_id=tid, execution_id=task.execution_id, lease_owner=owner)
    wt, _ = prepare_linked_worktree(tid, root, None, repo_dir_value=str(repo), base_ref=base)
    store.add_event(tid, event_type="WORKSPACE_READY", title="prepared", metadata={
        "execution_id": task.execution_id, "workspace": str(wt), "base_sha": base})
    store._set_worktree_identity(lease.run_id, str(wt), base, owner, lease.epoch)
    store._conn.execute("UPDATE durable_runs SET repository_base_sha=? WHERE run_id=?", (base, lease.run_id))
    store._conn.execute("UPDATE tasks SET status='RUNNING' WHERE id=?", (tid,))
    key = f"single-exec-{tid}-{task.execution_id}"
    store._record_external_operation(operation_key="single-exec-" + tid, idempotency_key=key,
        request_digest=durable_execution._digest(durable_execution._json_payload({
            "task_id": tid, "execution_id": task.execution_id, "workspace_root": str(root), "repo_base": base})),
        run_id=lease.run_id, task_id=tid, owner=owner, epoch=lease.epoch)
    a = SimpleNamespace(control=control, goals=goals, goal=goal, tid=tid, store=store, window=window,
                        owner=owner, root=root, repo=repo, wt=wt, base=base, epoch=epoch, lease=lease,
                        host=host, scope=shown[0])
    _published_success(a)
    store._conn.execute("UPDATE platform_coordinator_claims SET expires_at_ms=1 WHERE task_id=?", (tid,))
    new = goals.create({"objective": "New task", "repository": goal.repository, "idempotency_key": "next",
                        "executor_kind": "codex", "binding_ref": "pinned", "orchestration_mode": "single"})
    a.next_goal = goals.plan(new.id, expected_revision=new.revision, tasks=[{
        "id": "ONE", "title": "One task", "instruction": "Read another fixture"}]).goal
    return a


def expired_fixture(a):
    """Construct coherent historical *test evidence* from its actual frozen synthetic consent.
    This is fixture time data only; no system clock shift or production receipt modification.
    """
    policy = a.scope["window"]
    end = datetime.now(timezone.utc) - timedelta(minutes=5)
    policy["starts_at"] = (end - timedelta(minutes=30)).isoformat()
    policy["expires_at"] = end.isoformat()
    policy_digest = sha256_json(policy)
    conn = a.store._conn
    receipt = conn.execute("SELECT * FROM platform_operation_receipts "
                           "WHERE window_id=? AND operation_type='native_goal_admission'", (a.window.id,)).fetchone()
    proof = json.loads(receipt["evidence_json"])
    old_scope = json.dumps(a.scope, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    proof["scope_digest"] = sha256_json(old_scope)
    conn.execute("UPDATE platform_autonomous_windows SET starts_at=?, expires_at=?, policy_digest=? WHERE id=?",
                 (policy["starts_at"], policy["expires_at"], policy_digest, a.window.id))
    preconditions = {"status": "ACTIVE", "starts_at": policy["starts_at"], "expires_at": policy["expires_at"],
                     "policy_digest": policy_digest, "capabilities": policy["capabilities"], "repositories": policy["repositories"],
                     "authority_digest": sha256_json(a.control.window_policy_binding(a.window.id)["authority"])}
    conn.execute("UPDATE platform_operation_receipts SET policy_digest=?, evidence_json=?, input_digest=?, "
                 "result=?, preconditions_digest=?, created_at=? WHERE id=?",
                 (policy_digest, canonical_json(proof), sha256_json(proof), canonical_json(proof)[:300],
                  sha256_json(preconditions), policy["starts_at"], receipt["id"]))


@pytest.mark.parametrize("usage,consent", [("missing", False), ("missing", True),
                                          ("partial", True), ("known", True)])
def test_native_admission_recovers_published_success_before_next_consent(published, tmp_path, monkeypatch, usage, consent):
    a = published
    expired_fixture(a)
    if usage != "missing":
        task = a.store.get_task(a.tid)
        a.store.append_usage_observation(a.tid, observation_id="native-fixture-usage", execution_id=task.execution_id,
            role="executor", model_id="gpt-test", provider_id="codex", source_kind="native_summary",
            source_id="native-fixture", status="OBSERVED" if usage == "known" else "PARTIAL",
            input_units=30, output_units=12, cache_read_units=0,
            cache_write_units=0 if usage == "known" else None, reasoning_units=0 if usage == "known" else None)
    monkeypatch.setattr(local_drafts, "_host_exited", lambda owner: owner == a.owner)
    monkeypatch.setattr(durable_execution.DurableExecutionService, "execute_durable_single",
                        lambda *args, **kwargs: pytest.fail("recovery dispatched again"))
    rows = _published_rows(a)
    next_store = TaskStore(a.store.db_path)
    reopened = CombinedTrustedHost(task_store=next_store, store=a.host._store, vault=None)
    try:
        stopped = install_host(monkeypatch, tmp_path, reopened)
        prompts = []
        def decide_new(scope):
            # Old result settles before the next consent; no second task exists yet.
            assert next_store._conn.execute("SELECT status FROM platform_coordinator_claims WHERE task_id=?",
                                           (a.tid,)).fetchone()[0] == "COMPLETE"
            assert next_store.count_tasks() == 1
            assert _published_rows(SimpleNamespace(store=next_store)) == rows
            prompts.append(scope.goal_id)
            return consent
        monkeypatch.setattr(native.native_owner_dialog, "confirm_admission", decide_new)
        if consent:
            native_goal_entry.main(["--native-admit-goal", a.next_goal.id])
        else:
            with pytest.raises(TaskStoreError, match="native_owner_consent_refused"):
                native_goal_entry.main(["--native-admit-goal", a.next_goal.id])
        assert stopped == [True] and prompts == [a.next_goal.id]
        expected_state = "RECONCILED" if usage == "known" else "UNKNOWN"
        assert tuple(next_store._conn.execute(
            "SELECT c.status,r.state,r.observed_token_units,r.observed_cost_micro_units "
            "FROM platform_coordinator_claims c JOIN platform_budget_reservations r ON c.task_id=r.task_id "
            "AND c.epoch=r.claim_epoch WHERE c.task_id=?", (a.tid,)).fetchone()) == (
                "COMPLETE", expected_state, 42 if usage == "known" else None, None)
        assert reopened._control_store.get_window(a.window.id).tasks_completed == 1
        assert next_store._conn.execute("SELECT COUNT(*) FROM platform_usage_charges WHERE task_id=?",
                                       (a.tid,)).fetchone()[0] == (0 if usage == "missing" else 1)
        assert next_store._conn.execute(
            "SELECT COUNT(*) FROM platform_operation_receipts WHERE reason='coordinator_claim_completed' "
            "AND subject_id=?", (a.tid,)).fetchone()[0] == 1
        assert not recover_expired_native_success(reopened._control_store, a.root, reopened._native_goal_admission._identity)
        assert git(a.repo, "rev-parse", "HEAD") == a.base
        assert (a.wt / "original.txt").read_bytes() == b"completed edit\n"
        if consent:
            latest = reopened._control_store.get_goal(a.next_goal.id)
            new_window = reopened._control_store.get_window(latest.window_id)
            new_links = reopened._control_store.list_goal_tasks(latest.id)
            assert latest.status == "RUNNING" and new_window.id != a.window.id
            assert len(new_links) == 1 and new_links[0]["status"] == "QUEUED"
            assert new_window.confirmation_mode == "NATIVE_OWNER" and new_window.capabilities == ("execute_task",)
            assert (new_window.max_tasks, new_window.max_concurrent_tasks, new_window.max_retries,
                    new_window.tasks_started) == (1, 1, 0, 0)
            assert datetime.fromisoformat(new_window.expires_at) - datetime.fromisoformat(new_window.starts_at) == timedelta(minutes=30)
            assert next_store.count_tasks() == 2
            # New admission may append its own task/events only; no prior row changed.
            after = _published_rows(SimpleNamespace(store=next_store))
            assert all(all(row in after[table] for row in prior) for table, prior in rows.items())
        else:
            assert reopened._control_store.get_goal(a.next_goal.id) == a.next_goal
            assert _published_rows(SimpleNamespace(store=next_store)) == rows
            assert next_store.count_tasks() == 1
    finally:
        next_store._conn.close()


@pytest.mark.parametrize("cause", ["window_live", "claim_live", "host_alive", "not_published",
                                  "unknown_op", "paused_checkpoint", "paused_window", "wrong_receipt",
                                  "foreign_usage", "explicit_isolation"])
def test_native_success_recovery_refuses_uncertainty(published, monkeypatch, cause):
    a = published
    if cause != "window_live":
        expired_fixture(a)
    monkeypatch.setattr(local_drafts, "_host_exited", lambda owner: cause != "host_alive" and owner == a.owner)
    conn = a.store._conn
    mutations = {
        "claim_live": ("UPDATE platform_coordinator_claims SET expires_at_ms=9999999999999", ()),
        "not_published": ("DELETE FROM task_events WHERE type='VALIDATED'", ()),
        "unknown_op": ("UPDATE durable_external_operations SET state='UNKNOWN'", ()),
        "paused_checkpoint": ("INSERT INTO quota_partial_checkpoints "
                              "(checkpoint_id,run_id,request_epoch,state) VALUES ('pause',?,?,'PAUSED')",
                              (a.lease.run_id, a.lease.epoch)),
        "paused_window": ("UPDATE platform_autonomous_windows SET status='PAUSED'", ()),
        "wrong_receipt": ("UPDATE platform_operation_receipts SET evidence_json='{}' "
                          "WHERE operation_type='native_goal_admission'", ()),
    }
    if cause in mutations:
        conn.execute(*mutations[cause])
    if cause == "foreign_usage":
        a.store.append_usage_observation(a.tid, observation_id="foreign", execution_id="foreign",
            role="executor", model_id="gpt-test", provider_id="codex", source_kind="native_summary",
            source_id="foreign-test", status="UNKNOWN")
    def snapshot():
        return {**_published_rows(a), **{table: [tuple(row) for row in conn.execute("SELECT * FROM " + table)]
                for table in ("platform_coordinator_claims", "platform_budget_reservations",
                              "platform_autonomous_windows", "platform_operation_receipts", "platform_goals")}}
    before = snapshot()
    monkeypatch.setattr(native.native_owner_dialog, "confirm_admission", lambda _: pytest.fail("unproven case prompted"))
    args = {"unknown_claims_sha256": "0" * 64} if cause == "explicit_isolation" else {}
    with pytest.raises(TaskStoreError):
        a.host._native_owner_admit_goal(a.next_goal.id, **args)
    assert snapshot() == before
    assert a.store.count_tasks() == 1


def test_already_settled_native_window_does_not_release_unexpired_authority(published, monkeypatch):
    a = published
    # Complete with known usage while the originally approved 30min window remains live.
    task = a.store.get_task(a.tid)
    a.store.append_usage_observation(a.tid, observation_id="actual-test-fact", execution_id=task.execution_id,
        role="executor", model_id="gpt-test", provider_id="codex", source_kind="native_summary",
        source_id="test-native-usage", status="OBSERVED", input_units=30, output_units=12,
        cache_read_units=0, cache_write_units=0, reasoning_units=0, cost_micro_units=0)
    a.control.complete_task_claim(window_id=a.window.id, task_id=a.tid, owner=a.owner, epoch=a.epoch,
                                  result="success")
    assert a.control.get_window(a.window.id).status == "ACTIVE"
    before = _published_rows(a)
    monkeypatch.setattr(native.native_owner_dialog, "confirm_admission", lambda _: True)
    with pytest.raises(TaskStoreError, match="active_window_already_exists"):
        a.host._native_owner_admit_goal(a.next_goal.id)
    assert _published_rows(a) == before and a.store.count_tasks() == 1


@pytest.mark.parametrize("drift", ["sid", "host_alive", "lease_clock", "window_clock"])
def test_native_recovery_rechecks_live_identity_and_clocks_after_git(published, monkeypatch, drift):
    a = published
    expired_fixture(a)
    conn = a.store._conn
    owner = a.host._native_goal_admission._identity
    checked_git = [False]
    real_git = local_drafts.git_output
    real_ms = native_success_recovery._utc_now_ms
    def git_then_drift(*args, **kwargs):
        result = real_git(*args, **kwargs)
        checked_git[0] = True
        return result
    monkeypatch.setattr(local_drafts, "git_output", git_then_drift)
    monkeypatch.setattr(local_drafts, "_host_exited",
                        lambda candidate: candidate == a.owner and not (drift == "host_alive" and checked_git[0]))
    monkeypatch.setattr(native.native_owner_identity, "interactive_owner",
                        lambda: None if drift == "sid" and checked_git[0] else owner)
    monkeypatch.setattr(native_success_recovery, "_utc_now_ms",
                        lambda: 0 if drift == "lease_clock" and checked_git[0] else real_ms())
    if drift == "window_clock":
        # Test-only SQLite clock seam; the machine and stored window remain unchanged.
        old_expiry = conn.execute("SELECT julianday(expires_at) FROM platform_autonomous_windows WHERE id=?",
                                  (a.window.id,)).fetchone()[0]
        initial_now = conn.execute("SELECT julianday('now')").fetchone()[0]
        def julian(value):
            if value == "now":
                return old_expiry - 1 if checked_git[0] else initial_now
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() / 86400 + 2440587.5
            except (ValueError, AttributeError):
                return None
        conn.create_function("julianday", 1, julian)
    before = _published_rows(a)
    assert not recover_expired_native_success(a.control, a.root, owner)
    assert checked_git[0]  # The earlier scope checks genuinely passed.
    assert _published_rows(a) == before
    assert conn.execute("SELECT status FROM platform_coordinator_claims WHERE task_id=?",
                        (a.tid,)).fetchone()[0] == "ACTIVE"
    assert a.control.get_window(a.window.id).tasks_completed == 0
    assert conn.execute("SELECT COUNT(*) FROM platform_operation_receipts "
                        "WHERE reason='coordinator_claim_completed'").fetchone()[0] == 0


def test_strict_competing_store_recovery_settles_once(published, monkeypatch):
    a = published
    expired_fixture(a)
    before = _published_rows(a)
    second = TaskStore(a.store.db_path)
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    control2 = PlatformControlStore(second)
    rendezvous = Barrier(2)
    thread_state = local()
    def exited(candidate):
        if not getattr(thread_state, "seen", False):
            thread_state.seen = True
            rendezvous.wait(timeout=5)
        return candidate == a.owner
    monkeypatch.setattr(local_drafts, "_host_exited", exited)
    owner = a.host._native_goal_admission._identity
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda control: recover_expired_native_success(control, a.root, owner),
                                    (a.control, control2)))
        assert sorted(results) == [False, True]
        assert _published_rows(a) == before
        assert a.control.get_window(a.window.id).tasks_completed == 1
        assert second._conn.execute("SELECT COUNT(*) FROM platform_operation_receipts "
                                    "WHERE reason='coordinator_claim_completed'").fetchone()[0] == 1
    finally:
        second._conn.close()


def test_native_recovery_projection_never_overwrites_concurrent_new_revision(published, monkeypatch):
    a = published
    expired_fixture(a)
    # A poll can mark the old Goal complete between this projection's snapshot
    # and UPDATE; the Owner can then amend it before this stale projection writes.
    old = a.control.get_goal(a.goal.id)
    assert old.status == "RUNNING"
    second = TaskStore(a.store.db_path)
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    other = PlatformControlStore(second)
    monkeypatch.setattr(local_drafts, "_host_exited", lambda candidate: candidate == a.owner)
    refresh = a.control.refresh_goal_status
    read_goal = a.control.get_goal
    amended = []
    projected = []
    monkeypatch.setenv("REVERSE_AGENT_MULTI_ACCOUNT_ENABLED", "1")
    monkeypatch.setattr(a.control, "_record_terminal_goal_outcome", lambda **kwargs: projected.append(kwargs))
    monkeypatch.setattr(other, "_record_terminal_goal_outcome", lambda **kwargs: None)
    def between_snapshot_and_cas(goal_id, *, expected_revision=None):
        assert goal_id == old.id and expected_revision == old.revision
        reads = [0]
        def raced_get_goal(key):
            observed = read_goal(key)
            reads[0] += 1
            # The last pre-CAS Goal read sees r1; a different writer then amends it.
            if key == old.id and reads[0] == 2:
                assert observed.status == "RUNNING"
                assert other.refresh_goal_status(old.id).status == "COMPLETED"
                amended.append(other.amend_goal(old.id, expected_revision=old.revision, objective="New request"))
            return observed
        with monkeypatch.context() as m:
            m.setattr(a.control, "get_goal", raced_get_goal)
            return refresh(goal_id, expected_revision=expected_revision)
    monkeypatch.setattr(a.control, "refresh_goal_status", between_snapshot_and_cas)
    try:
        before = _published_rows(a)
        assert recover_expired_native_success(a.control, a.root, a.host._native_goal_admission._identity)
        assert len(amended) == 1 and not projected
        current = other.get_goal(old.id)
        assert current == amended[0] and (current.revision, current.status) == (old.revision + 1, "DRAFT")
        assert _published_rows(a) == before
        assert a.control.get_window(a.window.id).tasks_completed == 1
        assert second._conn.execute("SELECT COUNT(*) FROM platform_operation_receipts "
                                    "WHERE reason='coordinator_claim_completed'").fetchone()[0] == 1
    finally:
        second._conn.close()
