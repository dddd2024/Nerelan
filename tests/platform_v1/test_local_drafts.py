"""Local one-shot handoffs. No provider, desktop, shell picker or external project."""
from types import SimpleNamespace

import pytest

from test_task_diff import change, git
from reverse_agent.platform_v1 import local_drafts
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.goal_service import GoalService
from reverse_agent.platform_v1.run_store import TaskStoreError
from reverse_agent.platform_v1.task_diff import task_file_diff


def _failed(change, monkeypatch):
    store, tid, registry, root, repo, entry = change
    control = PlatformControlStore(store)
    monkeypatch.setattr(control, "single_run_for_task", lambda *a, **k: True)
    monkeypatch.setattr(control, "get_window", lambda *_: SimpleNamespace(stop_reason="once_ended"))
    monkeypatch.setattr(control, "goal_id_for_task", lambda *_: "source")
    old_get = control.get_goal
    monkeypatch.setattr(control, "get_goal", lambda key: SimpleNamespace(status="BLOCKED", window_id="window") if key == "source" else old_get(key))
    store._conn.execute("UPDATE tasks SET status='FAILED',executor_kind='claude_code',branch=?,"
                        "failure_classification='claude_code_turn_failed' WHERE id=?",
                        (git(repo, "rev-parse", "HEAD"), tid))
    # A native executor can report no changed files after abort.
    store.set_changed_files(tid, [])
    return control, store.get_task(tid), root, repo, registry


def test_unfinished_files_survive_a_fresh_task_and_a_later_workspace_change(change, monkeypatch):
    control, failed, root, repo, registry = _failed(change, monkeypatch)
    store = control.task_store
    local_drafts.preserve_desktop_draft(control, failed, root)
    saved = store.get_task(failed.id)
    record = local_drafts.draft_record(saved)
    assert record and len(record["paths"]) == len(saved.changed_files) == 4
    assert saved.status == "FAILED"
    assert {row["path"]: row["status"] for row in saved.changed_files} == {
        "清单.txt": "modified", "new.txt": "added", "刚加入.py": "added", "old.txt": "deleted"}
    assert git(repo, "status", "--porcelain") == ""
    (root / failed.id / "new.txt").write_bytes(b"later mutation")
    preview = task_file_diff(saved, record["paths"].index("new.txt"), registry, root)
    assert preview["source"] == "draft" and "+hello" in preview["diff"]
    assert all(row["category"] != "LocalDelivery" for row in saved.evidence_refs)

    goals = GoalService(store=store, control_store=control)
    data = {"repository": saved.repository, "executor_kind": "codex", "binding_ref": "another",
            "objective": "Finish the existing change", "orchestration_mode": "single",
            "idempotency_key": "continue-1", "continue_from": saved.id}
    draft = goals.create(data)
    assert draft == goals.create(data)
    with pytest.raises(TaskStoreError):
        goals.create({**data, "repository": "other/project"})
    with pytest.raises(TaskStoreError):
        goals.create({k: v for k, v in data.items() if k != "continue_from"})
    start = control.local_goal_source(draft.id)
    assert start["base_sha"] == saved.branch
    new_task = store.create_task(title="Continue", repository=saved.repository, executor_kind="codex",
                                 binding_ref="another", branch=saved.branch)
    store._bind_artifact_evidence(new_task.id, category="LocalStart", label=new_task.execution_id, document=start)
    destination = root / new_task.id
    git(repo, "worktree", "add", "--detach", str(destination), saved.branch)
    lease = SimpleNamespace(run_id="test", owner="o", epoch=1)
    monkeypatch.setattr(store, "_validate_durable_lease", lambda *args: None)
    for _ in range(2):
        local_drafts.restore_desktop_draft(store, new_task.id, worktree=destination, lease=lease)
        assert (destination / "new.txt").read_bytes() == b"hello"
        assert not (destination / "old.txt").exists()
        assert (destination / "刚加入.py").is_file()
    (destination / "new.txt").write_bytes(b"my later work")
    with pytest.raises(TaskStoreError):
        local_drafts.restore_desktop_draft(store, new_task.id, worktree=destination, lease=lease)
    assert (destination / "new.txt").read_bytes() == b"my later work"
    assert (root / failed.id / "new.txt").read_bytes() == b"later mutation"
    git(repo, "update-ref", local_drafts._ref(failed), saved.branch)
    with pytest.raises(TaskStoreError):
        goals.create(data)


@pytest.mark.parametrize("reason", ["uncertain", "foreign", "private", "different_base", "continuous"])
def test_never_reuses_an_unconfirmed_or_unrelated_workspace(change, monkeypatch, reason):
    control, failed, root, repo, registry = _failed(change, monkeypatch)
    store = control.task_store
    if reason == "uncertain":
        store._conn.execute("UPDATE tasks SET failure_classification='cleanup_unconfirmed' WHERE id=?", (failed.id,))
    if reason == "foreign":
        root = repo
    if reason == "private":
        (root / failed.id / ".env").write_text("placeholder")
    if reason == "different_base":
        store._conn.execute("UPDATE tasks SET branch=? WHERE id=?", ("f"*40, failed.id))
    if reason == "continuous":
        monkeypatch.setattr(control, "single_run_for_task", lambda *a, **k: False)
    local_drafts.preserve_desktop_draft(control, store.get_task(failed.id), root)
    assert not local_drafts.draft_record(store.get_task(failed.id))
    with pytest.raises(TaskStoreError):
        local_drafts.local_source(control, failed.id, failed.repository)


def test_followup_uses_receipt_and_ignores_mutable_checkout_and_worktree(change, tmp_path):
    from reverse_agent.platform_v1.local_delivery import deliver_local_workspace

    store, tid, registry, root, repo, entry = change
    control = PlatformControlStore(store)
    service = GoalService(store=store, control_store=control)
    result = deliver_local_workspace(store, task_id=tid, goal_id="goal-1", worktree_path=root / tid, repo_dir=repo,
        delivery_root=tmp_path / "delivery", validation_commands=entry.validation_commands)
    assert result.status == "DELIVERED"
    (root / tid / "new.txt").write_text("changed again")
    assert git(repo, "rev-parse", "HEAD") != result.commit_sha
    data = {"repository": entry.repository, "executor_kind": "codex", "binding_ref": "another",
            "objective": "Make a change to the saved version", "orchestration_mode": "single",
            "idempotency_key": "use-saved-1", "continue_from": tid}
    goal = service.create(data)
    planned = service.plan(goal.id, expected_revision=1).goal
    assert local_drafts.checked_source(control, planned) == {
        "source_task_id": tid, "base_sha": result.commit_sha, "draft_tree": ""}
    assert git(repo, "show", result.commit_sha + ":new.txt") == "hello"
    with pytest.raises(TaskStoreError):
        service.create({**data, "orchestration_mode": "agent_team"})


def test_trial_needs_a_validated_receipt_and_explicit_native_confirmation(change, tmp_path, monkeypatch):
    from reverse_agent.platform_v1 import local_versions
    from reverse_agent.platform_v1.local_delivery import deliver_local_workspace
    from reverse_agent.platform_v1.repository_workspace import RepositoryWorkspaceError

    store, tid, registry, root, repo, entry = change
    wt = root / tid
    (wt / "试用.pyw").write_bytes(b"print('example')\n")
    from reverse_agent.platform_v1.opencode_executor import _collect_changed_files
    store.set_changed_files(tid, _collect_changed_files(wt))
    result = deliver_local_workspace(store, task_id=tid, goal_id="goal-1", worktree_path=wt, repo_dir=repo,
        delivery_root=tmp_path / "delivery", validation_commands=entry.validation_commands)
    assert result.status == "DELIVERED"
    task = store.get_task(tid)
    (wt / "试用.pyw").write_bytes(b"changed after delivery")
    seen = []
    monkeypatch.setattr(local_versions, "_WINDOWS", True)
    def decline(*args):
        seen.append(args)
        return False
    assert local_versions.try_local_version(task, registry, decline) == {"cancelled": True}
    assert seen == [(str(repo.resolve()), result.commit_sha[:8], "试用.pyw")]
    assert not (registry.parent / "trials").exists()
    from dataclasses import replace
    with pytest.raises(RepositoryWorkspaceError):
        local_versions.try_local_version(replace(task, status="FAILED"), registry, decline)
    assert len(seen) == 1
