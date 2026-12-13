import json
from pathlib import Path
from types import SimpleNamespace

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
from reverse_agent.platform_v1 import artifact_handoff, publication_controller
from test_model_review_feedback import rejected, repair_and_review
from test_supervisor_requests import state  # noqa: F401 - shared fixture (rootdir import mode)
from test_owner_window import setup  # noqa: F401 - shared fixture (rootdir import mode)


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


@pytest.mark.parametrize("change", ["head", "ready", "closed", "merged", "base", "fork", "same",
                                    "network", "ambiguous", "old_pushed", "matching_pushed"])
def test_late_review_only_reuses_the_recorded_pr(review_setup, change):
    publisher, store, goal, remote = artifact_publisher(review_setup)
    task = review_setup[2]
    kwargs = dict(window_id=goal.window_id, goal_id=goal.id)
    first = publisher.publish_artifact(task, **kwargs)
    landing = store.ensure_landing(repository=goal.repository, goal_id=goal.id, pr_number=first.pr_number,
                                   head_sha=first.commit_sha, review_round=1)
    store.schedule_landing(landing["identity"], expected_phase="PENDING", phase="BLOCKED")
    pr = dict(number=first.pr_number, url=first.pr_url, state="OPEN", isDraft=True, baseRefName="main",
              headRefName=first.branch, headRefOid=first.commit_sha, isCrossRepository=False)
    if change in ("head", "old_pushed"):
        pr["headRefOid"] = remote["head"] = LATER_STEP_HEAD
    if change in ("old_pushed", "matching_pushed"):
        # The previous host could already have lost the publication's PR link.
        store._conn.execute("UPDATE platform_publications SET status='PUSHED', pr_number=0, pr_url='' "
                            "WHERE task_id=?", (task,))
    if change in ("closed", "merged"):
        remote["pr"] = False
        pr["state"] = change.upper()
    if change == "ready":
        pr["isDraft"] = False
    if change == "base":
        pr["baseRefName"] = "elsewhere"
    if change == "fork":
        pr["isCrossRepository"] = True
    if change == "ambiguous":
        pr.pop("isDraft")
    before = store.get_publication(task)
    run, seen = publisher.runner, []

    def inspect(argv, cwd):
        if argv[:3] == ("gh", "pr", "view"):
            assert argv[3] == str(first.pr_number) and goal.repository in argv
            seen.append(argv)
            return CommandResult(1) if change == "network" else CommandResult(0, json.dumps(pr))
        if argv[:2] == ("git", "merge-base"):
            return CommandResult(0)  # a correction carries the old head as an ancestor
        return run(argv, cwd)

    publisher.runner = inspect
    if change in ("same", "matching_pushed"):
        recovered = publisher.publish_artifact(task, **kwargs)
        assert recovered.pr_number == first.pr_number and recovered.pr_url == first.pr_url
        assert recovered.status == before.status
    else:
        with pytest.raises(TaskStoreError):
            publisher.publish_artifact(task, **kwargs)
    assert store.get_publication(task) == before
    assert len(seen) == 1 and remote["creates"] == 1 and len(remote["pushes"]) == 1
    parked = store.get_landing(landing["identity"])
    assert parked["phase"] == "BLOCKED"
    expected = "" if change in {"same", "network", "ambiguous", "matching_pushed"} else "publication_pr_head_or_draft_mismatch"
    assert parked["parking_reason"] == expected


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


def test_repair_publication_stays_bound_to_the_original_draft(review_setup):
    publisher, control, goal, remote = artifact_publisher(review_setup)
    kwargs = dict(window_id=goal.window_id, goal_id=goal.id)
    first = publisher.publish_artifact(review_setup[2], **kwargs)
    landing = control.ensure_landing(repository=goal.repository, goal_id=goal.id, pr_number=first.pr_number,
                                     head_sha=first.commit_sha, review_round=1)
    store, control, service, goal_id = rejected(review_setup)
    repair, _, result = repair_and_review(review_setup, service, goal_id, '{"verdict":"ACCEPT","findings":[]}')
    assert result.success
    task = store.get_task(repair)
    head = artifact_handoff._load_evidence(task, artifact_handoff.ACCEPTED_CATEGORY, task.execution_id)["commit"]
    runner = publisher.runner
    peer_store = TaskStore(store.db_path)
    peer = PlatformControlStore(peer_store)

    def observe(argv, cwd):
        if argv[:3] == ("gh", "pr", "view"):
            assert argv[3] == str(first.pr_number)
            if race == "finish":
                peer.finish_landing_tick(landing["identity"], "COMPLETE", "", 0)
            return CommandResult(0, json.dumps(dict(number=first.pr_number, url=first.pr_url,
                state="CLOSED" if race == "close" else "OPEN", isDraft=True, headRefName=first.branch,
                baseRefName="main", headRefOid=remote["head"], isCrossRepository=False)))
        if argv[:2] == ("git", "merge-base"):
            assert argv[2:] == ("--is-ancestor", first.commit_sha, head)
            return CommandResult(0)
        if argv[0] == "gh":
            pytest.fail("A repair must never search for or create another PR")
        return runner(argv, cwd)

    publisher.runner = observe
    try:
        for race in ("finish", "close", "normal"):
            before = peer.finish_landing_tick(landing["identity"], "BLOCKED", "", 0)
            if race != "normal":
                with pytest.raises(TaskStoreError):
                    publisher.publish_artifact(repair, repair_of=before, **kwargs)
                assert len(remote["pushes"]) == 1 and peer.get_publication(repair) is None
                continue
            complete = publisher.publish_artifact(repair, repair_of=before, **kwargs)
            assert complete.pr_number == first.pr_number and complete.commit_sha == head
            replay = publisher.publish_artifact(repair, repair_of=before, **kwargs)
            assert replay.pr_number == first.pr_number and len(remote["pushes"]) == 2
    finally:
        peer_store._conn.close()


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


PUBLICATION_WINDOW_CAPABILITIES = ("execute_task", "validate_only", "open_draft_pr",
                                   "land_reviewed_pr")


def pending_receipt_publisher(setup, monkeypatch, tmp_path, *, remote_head="artifact",
                               contains=True, capabilities=PUBLICATION_WINDOW_CAPABILITIES,
                               goal_status="COMPLETED"):
    """A publisher whose fake remote goal branch may already carry the artifact.

    The fake remote refuses every push and every GitHub call: the receipt
    reconciliation must never make one.
    """
    store = setup[0]
    control = PlatformControlStore(store)
    goal_id = control.goal_id_for_task(setup[2])
    store._conn.execute("UPDATE platform_goals SET status = ? WHERE id = ?", (goal_status, goal_id))
    goal = control.get_goal(goal_id)
    store._conn.execute("UPDATE platform_autonomous_windows SET capabilities_json = ?",
                        (json.dumps(list(capabilities)),))
    row = next(item for item in control.list_goal_tasks(goal.id) if item["plan_task_id"] == "A")
    producer = store.get_task(row["task_id"])
    artifact = artifact_handoff._load_evidence(producer, artifact_handoff.ACCEPTED_CATEGORY,
                                               producer.execution_id)
    branch = "nerelan/" + goal.id
    head = artifact["commit"] if remote_head == "artifact" else remote_head
    seen = {"probes": [], "resolved": [], "on_probe": None}

    def runner(argv, cwd):
        args = tuple(argv)
        if args[:2] == ("git", "ls-remote"):
            seen["probes"].append(args)
            if seen["on_probe"] is not None:
                seen["on_probe"]()
            return CommandResult(0, (head + "\trefs/heads/" + branch) if head else "")
        if args[:2] == ("git", "merge-base"):
            return CommandResult(0 if contains else 1)
        if args[:2] == ("git", "fetch"):
            return CommandResult(0)
        if args[:2] == ("git", "push"):
            pytest.fail("the reconciliation must never push")
        if args[:1] == ("gh",):
            pytest.fail("the reconciliation must never touch a Draft PR")
        pytest.fail(f"unexpected command {args}")

    def resolver(repository):
        seen["resolved"].append(repository)
        return SimpleNamespace(repository=repository, repo_dir=tmp_path)

    monkeypatch.setattr(publication_controller, "resolve_repository_workspace", resolver)
    publication = PublicationController(
        store=store, control_store=control,
        autonomy=AutonomyService(control_store=control, capabilities=CapabilityRegistry()),
        runner=runner)
    control.upsert_publication(task_id=producer.id, repository=goal.repository,
                                base_branch="main", branch=branch, status="PENDING",
                                request_digest="pending-receipt-digest",
                                commit_sha=artifact["commit"])
    return publication, control, goal, producer, artifact, seen


@pytest.mark.parametrize("goal_status", ["BLOCKED", "COMPLETED", "SUPERSEDED"])
def test_reconciliation_settles_a_pending_receipt_whose_artifact_already_landed(
        review_setup, monkeypatch, tmp_path, goal_status):
    """The archived receipt says PENDING; the remote goal branch carries the artifact."""
    publication, control, goal, producer, artifact, seen = pending_receipt_publisher(
        review_setup, monkeypatch, tmp_path, remote_head=LATER_STEP_HEAD, goal_status=goal_status)
    goal_before = control.get_goal(goal.id)
    task_before = control.task_store.get_task(producer.id)
    result = publication.reconcile_pending_publication(
        producer.id, goal_id=goal.id, requested_by="owner", reason="archived row")
    assert result["outcome"] == "reconciled"
    assert result["status"] == "PUSHED"
    assert result["remote_head"] == LATER_STEP_HEAD
    record = control.get_publication(producer.id)
    assert record.status == "PUSHED"
    assert record.commit_sha == artifact["commit"]
    assert (record.pr_number, record.pr_url) == (0, "")
    assert record.request_digest == "pending-receipt-digest"
    assert seen["resolved"] == [goal.repository]
    assert seen["probes"] == [("git", "ls-remote", "origin", "refs/heads/nerelan/" + goal.id)]
    # No Goal or Task outcome changed: only the receipt moved.
    goal_after = control.get_goal(goal.id)
    assert (goal_after.status, goal_after.revision) == (goal_before.status, goal_before.revision)
    assert control.task_store.get_task(producer.id).status == task_before.status


def test_reconciliation_is_idempotent(review_setup, monkeypatch, tmp_path):
    """A settled receipt stays settled and unchanged when the Owner asks again."""
    publication, control, goal, producer, artifact, seen = pending_receipt_publisher(
        review_setup, monkeypatch, tmp_path, remote_head=LATER_STEP_HEAD)
    first = publication.reconcile_pending_publication(producer.id, goal_id=goal.id)
    settled = control.get_publication(producer.id)
    second = publication.reconcile_pending_publication(producer.id, goal_id=goal.id)
    assert first["outcome"] == "reconciled"
    assert second["outcome"] == "already_settled"
    assert control.get_publication(producer.id) == settled


def test_reconciliation_keeps_the_receipt_when_the_remote_is_unknown(
        review_setup, monkeypatch, tmp_path):
    """An unobservable branch keeps the receipt and says why."""
    publication, control, goal, producer, artifact, seen = pending_receipt_publisher(
        review_setup, monkeypatch, tmp_path, remote_head="")
    result = publication.reconcile_pending_publication(producer.id, goal_id=goal.id)
    assert result["outcome"] == "retained"
    assert result["detail"] == "remote_unknown"
    assert control.get_publication(producer.id).status == "PENDING"


def test_reconciliation_keeps_the_receipt_when_the_remote_diverged(
        review_setup, monkeypatch, tmp_path):
    """A branch that does not carry the artifact keeps the receipt and says why."""
    publication, control, goal, producer, artifact, seen = pending_receipt_publisher(
        review_setup, monkeypatch, tmp_path, remote_head=LATER_STEP_HEAD, contains=False)
    result = publication.reconcile_pending_publication(producer.id, goal_id=goal.id)
    assert result["outcome"] == "retained"
    assert result["detail"] == "remote_divergent"
    assert result["remote_head"] == LATER_STEP_HEAD
    assert control.get_publication(producer.id).status == "PENDING"


def test_reconciliation_never_overwrites_a_concurrent_publication(
        review_setup, monkeypatch, tmp_path):
    """A publication that moved the receipt while the branch was read wins."""
    publication, control, goal, producer, artifact, seen = pending_receipt_publisher(
        review_setup, monkeypatch, tmp_path, remote_head=LATER_STEP_HEAD)

    def concurrent_publication():
        control.upsert_publication(task_id=producer.id, repository=goal.repository,
                                   base_branch="main", branch="nerelan/" + goal.id,
                                   status="COMPLETE", request_digest="pending-receipt-digest",
                                   commit_sha=artifact["commit"], pr_number=42,
                                   pr_url="https://example/pr/42")

    seen["on_probe"] = concurrent_publication
    result = publication.reconcile_pending_publication(producer.id, goal_id=goal.id)
    assert result["outcome"] == "retained"
    assert result["detail"] == "receipt_changed"
    record = control.get_publication(producer.id)
    assert record.status == "COMPLETE"
    assert record.pr_number == 42


def test_reconciliation_refuses_without_the_publication_authority(
        review_setup, monkeypatch, tmp_path):
    """Without the window capability the receipt stays untouched and unobserved."""
    publication, control, goal, producer, artifact, seen = pending_receipt_publisher(
        review_setup, monkeypatch, tmp_path, capabilities=("execute_task", "validate_task"))
    with pytest.raises(TaskStoreError, match="publication_reconcile_denied_by_window"):
        publication.reconcile_pending_publication(producer.id, goal_id=goal.id)
    assert control.get_publication(producer.id).status == "PENDING"
    assert seen["probes"] == []


def test_reconciliation_refuses_when_the_window_is_not_active(
        review_setup, monkeypatch, tmp_path):
    """A stopped window cannot settle an archived receipt."""
    publication, control, goal, producer, artifact, seen = pending_receipt_publisher(
        review_setup, monkeypatch, tmp_path)
    control.stop_window(goal.window_id, reason="owner stopped the window")
    with pytest.raises(TaskStoreError, match="publication_reconcile_no_active_window"):
        publication.reconcile_pending_publication(producer.id, goal_id=goal.id)
    assert control.get_publication(producer.id).status == "PENDING"
    assert seen["probes"] == []


def test_reconciliation_preserves_receipt_when_owner_stops_during_probe(
        review_setup, monkeypatch, tmp_path):
    publication, control, goal, producer, _, seen = pending_receipt_publisher(
        review_setup, monkeypatch, tmp_path, remote_head=LATER_STEP_HEAD)
    before = control.get_publication(producer.id)
    seen["on_probe"] = lambda: control.stop_window(goal.window_id, reason="owner stopped the window")

    with pytest.raises(TaskStoreError, match="publication_reconcile_no_active_window"):
        publication.reconcile_pending_publication(producer.id, goal_id=goal.id)

    assert control.get_window(goal.window_id).status == "STOPPED"
    assert control.get_publication(producer.id) == before


def test_reconciliation_preserves_receipt_of_running_goal(review_setup, monkeypatch, tmp_path):
    publication, control, goal, producer, _, seen = pending_receipt_publisher(
        review_setup, monkeypatch, tmp_path, goal_status="RUNNING")
    before = control.get_publication(producer.id)

    result = publication.reconcile_pending_publication(producer.id, goal_id=goal.id)

    assert result["outcome"] == "retained"
    assert result["detail"] == "goal_not_archived"
    assert control.get_publication(producer.id) == before
    assert seen["probes"] == []


@pytest.mark.parametrize(("change", "error"), [
    ("status = 'RUNNING'", "publication_reconcile_goal_not_archived"),
    ("revision = revision + 1", "publication_reconcile_goal_changed"),
])
def test_reconciliation_preserves_receipt_when_goal_changes_during_probe(
        review_setup, monkeypatch, tmp_path, change, error):
    publication, control, goal, producer, _, seen = pending_receipt_publisher(
        review_setup, monkeypatch, tmp_path, goal_status="BLOCKED", remote_head=LATER_STEP_HEAD)
    before = control.get_publication(producer.id)

    def change_goal():
        control._conn.execute(f"UPDATE platform_goals SET {change} WHERE id = ?", (goal.id,))

    seen["on_probe"] = change_goal
    with pytest.raises(TaskStoreError, match=error):
        publication.reconcile_pending_publication(producer.id, goal_id=goal.id)

    assert control.get_publication(producer.id) == before


def test_reconciliation_keeps_a_receipt_that_is_not_the_goal_branch(
        review_setup, monkeypatch, tmp_path):
    """A receipt of another branch is not this Goal's publication."""
    publication, control, goal, producer, artifact, seen = pending_receipt_publisher(
        review_setup, monkeypatch, tmp_path)
    control._conn.execute("UPDATE platform_publications SET branch = ? WHERE task_id = ?",
                          ("agent/task-legacy", producer.id))
    result = publication.reconcile_pending_publication(producer.id, goal_id=goal.id)
    assert result["outcome"] == "retained"
    assert result["detail"] == "branch_mismatch"
    assert control.get_publication(producer.id).status == "PENDING"
    assert seen["probes"] == []


def test_reconciliation_keeps_a_receipt_whose_artifact_does_not_match(
        review_setup, monkeypatch, tmp_path):
    """A receipt whose stored commit is not the retained artifact is ambiguous."""
    publication, control, goal, producer, artifact, seen = pending_receipt_publisher(
        review_setup, monkeypatch, tmp_path)
    control.upsert_publication(task_id=producer.id, repository=goal.repository,
                                base_branch="main", branch="nerelan/" + goal.id,
                                status="PENDING", request_digest="pending-receipt-digest",
                                commit_sha="a" * 40)
    result = publication.reconcile_pending_publication(producer.id, goal_id=goal.id)
    assert result["outcome"] == "retained"
    assert result["detail"] == "artifact_mismatch"
    assert control.get_publication(producer.id).commit_sha == "a" * 40
    assert seen["probes"] == []


def test_reconciliation_refuses_a_goal_that_is_not_the_task_goal(
        review_setup, monkeypatch, tmp_path):
    """A receipt is only settled under the Goal its task belongs to."""
    publication, control, goal, producer, artifact, seen = pending_receipt_publisher(
        review_setup, monkeypatch, tmp_path)
    with pytest.raises(TaskStoreError, match="publication_reconcile_goal_mismatch"):
        publication.reconcile_pending_publication(producer.id, goal_id="goal-other")
    assert control.get_publication(producer.id).status == "PENDING"
    assert seen["probes"] == []


def test_the_supervisor_request_reaches_the_receipt_reconciliation(setup, state, monkeypatch):
    """The Owner-supervised request reaches the reconciliation and names who asked."""
    from reverse_agent.platform_v1.supervisor_requests import DIRECTORY, SupervisorRequests
    calls = []

    class StubPublication:
        def reconcile_pending_publication(self, task_id, **kwargs):
            calls.append((task_id, kwargs))
            return {"outcome": "reconciled", "status": "PUSHED"}

    monkeypatch.setattr(setup.host, "_publication_controller", StubPublication(), raising=False)
    directory = state.parent / DIRECTORY
    directory.mkdir(exist_ok=True)
    (directory / "r0000001.request.json").write_text(json.dumps({
        "action": "reconcile_publication", "task_id": "task-1", "goal_id": "goal-1",
        "window_id": "window-1", "reason": "archived row\x07", "requested_by": "Owner"}),
        encoding="utf-8")
    assert SupervisorRequests(setup.host).poll_once() == 1
    answer = json.loads((directory / "r0000001.result.json").read_text(encoding="utf-8"))
    assert answer == {"ok": True, "action": "reconcile_publication",
                      "result": {"outcome": "reconciled", "status": "PUSHED"}}
    assert calls == [("task-1", {"goal_id": "goal-1", "window_id": "window-1",
                                 "requested_by": "Owner", "reason": "archived row"})]
    (directory / "r0000002.request.json").write_text(json.dumps({
        "action": "reconcile_publication", "task_id": "task 1"}), encoding="utf-8")
    assert SupervisorRequests(setup.host).poll_once() == 1
    invalid = json.loads((directory / "r0000002.result.json").read_text(encoding="utf-8"))
    assert invalid["error"] == "supervisor_request_invalid"
