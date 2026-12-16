"""Provider-free composition of the exact-head landing gates and scheduler."""
from functools import partial

import pytest

from reverse_agent import landing_review
from reverse_agent.platform_v1 import control_store as control_module
from reverse_agent.platform_v1.autonomy import AutonomyService
from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.goal_service import GoalService
from reverse_agent.platform_v1.landing_loop import LandingLoopController
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.task_runtime import ExecutorRouter
from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator

from test_landing_loop import ProgressGitHub, setup_loop
from test_landing_review import _git, repo  # noqa: F401
from test_unattended_coordinator import _ready_fixture


@pytest.mark.parametrize("hold", ["ci", "review"])
def test_exact_head_landing_holds_only_its_own_work(repo, tmp_path, monkeypatch, hold):
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    def commit_artifact(content):
        (repo / "app.py").write_text(repr(content) + "\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-qm", content)
        return _git(repo, "rev-parse", "HEAD")

    old_head = commit_artifact("old artifact")
    head = commit_artifact("changed artifact")  # A non-merge, so review cannot carry over.

    path = tmp_path / "landing.sqlite3"
    control, window, unused, _, _ = setup_loop(path, capabilities=("land_reviewed_pr", "execute_task"))
    goal = control.create_goal(title="Candidate landing", objective="Land the exact artifact",
        repository=unused["repository"], idempotency_key="exact-head", window_id=window.id)
    state = control.ensure_landing(repository=goal.repository, goal_id=goal.id, pr_number=1267,
                                   head_sha=head, review_round=1)
    identity = state["identity"]
    goals = GoalService(store=control.task_store, control_store=control)
    other = goals.create({"objective": "Independent task", "repository": goal.repository,
        "idempotency_key": "independent", "executor_kind": "deterministic_fixture", "orchestration_mode": "single"})
    goals.plan(other.id, expected_revision=1, tasks=[
        {"id": "T001", "title": "Independent work", "instruction": "Run the fixture"},
    ])
    goals.approve(other.id, expected_revision=1)
    goals.launch(other.id, expected_revision=1, window_id=window.id)
    other_id = control.list_goal_tasks(other.id)[0]["task_id"]

    now = [control_module._utc_now_ms()]
    monkeypatch.setattr(control_module, "_utc_now_ms", lambda: now[0])
    github = ProgressGitHub()
    github.head = head
    reviews = [
        landing_review.ReviewEntry(f"Nerelan-Review: ACCEPT {old_head}", "reviewer", "MEMBER",
                                   "2026-12-15T00:01:00Z"),
        landing_review.ReviewEntry(f"Nerelan-Review: ACCEPT {head}", "visitor", "CONTRIBUTOR",
                                   "2026-12-15T00:02:00Z"),
    ]
    exact = landing_review.ReviewEntry(f"Nerelan-Review: ACCEPT {head}", "reviewer", "MEMBER",
                                       "2026-12-15T00:03:00Z")
    stale_check = ["baseline" if hold == "ci" else None]
    if hold == "ci":
        reviews.append(exact)

    def check_verdict(current, claim):
        github.calls.append(("verdict", claim))
        result = landing_review.evaluate_review_with_carry_over(current["head_sha"], reviews)
        return dict(passed=result.accepted, **result.to_dict())

    read_checks = github.observe_checks

    def observe_checks(current):
        result = read_checks(current)
        if stale_check[0]:
            result["checks"][stale_check[0]]["head_sha"] = old_head
        return result

    github.invoke_verdict = check_verdict
    github.observe_checks = observe_checks

    def coordinator(db):
        autonomy = AutonomyService(control_store=db, capabilities=CapabilityRegistry())
        loop = LandingLoopController(control_store=db, autonomy=autonomy, github=github)
        return UnattendedCoordinator(store=db.task_store, control_store=db, autonomy=autonomy,
            router=ExecutorRouter(), workspace_root=tmp_path, landing_loop=loop,
            task_executor=partial(_ready_fixture, db.task_store)), loop

    worker, _ = coordinator(control)
    assert worker.tick() == 1
    assert control.task_store.get_task(other_id).status == "READY_FOR_REVIEW_FIXTURE"
    blocked = control.get_landing(identity)
    assert (blocked["phase"], blocked["parking_reason"]) == (
        "WAITING", "fresh_current_head_checks_required" if hold == "ci" else "no_review_verdict_for_exact_head",
    )
    assert github.draft and not github.merged
    assert not control.landing_receipts(identity)

    if hold == "review":
        reviews.append(exact)
    stale_check[0] = None
    now[0] += 60001
    assert worker.tick() == 0
    assert not github.draft and not github.merged

    stale_check[0] = "landing-state-gate"
    now[0] += 60001
    assert worker.tick() == 0
    assert control.get_landing(identity)["parking_reason"] == "fresh_current_head_checks_required"
    assert control.landing_operation(identity, "merge") is None

    stale_check[0] = None
    now[0] += 60001
    assert worker.tick() == 0
    assert github.merged
    reopened = PlatformControlStore(TaskStore(str(path)))
    recovered, loop = coordinator(reopened)
    for _ in range(3):
        now[0] += 60001
        assert recovered.tick() == 0
        assert reopened.get_landing(identity)["phase"] == "COMPLETE"
        for operation in ("mark_ready", "merge"):
            assert loop.reconcile(identity, operation, window_id=window.id)["status"] == "SUCCEEDED"
    assert [c[0] for c in github.calls if c[0] != "verdict"] == ["mark_ready", "merge"]
    for operation in ("mark_ready", "merge"):
        assert [r["outcome"] for r in reopened.landing_receipts(identity) if r["operation"] == operation] == [
            "CLAIMED", "SUCCEEDED",
        ]
