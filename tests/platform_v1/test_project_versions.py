"""A view of existing local receipts. No publication, provider or desktop required."""
import json

import pytest

from test_task_diff import change, git
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.goal_service import GoalService
from reverse_agent.platform_v1.local_delivery import deliver_local_workspace
from reverse_agent.platform_v1.local_versions import project_versions
from reverse_agent.platform_v1.repository_workspace import RepositoryWorkspaceError


def deliver(store, task_id, root, repo, entry, target):
    result = deliver_local_workspace(store, task_id=task_id, goal_id="demo-" + task_id,
        worktree_path=root / task_id, repo_dir=repo, delivery_root=target,
        validation_commands=entry.validation_commands)
    assert result.status == "DELIVERED", result
    return result.commit_sha


def test_last_checked_save_wins_not_last_updated_task_or_head(change, tmp_path):
    store, tid, registry, root, repo, project = change
    control = PlatformControlStore(store)
    goals = GoalService(store=store, control_store=control)
    first = deliver(store, tid, root, repo, project, tmp_path / "saved")
    other = store.create_task(title="another revision", repository=project.repository)
    git(repo, "worktree", "add", "--detach", str(root / other.id), first)
    (root / other.id / "second.txt").write_bytes(b"more\n")
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (other.id,))
    second = deliver(store, other.id, root, repo, project, tmp_path / "saved")
    store._conn.execute("UPDATE tasks SET updated_at='2099-01-01T00:00:00Z' WHERE id=?", (tid,))
    assert git(repo, "rev-parse", "HEAD") not in {first, second}
    unconfirmed = store.create_task(title="not delivered", repository=project.repository)
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (unconfirmed.id,))
    store.create_task(title="other project", repository="other/demo")
    before = store._conn.total_changes
    data = project_versions(goals, registry, project.repository)
    assert store._conn.total_changes == before
    assert data["current"]["commit_sha"] == second
    assert not data["current"]["can_try"]
    assert [v["commit_sha"] for v in data["older"]] == [first]
    assert [(row["kind"], row["task_id"]) for row in data["unfinished"]] == [("unsaved", unconfirmed.id)]
    assert str(tmp_path) not in json.dumps(data)

    # Starting from history must pin that exact version. Opening the new
    # request must leave the checked current version and the checkout alone.
    followup = goals.create({
        "objective": "Make a separate version starting before the latest change",
        "repository": project.repository, "idempotency_key": "continue-older",
        "executor_kind": "codex", "orchestration_mode": "single", "binding_ref": "desktop",
        "continue_from": data["older"][0]["task_id"],
    })
    assert control.local_goal_source(followup.id) == {"source_task_id": tid, "base_sha": first, "draft_tree": ""}
    assert project_versions(goals, registry, project.repository)["current"]["commit_sha"] == second
    assert git(repo, "status", "--short") == ""

    with pytest.raises(RepositoryWorkspaceError):
        project_versions(goals, registry, "other/demo")

    store._conn.execute("UPDATE task_evidence SET value=? WHERE task_id=? AND category='LocalDelivery'",
                        ("0"*40, other.id))
    after = project_versions(goals, registry, project.repository)
    assert after["current"]["commit_sha"] == first and after["unavailable"] == 1


def test_unverified_save_never_becomes_the_current_version(change, tmp_path):
    store, tid, registry, root, repo, project = change
    goals = GoalService(store=store, control_store=PlatformControlStore(store))
    deliver(store, tid, root, repo, project, tmp_path / "saved")
    # This historical unverified save predates the atomic receipt digest.
    store._conn.execute("DELETE FROM task_evidence WHERE task_id=? AND category IN "
                        "('LocalDeliveryIntent','RefObservation','LocalDeliveryResolution')", (tid,))
    store._conn.execute("UPDATE task_evidence SET detail=json_set(detail,'$.validations',json('[]')) "
                        "WHERE category='LocalDelivery'")
    data = project_versions(goals, registry, project.repository)
    assert data["current"] is None and data["older"][0]["checked"] is False


def test_continuation_keeps_only_latest_draft_visible_until_saved(change, monkeypatch):
    store, tid, registry, root, repo, project = change
    control = PlatformControlStore(store)
    goals = GoalService(store=store, control_store=control)
    monkeypatch.setattr(goals, "desktop_recovery", lambda *_: {"issue": "stopped"})
    def draft(task, source=None):
        goal = control.create_goal(title="Same request", objective="Same request", repository=task.repository,
            executor_kind="codex", orchestration_mode="single", idempotency_key="draft-" + task.id,
            local_source=source)
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="T001", task_id=task.id, dependencies=[], seq=0)
        store._conn.execute("UPDATE tasks SET status='FAILED' WHERE id=?", (task.id,))
        store._conn.execute("UPDATE platform_goals SET status='BLOCKED' WHERE id=?", (goal.id,))
        store._bind_artifact_evidence(task.id, category="LocalDraft", label=task.execution_id, document={
            "task_id": task.id, "repository": task.repository, "base_sha": task.branch,
            "draft_tree": "d"*40, "paths": ["unfinished.txt"]})
        return {"source_task_id": task.id, "base_sha": task.branch, "draft_tree": "d"*40}
    source = draft(store.get_task(tid))
    next_task = store.create_task(title="again", repository=project.repository)
    source = draft(next_task, source)
    unrelated = store.create_task(title="independent", repository=project.repository)
    draft(unrelated)
    current = project_versions(goals, registry, project.repository)
    assert {row["task_id"] for row in current["unfinished"]} == {next_task.id, unrelated.id}
    assert all(row["kind"] == "draft" for row in current["unfinished"])
    followup = control.create_goal(title="continue", objective="continue", repository=project.repository,
        idempotency_key="latest-draft", executor_kind="codex", orchestration_mode="single", local_source=source)
    now = project_versions(goals, registry, project.repository)
    assert len(now["unfinished"]) == 2
    assert any(row["kind"] == "plan" and row["goal_id"] == followup.id for row in now["unfinished"])

    # Even if this save later becomes unreadable, its completed continuation
    # did consume the source draft. Only the unrelated draft still needs work.
    saved = store.create_task(title="continued and saved", repository=project.repository)
    control.link_goal_task(followup.id, goal_revision=1, plan_task_id="T001", task_id=saved.id, dependencies=[], seq=0)
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (saved.id,))
    store._conn.execute("UPDATE platform_goals SET status='COMPLETED' WHERE id=?", (followup.id,))
    store._conn.execute("INSERT INTO task_evidence (id,task_id,category,label,value,status,detail,raw_json_digest) "
                        "VALUES ('legacy',?,'LocalDelivery','saved','damaged','DELIVERED','{}','')", (saved.id,))
    after = project_versions(goals, registry, project.repository)
    assert after["unavailable"] == 1 and after["original"] is None
    assert [row["task_id"] for row in after["unfinished"]] == [unrelated.id]


@pytest.mark.parametrize("corrupt_first", [True, False, "status"])
def test_original_is_bound_to_the_first_delivery_even_if_current_is_not_last(change, tmp_path, corrupt_first):
    store, tid, registry, root, repo, project = change
    goals = GoalService(store=store, control_store=PlatformControlStore(store))
    base = git(repo, "rev-parse", "HEAD")
    first = deliver(store, tid, root, repo, project, tmp_path / "saved")
    other = store.create_task(title="second", repository=project.repository)
    git(repo, "worktree", "add", "--detach", str(root / other.id), first)
    (root / other.id / "later.txt").write_bytes(b"more\n")
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (other.id,))
    second = deliver(store, other.id, root, repo, project, tmp_path / "saved")
    if corrupt_first == "status":
        store._conn.execute("UPDATE task_evidence SET status='UNKNOWN' WHERE task_id=? AND category='LocalDelivery'", (tid,))
    elif corrupt_first:
        store._conn.execute("UPDATE task_evidence SET value=? WHERE task_id=? AND category='LocalDelivery'",
                            ("0"*40, tid))
    else:
        store._conn.execute("UPDATE task_evidence SET detail=json_set(detail,'$.validations',json('[]')) "
                            "WHERE task_id=? AND category='LocalDelivery'", (other.id,))
    data = project_versions(goals, registry, project.repository)
    assert data["current"]["commit_sha"] == (second if corrupt_first else first)
    if corrupt_first:
        assert data["original"] is None and data["current"]["number"] == 2
        assert data["unfinished"] == []
    else:
        assert data["original"]["task_id"] == tid and data["original"]["base_sha"] == base


@pytest.mark.parametrize("case", ["sign-in", "empty", "no-offer"])
def test_unstarted_recovery_is_visible_only_when_actionable(change, case, monkeypatch):
    store, tid, registry, root, repo, project = change
    control = PlatformControlStore(store)
    goals = GoalService(store=store, control_store=control)
    goal = control.create_goal(title="My change", objective="My change", repository=project.repository,
        executor_kind="codex", orchestration_mode="single", idempotency_key="unfinished")
    control.link_goal_task(goal.id, goal_revision=1, plan_task_id="T001", task_id=tid, dependencies=[], seq=0)
    store._conn.execute("UPDATE platform_goals SET status='BLOCKED' WHERE id=?", (goal.id,))
    store._conn.execute("UPDATE tasks SET status='BLOCKED' WHERE id=?", (tid,))
    store.set_changed_files(tid, [])
    if case == "empty":
        task = store.get_task(tid)
        store._bind_artifact_evidence(tid, category="LocalDraft", label=task.execution_id, document={
            "task_id": tid, "repository": task.repository, "base_sha": task.branch, "draft_tree": "", "paths": []})
    offer = None if case == "no-offer" else {"issue": "login" if case == "sign-in" else "stopped", "task_id": tid}
    monkeypatch.setattr(goals, "desktop_recovery", lambda *_: offer)
    rows = project_versions(goals, registry, project.repository)["unfinished"]
    if not offer:
        assert not rows
    else:
        assert [row["kind"] for row in rows] == ["retry"]
        assert rows[0]["goal_id"] == goal.id and not rows[0].get("file_count")


@pytest.mark.parametrize("inherited", [False, True])
def test_switching_assistants_finishes_the_no_edit_request_with_or_without_inherited_files(
        change, tmp_path, monkeypatch, inherited):
    store, tid, registry, root, repo, project = change
    control = PlatformControlStore(store)
    goals = GoalService(store=store, control_store=control)
    source = None
    if inherited:
        first = deliver(store, tid, root, repo, project, tmp_path / "saved")
        source = {"source_task_id": tid, "base_sha": first, "draft_tree": ""}

    def link(task_id, key, status, executor):
        goal = control.create_goal(title="Search", objective="Search the same report", repository=project.repository,
            executor_kind=executor, orchestration_mode="single", idempotency_key=key, local_source=source)
        control.link_goal_task(goal.id, goal_revision=1, plan_task_id="T001", task_id=task_id, dependencies=[], seq=0)
        store._conn.execute("UPDATE platform_goals SET status=? WHERE id=?", (status, goal.id))

    failed = store.create_task(title="Search", repository=project.repository)
    store._conn.execute("UPDATE tasks SET status='BLOCKED' WHERE id=?", (failed.id,))
    link(failed.id, "sign-in", "BLOCKED", "claude_code")
    offer = {"task_id": failed.id, "issue": "login"}
    if inherited:
        offer["source_task_id"] = tid
    monkeypatch.setattr(goals, "desktop_recovery", lambda *_: offer)
    assert any(row["task_id"] == failed.id for row in project_versions(goals, registry, project.repository)["unfinished"])
    if inherited:
        replacement = store.create_task(title="Search", repository=project.repository)
        git(repo, "worktree", "add", "--detach", str(root / replacement.id), first)
        (root / replacement.id / "later.txt").write_bytes(b"more\n")
    else:
        replacement = store.get_task(tid)
    command = "resume" if inherited else "switch"
    link(replacement.id, f"ui-goal-{command}-{failed.id}-codex", "COMPLETED", "codex")
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (replacement.id,))
    after = project_versions(goals, registry, project.repository)["unfinished"]
    assert replacement.id in [row["task_id"] for row in after]
    assert failed.id not in [row["task_id"] for row in after]
    final = deliver(store, replacement.id, root, repo, project, tmp_path / "saved")
    saved = project_versions(goals, registry, project.repository)
    assert saved["current"]["commit_sha"] == final
    assert saved["unfinished"] == []
