import json
from pathlib import Path

import pytest

from reverse_agent.platform_v1.autonomy import AutonomyService
from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.publication_controller import CommandResult, PublicationController
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError


def _validated_task(store: TaskStore):
    task = store.create_task(title="Publish me", executor_kind="deterministic_fixture")
    store.transition_to(task.id, "PREPARING_WORKSPACE")
    store.transition_to(task.id, "RUNNING_FIXTURE")
    store.transition_to(task.id, "VALIDATING")
    store.transition_to(task.id, "READY_FOR_REVIEW_FIXTURE")
    return store.get_task(task.id)


def _window(autonomy):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    return autonomy.activate({
        "policy_id": "publish-1", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=1)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"], "capabilities": ["open_draft_pr"],
        "max_concurrent_tasks": 1, "max_tasks": 3, "max_retries": 0,
        "confirmation": "ACTIVATE",
    })


def test_publication_is_allowlisted_draft_only_and_idempotent(tmp_path, monkeypatch):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    task = _validated_task(store)
    window = _window(autonomy)
    state = {"committed": False, "pr": False, "pushes": 0, "creates": 0}

    def runner(argv, cwd):
        args = tuple(argv)
        if args[:3] == ("git", "rev-parse", "--show-toplevel"):
            return CommandResult(0, str(tmp_path) + "\n")
        if args[:3] == ("git", "rev-parse", "HEAD"):
            return CommandResult(0, ("commit123" if state["committed"] else "base123") + "\n")
        if args[:3] == ("git", "status", "--porcelain=v1"):
            return CommandResult(0, " M allowed/file.py\n")
        if args[:3] == ("git", "branch", "--show-current"):
            return CommandResult(0, "main\n")
        if args[:3] == ("git", "diff", "--cached"):
            return CommandResult(0, "allowed/file.py\n")
        if args[:2] == ("git", "commit"):
            state["committed"] = True
            return CommandResult(0)
        if args[:2] == ("git", "push"):
            state["pushes"] += 1
            return CommandResult(0)
        if args[:3] == ("gh", "pr", "list"):
            value = [{
                "number": 88, "url": "https://example/pr/88", "isDraft": True,
                "headRefOid": "commit123", "baseRefName": "main",
            }] if state["pr"] else []
            return CommandResult(0, json.dumps(value))
        if args[:3] == ("gh", "pr", "create"):
            state["pr"] = True
            state["creates"] += 1
            return CommandResult(0, "https://example/pr/88\n")
        return CommandResult(0)

    monkeypatch.setattr(control, "durable_workspace", lambda task_id: {
        "worktree_path": str(tmp_path), "worktree_head_sha": "base123",
        "repository_base_sha": "base123", "accepted_checkpoint": "COMPLETE",
    })
    controller = PublicationController(
        store=store, control_store=control, autonomy=autonomy, runner=runner
    )
    first = controller.publish(
        task.id, window_id=window.id, base_branch="main", allowed_paths=["allowed"]
    )
    second = controller.publish(
        task.id, window_id=window.id, base_branch="main", allowed_paths=["allowed"]
    )
    assert first.status == second.status == "COMPLETE"
    assert first.pr_number == 88
    assert state["pushes"] == 1
    assert state["creates"] == 1


def test_publication_fails_closed_on_path_outside_allowlist(tmp_path, monkeypatch):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    task = _validated_task(store)
    window = _window(autonomy)

    def runner(argv, cwd):
        args = tuple(argv)
        if args[:3] == ("git", "rev-parse", "--show-toplevel"):
            return CommandResult(0, str(tmp_path) + "\n")
        if args[:3] == ("git", "rev-parse", "HEAD"):
            return CommandResult(0, "base123\n")
        if args[:3] == ("git", "status", "--porcelain=v1"):
            return CommandResult(0, "?? forbidden.txt\n")
        return CommandResult(0)

    monkeypatch.setattr(control, "durable_workspace", lambda task_id: {
        "worktree_path": str(tmp_path), "worktree_head_sha": "base123",
    })
    controller = PublicationController(
        store=store, control_store=control, autonomy=autonomy, runner=runner
    )
    with pytest.raises(TaskStoreError, match="outside_allowlist"):
        controller.publish(
            task.id, window_id=window.id, base_branch="main", allowed_paths=["allowed"]
        )


from test_goal_functional_checks import goal_checks
from test_model_review_execution import review_setup
from reverse_agent.platform_v1 import artifact_handoff
from test_model_review_feedback import rejected, repair_and_review


def artifact_publisher(setup):
    store = setup[0]
    control = PlatformControlStore(store)
    goal = control.get_goal(control.goal_id_for_task(setup[2]))
    store._conn.execute("UPDATE platform_autonomous_windows SET capabilities_json = ?",
        (json.dumps(["execute_task", "validate_only", "open_draft_pr", "land_reviewed_pr"]),))
    remote = {"head": "", "creates": 0, "pushes": [], "pr": False}
    def runner(argv, cwd):
        if argv[:2] == ("git", "push"):
            remote["head"] = argv[3].split(":")[0]
            remote["pushes"].append(argv[3])
            return CommandResult(0)
        if argv[:2] == ("git", "ls-remote"):
            if not remote["head"]:
                return CommandResult(0)
            return CommandResult(0, remote["head"] + "\trefs/heads/nerelan/" + goal.id)
        if argv[:2] == ("git", "merge-base"):
            # The fake remote only holds the head it was pushed.
            return CommandResult(0 if argv[3] == argv[4] else 1)
        if argv[:2] == ("git", "fetch"):
            return CommandResult(0)
        if argv[:2] in {("git", "rev-parse"), ("git", "rev-list")}:
            artifact = next(artifact_handoff._load_evidence(store.get_task(row["task_id"]),
                artifact_handoff.ACCEPTED_CATEGORY, store.get_task(row["task_id"]).execution_id)
                for row in control.list_goal_tasks(goal.id) if row["plan_task_id"] == "A")
            if argv[1] == "rev-list":
                return CommandResult(0, artifact["commit"] + " " + artifact["source_head"])
            return CommandResult(0, artifact["tree"] if argv[2].endswith("^{tree}") else artifact["commit"])
        if argv[:3] == ("gh", "pr", "create"):
            remote["creates"] += 1
            remote["pr"] = True
            return CommandResult(0)
        if argv[:3] == ("gh", "pr", "list"):
            return CommandResult(0, json.dumps([{"number": 1266, "url": "https://example/pr/1266",
                "isDraft": True, "headRefOid": remote["head"], "baseRefName": "main"}] if remote["pr"] else []))
        pytest.fail(f"unexpected command {argv}")
    publication = PublicationController(store=store, control_store=control,
        autonomy=AutonomyService(control_store=control, capabilities=CapabilityRegistry()), runner=runner)
    return publication, control, goal, remote


LATER_STEP_HEAD = "c" * 40


def remote_branch_publisher(setup, *, remote_head, visible_from=1, contains=True):
    """Publisher whose fake remote branch already carries the artifact commit."""
    store = setup[0]
    control = PlatformControlStore(store)
    goal = control.get_goal(control.goal_id_for_task(setup[2]))
    store._conn.execute("UPDATE platform_autonomous_windows SET capabilities_json = ?",
        (json.dumps(["execute_task", "validate_only", "open_draft_pr", "land_reviewed_pr"]),))
    row = next(row for row in control.list_goal_tasks(goal.id) if row["plan_task_id"] == "A")
    producer = store.get_task(row["task_id"])
    artifact = artifact_handoff._load_evidence(producer, artifact_handoff.ACCEPTED_CATEGORY,
                                               producer.execution_id)
    branch = "nerelan/" + goal.id
    head = artifact["commit"] if remote_head == "artifact" else remote_head
    remote = {"pushes": [], "creates": 0, "probes": 0}

    def runner(argv, cwd):
        args = tuple(argv)
        if args[:2] == ("git", "ls-remote"):
            remote["probes"] += 1
            if remote["probes"] < visible_from:
                return CommandResult(0)
            return CommandResult(0, head + "\trefs/heads/" + branch)
        if args[:2] == ("git", "merge-base"):
            return CommandResult(0 if contains else 1)
        if args[:2] == ("git", "fetch"):
            return CommandResult(0)
        if args[:2] == ("git", "rev-parse"):
            return CommandResult(0, artifact["tree"] if args[2].endswith("^{tree}")
                                 else artifact["commit"])
        if args[:2] == ("git", "rev-list"):
            return CommandResult(0, artifact["commit"] + " " + artifact["source_head"])
        if args[:2] == ("git", "push"):
            remote["pushes"].append(args[3])
            return CommandResult(1, stderr=(
                'warning: "F:/workbuddy/git-credential-manager.exe" store: No such file\n'
                " ! [rejected] " + artifact["commit"] + " -> " + branch + " (non-fast-forward)\n"
                "error: failed to push some refs"))
        if args[:3] == ("gh", "pr", "list"):
            return CommandResult(0, json.dumps([{"number": 1266, "url": "https://example/pr/1266",
                "isDraft": True, "headRefOid": head, "baseRefName": "main"}]))
        if args[:3] == ("gh", "pr", "create"):
            remote["creates"] += 1
            return CommandResult(0)
        pytest.fail(f"unexpected command {args}")

    publication = PublicationController(store=store, control_store=control,
        autonomy=AutonomyService(control_store=control, capabilities=CapabilityRegistry()),
        runner=runner)
    return publication, control, goal, remote


def test_retained_publication_reuses_goal_branch_and_draft_across_repairs(review_setup):
    publication, control, goal, remote = artifact_publisher(review_setup)
    first = publication.publish_artifact(review_setup[2], window_id=goal.window_id, goal_id=goal.id)
    store, control, service, goal_id = rejected(review_setup)
    repair, _, result = repair_and_review(review_setup, service, goal_id, '{"verdict":"ACCEPT","findings":[]}')
    assert result.success
    second = publication.publish_artifact(repair, window_id=goal.window_id, goal_id=goal.id)
    replay = publication.publish_artifact(repair, window_id=goal.window_id, goal_id=goal.id)
    assert first.pr_number == second.pr_number == replay.pr_number == 1266
    assert first.branch == second.branch == "nerelan/" + goal.id
    assert first.commit_sha != second.commit_sha
    assert remote["creates"] == 1
    assert all(push.endswith(":refs/heads/" + first.branch) for push in remote["pushes"])


def test_artifact_publication_refuses_unverified_output(review_setup, monkeypatch):
    publication, control, goal, remote = artifact_publisher(review_setup)
    from reverse_agent.platform_v1 import functional_validation
    monkeypatch.setattr(functional_validation, "functional_evidence", lambda task: {"verified": False})
    with pytest.raises(TaskStoreError, match="unverified"):
        publication.publish_artifact(review_setup[2], window_id=goal.window_id, goal_id=goal.id)
    assert not remote["pushes"] and remote["creates"] == 0


@pytest.mark.parametrize("number, objective, closes", [
    (1438, "Resolve the issue", True), (None, "free text", False), (1438, "x" * 12_000, False)])
def test_the_pr_closes_only_the_issue_its_goal_was_made_from(review_setup, monkeypatch, number, objective, closes):
    from dataclasses import replace
    from reverse_agent.platform_v1 import goal_source_issue
    publication, control, goal, remote = artifact_publisher(review_setup)
    monkeypatch.setattr(goal_source_issue, "source_issue", lambda current: number)
    read = control.get_goal
    monkeypatch.setattr(control, "get_goal", lambda goal_id: replace(read(goal_id), objective=objective))
    bodies, run = [], publication.runner

    def runner(argv, cwd):
        if argv[:3] == ("gh", "pr", "create"):
            bodies.append(argv[argv.index("--body") + 1])
        return run(argv, cwd)
    publication.runner = runner
    publication.publish_artifact(review_setup[2], window_id=goal.window_id, goal_id=goal.id)
    assert len(bodies) == 1 and ("Closes #1438" in bodies[0].splitlines()) is closes


def test_sync_round_limit_body_updates_existing_draft_pr(review_setup):
    from reverse_agent.platform_v1.publication_controller import CommandResult

    publication, control, goal, _remote = artifact_publisher(review_setup)
    producer = review_setup[2]
    pr_state = {"body": "Retained functionally validated artifact. Independent review pending."}
    edits = []
    base_run = publication.runner

    def runner(argv, cwd):
        if argv[:3] == ("gh", "pr", "create"):
            pr_state["body"] = argv[argv.index("--body") + 1]
            return base_run(argv, cwd)
        if argv[:3] == ("gh", "pr", "view"):
            return CommandResult(0, json.dumps({"body": pr_state["body"], "isDraft": True}))
        if argv[:3] == ("gh", "pr", "edit"):
            body = argv[argv.index("--body") + 1]
            pr_state["body"] = body
            edits.append(body)
            return CommandResult(0)
        return base_run(argv, cwd)

    publication.runner = runner
    publication.publish_artifact(producer, window_id=goal.window_id, goal_id=goal.id)

    review_task = next(
        row["task_id"] for row in control.list_goal_tasks(goal.id)
        if row["plan_task_id"] != "A"
    )
    control.task_store._conn.execute(
        "UPDATE tasks SET status = 'BLOCKED', failure_classification = 'model_review_round_limit', "
        "failure_detail = ? WHERE id = ?",
        (json.dumps({
            "handoff_action": "open_draft_pr",
            "open_findings": [{"severity": "high", "path": "a.py", "line": 10, "message": "Fix missing check"}],
            "omitted_open_findings": 2,
        }), review_task),
    )
    control.task_store._conn.commit()

    assert publication.sync_round_limit_body(producer, goal_id=goal.id) is True
    assert len(edits) == 1
    assert "Retained functionally validated artifact" in pr_state["body"]
    assert "### Open Review Findings (Round Limit Reached)" in pr_state["body"]
    assert "[HIGH] a.py:10: Fix missing check" in pr_state["body"]
    assert "(+2 additional open findings omitted)" in pr_state["body"]
    # Second call with identical findings is a no-op (idempotent).
    assert publication.sync_round_limit_body(producer, goal_id=goal.id) is False
    assert len(edits) == 1


@pytest.mark.parametrize(("stderr", "expected"), [
    ("warning: " + "x" * 240 + "\n ! [rejected] older -> goal (non-fast-forward)\n"
     "error: failed to push some refs", "! [rejected] older -> goal (non-fast-forward)"),
    ("warning: helper unavailable\nfatal: repository not found", "fatal: repository not found"),
    ("warning: helper unavailable\nlast diagnostic", "last diagnostic"),
    ("", ""),
])
def test_publication_git_error_prefers_actionable_detail(tmp_path, stderr, expected):
    controller = PublicationController(
        store=None, control_store=None, autonomy=None,
        runner=lambda *_: CommandResult(1, stderr=stderr),
    )
    with pytest.raises(TaskStoreError) as failure:
        controller._git(tmp_path, "push", "origin")
    assert str(failure.value) == f"git_command_failed:push:{expected}"


def test_pending_publication_settles_without_push_when_the_branch_holds_the_commit(review_setup):
    """#1955: the artifact is already on the goal branch, so no push may happen."""
    publication, control, goal, remote = remote_branch_publisher(review_setup, remote_head="artifact")
    record = publication.publish_artifact(review_setup[2], window_id=goal.window_id, goal_id=goal.id)
    assert record.status == "COMPLETE"
    assert record.pr_number == 1266
    assert remote["pushes"] == []
    assert remote["creates"] == 0


def test_pending_publication_settles_without_push_when_a_later_step_advanced_the_branch(review_setup):
    """#1955: a later step moved the goal branch past this artifact: never re-push it."""
    publication, control, goal, remote = remote_branch_publisher(
        review_setup, remote_head=LATER_STEP_HEAD)
    # The artifact is published, so the row settles at PUSHED. The Draft PR now
    # carries the later step's head, which the landing gate still owns.
    with pytest.raises(TaskStoreError, match="publication_pr_head_or_draft_mismatch"):
        publication.publish_artifact(review_setup[2], window_id=goal.window_id, goal_id=goal.id)
    assert remote["pushes"] == []
    record = control.get_publication(review_setup[2])
    assert record.status == "PUSHED"
    assert record.commit_sha


def test_a_rejected_push_settles_when_the_branch_already_carried_the_artifact(review_setup):
    """#1955: the branch holds the artifact even though the push itself failed."""
    publication, control, goal, remote = remote_branch_publisher(
        review_setup, remote_head="artifact", visible_from=2)
    record = publication.publish_artifact(review_setup[2], window_id=goal.window_id, goal_id=goal.id)
    assert record.status == "COMPLETE"
    assert len(remote["pushes"]) == 1
    assert control.get_publication(review_setup[2]).status == "COMPLETE"


def test_a_rejected_push_the_branch_does_not_carry_reports_the_rejection(review_setup):
    """#1955: a real rejection keeps the actionable git line and stays retryable."""
    publication, control, goal, remote = remote_branch_publisher(
        review_setup, remote_head=LATER_STEP_HEAD, contains=False)
    with pytest.raises(TaskStoreError) as failure:
        publication.publish_artifact(review_setup[2], window_id=goal.window_id, goal_id=goal.id)
    message = str(failure.value)
    assert message.startswith("git_command_failed:push:")
    assert "! [rejected]" in message
    assert "credential-manager" not in message
    assert len(remote["pushes"]) == 1
    assert control.get_publication(review_setup[2]).status == "PENDING"
