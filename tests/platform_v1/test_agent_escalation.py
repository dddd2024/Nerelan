"""Failed agent_team tasks escalate to a stronger distinct agent (provider-free)."""
from datetime import datetime, timedelta, timezone

import pytest

from reverse_agent.platform_v1.autonomy import AutonomyService
from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
from reverse_agent.platform_v1.control_store import PlatformControlStore
import reverse_agent.platform_v1.goal_service as goal_service_module
from reverse_agent.platform_v1.goal_service import GoalService
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError

BASE = "b" * 40
ROSTER = {"simple": ("opencode", "cheap"), "coder": ("opencode", "mid"), "complex": ("claude_code", "strong")}


def _window_payload(max_retries=3):
    now = datetime.now(timezone.utc)
    return {"policy_id": "owner-window-esc", "policy_revision": 1, "owner_identity": "owner@example",
            "starts_at": (now - timedelta(seconds=5)).isoformat(), "expires_at": (now + timedelta(hours=1)).isoformat(),
            "repositories": ["dddd2024/Nerelan"], "capabilities": ["execute_task"],
            "max_concurrent_tasks": 2, "max_tasks": 10, "max_retries": max_retries, "confirmation": "ACTIVATE"}


def _launched(monkeypatch, roster=ROSTER, role="simple", checks=None, max_retries=3):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    monkeypatch.setattr(goal_service_module, "resolve_repository_workspace", lambda repository: object())
    monkeypatch.setattr(goal_service_module, "repository_base", lambda repository: BASE)

    def resolve(name):
        if name not in roster:
            raise TaskStoreError(f"agent_role_unfilled:{name}")
        return roster[name]
    goals = GoalService(store=store, control_store=control, roster_resolver=resolve)
    goal = goals.create({"objective": "Escalate on failure", "repository": "dddd2024/Nerelan",
                         "idempotency_key": f"esc-{role}", "executor_kind": "opencode",
                         "orchestration_mode": "agent_team", "binding_ref": ""})
    goals.plan(goal.id, expected_revision=1, tasks=[
        {"id": "T001", "title": "Edit docs", "instruction": "Edit docs", "agent_role": role,
         **({"validation_checks": checks} if checks else {})},
        {"id": "T002", "title": "Follow up", "instruction": "Follow up", "dependencies": ["T001"], "agent_role": "simple"},
    ])
    goals.approve(goal.id, expected_revision=1)
    window = autonomy.activate(_window_payload(max_retries))
    goals.launch(goal.id, expected_revision=1, window_id=window.id)
    return store, control, goals, goal


def _fail(store, task_id, status="FAILED", classification="patch_hygiene_failed"):
    store._conn.execute("UPDATE tasks SET status = ?, failure_classification = ? WHERE id = ?",
                        (status, classification, task_id))
    store._conn.commit()


def _link(control, goal_id, plan_task_id):
    return next(link for link in control.list_goal_tasks(goal_id) if link["plan_task_id"] == plan_task_id)


def test_failed_task_climbs_the_ladder_once_per_step_and_keeps_history(monkeypatch):
    store, control, goals, goal = _launched(monkeypatch)
    first = _link(control, goal.id, "T001")["task_id"]
    _fail(store, first)
    control.refresh_goal_status(goal.id)
    [step1] = goals.escalate_failed_tasks(goal.id)
    assert (step1["from_role"], step1["to_role"], step1["step"]) == ("simple", "coder", 1)
    assert step1["reason"] == "failed:patch_hygiene_failed"
    second = store.get_task(step1["to_task_id"])
    assert (second.executor_kind, second.binding_ref, second.status) == ("opencode", "mid", "QUEUED")
    assert _link(control, goal.id, "T001")["task_id"] == second.id
    assert store.get_task(first).status == "FAILED"  # failed evidence stays in place
    assert control.goal_id_for_task(first) == goal.id
    assert control.get_goal(goal.id).status == "RUNNING"
    assert goals.escalate_failed_tasks(goal.id) == ()  # nothing failed now: idempotent

    _fail(store, second.id)
    [step2] = goals.escalate_failed_tasks(goal.id)
    third = store.get_task(step2["to_task_id"])
    assert (step2["from_role"], step2["to_role"], step2["step"]) == ("coder", "complex", 2)
    assert (third.executor_kind, third.binding_ref, third.branch) == ("claude_code", "strong", BASE)

    _fail(store, third.id)
    assert goals.escalate_failed_tasks(goal.id) == ()  # complex is the top
    control.refresh_goal_status(goal.id)
    assert control.get_goal(goal.id).status == "BLOCKED"
    assert [row["to_role"] for row in control.list_task_escalations(goal.id)] == ["coder", "complex"]


def test_failed_checks_at_the_top_get_one_retry_by_the_same_agent(monkeypatch):
    # #1164: Sonnet missed one test, with no stronger agent left the Goal blocked on a one-line fix.
    store, control, goals, goal = _launched(monkeypatch, role="complex")
    first = _link(control, goal.id, "T001")["task_id"]
    _fail(store, first, classification="deterministic_validation_failure")
    [retry] = goals.escalate_failed_tasks(goal.id)
    assert (retry["from_role"], retry["to_role"], retry["step"]) == ("complex", "complex", 1)
    assert retry["reason"] == "failed:deterministic_validation_failure"
    again = store.get_task(retry["to_task_id"])
    assert (again.executor_kind, again.binding_ref, again.status) == ("claude_code", "strong", "QUEUED")

    _fail(store, again.id, classification="deterministic_validation_failure")
    assert goals.escalate_failed_tasks(goal.id) == ()  # only one same-agent retry
    control.refresh_goal_status(goal.id)
    assert control.get_goal(goal.id).status == "BLOCKED"


def test_quota_failures_move_the_role_to_the_guarded_stand_in_not_up_the_ladder(monkeypatch):
    roster = dict(ROSTER)
    store, control, goals, goal = _launched(monkeypatch, roster=roster, role="complex")
    first = _link(control, goal.id, "T001")["task_id"]
    _fail(store, first, classification="claude_code_turn_failed:api_error_429")
    assert goals.escalate_failed_tasks(goal.id) == ()  # the guard still answers the same agent: blocked
    roster["complex"] = ("codex", "gpt-standin")  # the guard now sees the hit and picks the stand-in
    [moved] = goals.escalate_failed_tasks(goal.id)
    assert (moved["from_role"], moved["to_role"]) == ("complex", "complex")
    assert moved["reason"] == "failed:claude_code_turn_failed:api_error_429"
    assert store.get_task(moved["to_task_id"]).binding_ref == "gpt-standin"
    # A later check failure by the stand-in still gets its one same-agent retry.
    _fail(store, moved["to_task_id"], classification="deterministic_validation_failure")
    [retry] = goals.escalate_failed_tasks(goal.id)
    assert store.get_task(retry["to_task_id"]).binding_ref == "gpt-standin"


def test_other_failures_at_the_top_still_block(monkeypatch):
    store, control, goals, goal = _launched(monkeypatch, role="complex")
    _fail(store, _link(control, goal.id, "T001")["task_id"], classification="timeout")
    assert goals.escalate_failed_tasks(goal.id) == ()


def test_provider_quota_limit_blocks_without_escalation_or_a_connection_hold(monkeypatch):
    # Retry budget (3) and a stronger alternative (simple -> coder -> complex) are both
    # available, yet a provider-side quota limit is neither skill nor an account answer.
    store, control, goals, goal = _launched(monkeypatch)
    first = _link(control, goal.id, "T001")["task_id"]
    _fail(store, first, classification="provider_quota_limit")
    assert goals.escalate_failed_tasks(goal.id) == ()
    assert store._conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2  # no replacement task
    assert control.list_task_escalations(goal.id) == ()
    assert _link(control, goal.id, "T001")["task_id"] == first
    assert store.get_task(first).status == "FAILED"
    assert store.get_task(first).failure_classification == "provider_quota_limit"
    assert control.quota_hold(first) is None  # no account hold: no shared connection is frozen
    control.refresh_goal_status(goal.id)
    assert control.get_goal(goal.id).status == "BLOCKED"  # parked for the Owner, not escalated


@pytest.mark.parametrize("status", ["BLOCKED", "CANCELLED"])
def test_blocked_and_cancelled_tasks_never_escalate(monkeypatch, status):
    store, control, goals, goal = _launched(monkeypatch)
    _fail(store, _link(control, goal.id, "T001")["task_id"], status=status, classification="policy_denied")
    assert goals.escalate_failed_tasks(goal.id) == ()


def test_escalation_skips_a_role_mapped_to_the_same_agent(monkeypatch):
    roster = {"simple": ("opencode", "cheap"), "coder": ("opencode", "cheap"), "complex": ("claude_code", "strong")}
    store, control, goals, goal = _launched(monkeypatch, roster=roster)
    _fail(store, _link(control, goal.id, "T001")["task_id"])
    [step] = goals.escalate_failed_tasks(goal.id)
    assert step["to_role"] == "complex" and store.get_task(step["to_task_id"]).binding_ref == "strong"


def test_no_escalation_without_a_stronger_agent_or_outside_team_mode(monkeypatch):
    store, control, goals, goal = _launched(monkeypatch, roster={"simple": ("opencode", "cheap"),
                                                                  "complex": ("opencode", "cheap")})
    _fail(store, _link(control, goal.id, "T001")["task_id"])
    assert goals.escalate_failed_tasks(goal.id) == ()
    plain = GoalService(store=store, control_store=control)  # no roster: never escalates
    assert plain.escalate_failed_tasks(goal.id) == ()


def test_coordinator_runs_the_escalator_after_refreshing_goals(monkeypatch):
    from reverse_agent.platform_v1.unattended_coordinator import UnattendedCoordinator
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    store, control, goals, goal = _launched(monkeypatch)
    calls = []
    coordinator = UnattendedCoordinator(store=store, control_store=control,
                                        autonomy=AutonomyService(control_store=control, capabilities=CapabilityRegistry()),
                                        router=ExecutorRouter(), workspace_root=".", goal_escalator=calls.append)
    coordinator._refresh_claimed_goals((_link(control, goal.id, "T001")["task_id"],))
    assert calls == [goal.id]

    def broken(goal_id):
        raise RuntimeError("boom")
    coordinator.goal_escalator = broken
    coordinator._refresh_claimed_goals((_link(control, goal.id, "T001")["task_id"],))
    assert coordinator._last_error == "goal_escalation_failed:RuntimeError"
    coordinator.goal_escalator = calls.append
    coordinator._refresh_claimed_goals((_link(control, goal.id, "T001")["task_id"],))
    assert coordinator._last_error == ""  # a later clean refresh reports its own outcome


def test_escalated_task_keeps_the_launch_base_when_head_moves(monkeypatch):
    from reverse_agent.platform_v1.functional_validation import load_contract
    checks = [{"profile_id": "python_pytest", "working_directory": "."}]
    store, control, goals, goal = _launched(monkeypatch, checks=checks,
                                            roster={"simple": ("opencode", "cheap"), "coder": ("codex", "mid")})
    first = store.get_task(_link(control, goal.id, "T001")["task_id"])
    assert load_contract(first)["base_commit"] == BASE
    monkeypatch.setattr(goal_service_module, "repository_base", lambda repository: "c" * 40)  # HEAD moved
    _fail(store, first.id)
    [step] = goals.escalate_failed_tasks(goal.id)
    second = store.get_task(step["to_task_id"])
    assert second.branch == BASE and load_contract(second)["base_commit"] == BASE
    assert goals.escalate_failed_tasks(goal.id) == ()  # a re-run never conflicts with the frozen contract


@pytest.mark.parametrize("classification", ["auth_provider_route_failure", "cli_unavailable",
                                            "functional_contract_conflict", "budget_exhausted",
                                            "workspace_missing",
                                            "claude_code_turn_failed:api_error_429", "claude_code_turn_failed:api_error"])
def test_infrastructure_failures_never_escalate(monkeypatch, classification):
    store, control, goals, goal = _launched(monkeypatch)
    failed_id = _link(control, goal.id, "T001")["task_id"]
    _fail(store, failed_id, classification=classification)
    assert goals.escalate_failed_tasks(goal.id) == ()
    assert goals.escalate_failed_tasks(goal.id) == ()
    if not classification.endswith("429"):  # a rate limit has its own retry path
        # The wait is visible, and repeated sweeps record it once.
        assert [e.metadata["reason"] for e in store.get_events(failed_id) if e.type == "MODEL_SELECTION_FAILED"]             == [f"automatic_retry_not_allowed:{classification}"]


def test_escalations_spend_the_window_retry_budget(monkeypatch):
    store, control, goals, goal = _launched(monkeypatch, max_retries=0)
    _fail(store, _link(control, goal.id, "T001")["task_id"])
    assert goals.escalate_failed_tasks(goal.id) == ()

    store, control, goals, goal = _launched(monkeypatch, max_retries=1)
    _fail(store, _link(control, goal.id, "T001")["task_id"])
    [step] = goals.escalate_failed_tasks(goal.id)
    _fail(store, step["to_task_id"])
    assert goals.escalate_failed_tasks(goal.id) == ()


def _claimed_unknown_failure(store, control, goal, classification, detail=""):
    task_id = _link(control, goal.id, "T001")["task_id"]
    window_id = control.get_goal(goal.id).window_id
    epoch, _ = control.claim_task(window_id=window_id, task_id=task_id, owner="host", lease_ms=60_000)
    task = store.get_task(task_id)
    store.append_usage_observation(task_id, observation_id=f"unknown-{task_id}",
        execution_id=task.execution_id, role="executor", model_id="fixture",
        provider_id="", source_kind="fixture", source_id="original", status="UNKNOWN")
    store._conn.execute("UPDATE tasks SET status = 'FAILED', failure_classification = ?, "
                        "failure_detail = ? WHERE id = ?", (classification, detail, task_id))
    store._conn.commit()
    control.complete_task_claim(window_id=window_id, task_id=task_id, owner="host", epoch=epoch, result="terminal")
    return task_id, window_id


@pytest.mark.parametrize("classification, detail", [
    ("cleanup_unconfirmed", ""),
    ("timeout", "opencode_timeout:cleanup_unconfirmed:cleanup state unknown"),
])
def test_explicit_cleanup_uncertainty_never_retries(monkeypatch, classification, detail):
    store, control, goals, goal = _launched(monkeypatch)
    task_id, _ = _claimed_unknown_failure(store, control, goal, classification, detail)
    task_before = store.get_task(task_id)
    tasks_before = store._conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    links_before = control.list_goal_tasks(goal.id)
    assert goals.escalate_failed_tasks(goal.id) == ()
    assert store._conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == tasks_before
    assert _link(control, goal.id, "T001")["task_id"] == task_id
    assert control.list_goal_tasks(goal.id) == links_before
    assert control.list_task_escalations(goal.id) == ()
    assert store.get_task(task_id) == task_before
    reservation = store._conn.execute(
        "SELECT state, observed_token_units, observed_cost_micro_units FROM platform_budget_reservations "
        "WHERE task_id = ?", (task_id,)).fetchone()
    assert tuple(reservation) == ("UNKNOWN", None, None)


def test_unknown_usage_alone_does_not_disable_ordinary_retry(monkeypatch):
    store, control, goals, goal = _launched(monkeypatch)
    task_id, _ = _claimed_unknown_failure(store, control, goal, "patch_hygiene_failed")
    [step] = goals.escalate_failed_tasks(goal.id)
    assert step["from_task_id"] == task_id
    assert store.get_task(step["to_task_id"]).status == "QUEUED"
    reservation = store._conn.execute(
        "SELECT state FROM platform_budget_reservations WHERE task_id = ?", (task_id,)).fetchone()
    assert reservation["state"] == "UNKNOWN"


def test_escalation_records_task_resolver_failure_on_failed_task(monkeypatch):
    store, control, goals, goal = _launched(monkeypatch)
    first = _link(control, goal.id, "T001")["task_id"]
    _fail(store, first)
    control.refresh_goal_status(goal.id)

    def unavailable(*args, **kwargs):
        raise TaskStoreError("no_runnable_model")

    goals.task_resolver = unavailable
    assert goals.escalate_failed_tasks(goal.id) == ()
    [event] = [e for e in store.get_events(first) if e.type == "MODEL_SELECTION_FAILED"]
    assert event.description == "no_runnable_model"
    assert event.metadata == {"reason": "no_runnable_model"}
    assert store.get_task(first).status == "FAILED"
    assert _link(control, goal.id, "T001")["task_id"] == first
    assert control.list_task_escalations(goal.id) == ()


def test_escalation_deduplicates_selection_failed_and_preserves_sweep_interval(monkeypatch):
    from reverse_agent.platform_v1 import unattended_coordinator as uc

    store, control, goals, goal = _launched(monkeypatch)
    first = _link(control, goal.id, "T001")["task_id"]
    store._conn.execute(
        "UPDATE tasks SET status = 'FAILED', failure_classification = 'api_error_429', "
        "updated_at = '2026-11-22T00:00:00Z' WHERE id = ?",
        (first,),
    )
    store._conn.commit()
    control.refresh_goal_status(goal.id)

    reason_box = ["no_runnable_model"]

    def unavailable(*args, **kwargs):
        raise TaskStoreError(reason_box[0])

    goals.task_resolver = unavailable
    sweep_calls = []

    def escalate(gid):
        sweep_calls.append(gid)
        return goals.escalate_failed_tasks(gid)

    clock = [1000.0]
    monkeypatch.setattr(uc.time, "monotonic", lambda: clock[0])
    coordinator = uc.UnattendedCoordinator.__new__(uc.UnattendedCoordinator)
    coordinator.control_store, coordinator._last_error, coordinator.goal_escalator = control, "", escalate

    # Sweep 1 records MODEL_SELECTION_FAILED once and bumps tasks.updated_at from the baseline.
    coordinator._sweep_escalations()
    assert len(sweep_calls) == 1
    first_updated_at = store.get_task(first).updated_at
    assert first_updated_at != "2026-11-22T00:00:00Z"
    assert [
        e.metadata for e in store.get_events(first) if e.type == "MODEL_SELECTION_FAILED"
    ] == [{"reason": "no_runnable_model"}]

    # Sweep 2 sees the updated_at bump from sweep 1; repeating the same failure reason must
    # not emit a second event or rewrite updated_at.
    clock[0] += 30.0
    coordinator._sweep_escalations()
    assert len(sweep_calls) == 2
    assert store.get_task(first).updated_at == first_updated_at
    assert len([e for e in store.get_events(first) if e.type == "MODEL_SELECTION_FAILED"]) == 1

    # Sweep 3 within SWEEP_REPEAT_SECONDS skips escalation because updated_at stayed stable.
    clock[0] += 30.0
    coordinator._sweep_escalations()
    assert len(sweep_calls) == 2

    # Sweep 4 after SWEEP_REPEAT_SECONDS runs again without adding a duplicate event.
    clock[0] += uc.SWEEP_REPEAT_SECONDS
    coordinator._sweep_escalations()
    assert len(sweep_calls) == 3
    assert len([e for e in store.get_events(first) if e.type == "MODEL_SELECTION_FAILED"]) == 1

    # A changed selection failure reason still appends a new event.
    reason_box[0] = "pinned_model_unavailable"
    goals.escalate_failed_tasks(goal.id)
    assert [
        e.metadata for e in store.get_events(first) if e.type == "MODEL_SELECTION_FAILED"
    ] == [{"reason": "no_runnable_model"}, {"reason": "pinned_model_unavailable"}]


def test_execution_time_review_not_independent_does_not_loop_escalations(monkeypatch):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    monkeypatch.setattr(goal_service_module, "resolve_repository_workspace", lambda repository: object())
    monkeypatch.setattr(goal_service_module, "repository_base", lambda repository: BASE)
    roster = {**ROSTER, "reviewer": ("opencode", "rev-binding")}
    goals = GoalService(store=store, control_store=control, roster_resolver=lambda name: roster[name])
    goal = goals.create({"objective": "Review independence guard", "repository": "dddd2024/Nerelan",
                         "idempotency_key": "esc-review-indep", "executor_kind": "opencode",
                         "orchestration_mode": "agent_team", "binding_ref": ""})
    checks = [{"profile_id": "python_pytest", "working_directory": "."}]
    goals.plan(goal.id, expected_revision=1, tasks=[
        {"id": "T001", "title": "Implement", "instruction": "Implement", "agent_role": "coder", "validation_checks": checks},
        {"id": "T002", "title": "Review", "instruction": "Review", "kind": "review", "agent_role": "reviewer",
         "dependencies": ["T001"], "artifact_input": {"plan_task_id": "T001"}, "validation_checks": checks},
    ])
    goals.approve(goal.id, expected_revision=1)
    window = autonomy.activate({**_window_payload(), "capabilities": ["execute_task", "validate_task"]})
    goals.launch(goal.id, expected_revision=1, window_id=window.id)

    first = _link(control, goal.id, "T001")["task_id"]
    review_id = _link(control, goal.id, "T002")["task_id"]
    store._conn.execute("UPDATE tasks SET status = 'READY_FOR_REVIEW' WHERE id = ?", (first,))
    store._conn.execute(
        "UPDATE tasks SET status = 'FAILED', failure_classification = 'review_not_independent' WHERE id = ?",
        (review_id,),
    )
    store._conn.commit()

    assert goals.escalate_failed_tasks(goal.id) == ()
    assert goals.escalate_failed_tasks(goal.id) == ()
    assert control.list_task_escalations(goal.id) == ()
    events = [e for e in store.get_events(review_id) if e.type == "MODEL_SELECTION_FAILED"]
    assert len(events) == 1
    assert events[0].metadata["reason"] == "automatic_retry_not_allowed:review_not_independent"


def test_functional_check_not_run_does_not_escalate(monkeypatch):
    store, control, goals, goal = _launched(monkeypatch)
    failed_id = _link(control, goal.id, "T001")["task_id"]
    _fail(store, failed_id, classification="functional_check_not_run")
    assert goals.escalate_failed_tasks(goal.id) == ()
    assert goals.escalate_failed_tasks(goal.id) == ()
    events = [e for e in store.get_events(failed_id) if e.type == "MODEL_SELECTION_FAILED"]
    assert len(events) == 1
    assert events[0].metadata["reason"] == "automatic_retry_not_allowed:functional_check_not_run"


def _review_goal(monkeypatch, key):
    store = TaskStore(":memory:")
    control = PlatformControlStore(store)
    autonomy = AutonomyService(control_store=control, capabilities=CapabilityRegistry())
    monkeypatch.setattr(goal_service_module, "resolve_repository_workspace", lambda repository: object())
    monkeypatch.setattr(goal_service_module, "repository_base", lambda repository: BASE)
    roster = {**ROSTER, "reviewer": ("opencode", "rev-binding")}
    goals = GoalService(store=store, control_store=control, roster_resolver=lambda name: roster[name])
    goal = goals.create({"objective": "Review stays independent", "repository": "dddd2024/Nerelan",
                         "idempotency_key": key, "executor_kind": "opencode",
                         "orchestration_mode": "agent_team", "binding_ref": ""})
    checks = [{"profile_id": "python_pytest", "working_directory": "."}]
    goals.plan(goal.id, expected_revision=1, tasks=[
        {"id": "T001", "title": "Implement", "instruction": "Implement", "agent_role": "coder", "validation_checks": checks},
        {"id": "T002", "title": "Review", "instruction": "Review", "kind": "review", "agent_role": "reviewer",
         "dependencies": ["T001"], "artifact_input": {"plan_task_id": "T001"}, "validation_checks": checks},
    ])
    goals.approve(goal.id, expected_revision=1)
    window = autonomy.activate({**_window_payload(), "capabilities": ["execute_task", "validate_task"]})
    goals.launch(goal.id, expected_revision=1, window_id=window.id)
    author = _link(control, goal.id, "T001")["task_id"]
    review = _link(control, goal.id, "T002")["task_id"]
    store.add_event(review, event_type="MODEL_SELECTED", title="Model selected", description="rev-binding",
                    metadata={"binding_ref": "rev-binding", "model_id": "trae-cn/glm-5.3-max", "tier": 4})
    return store, control, goals, goal, author, review


def _author_on(store, task_id, binding, model):
    store._conn.execute("UPDATE tasks SET binding_ref=? WHERE id=?", (binding, task_id))
    store._conn.commit()
    store.add_event(task_id, event_type="MODEL_SELECTED", title="Model selected", description=binding,
                    metadata={"binding_ref": binding, "model_id": model, "tier": 4, "reroute_reason": "quota_hold"})


INDEPENDENT = {"binding_ref": "kimi-rev", "executor_kind": "opencode", "model_id": "kimi-k3", "tier": 4,
               "reason": "cheapest_qualifying"}


def test_review_moves_off_a_model_its_author_was_rerouted_onto(monkeypatch):
    # #1597 live, 2026-11-28: the implement step was quota-rerouted onto the model its
    # review had been placed on at launch; dispatch would refuse the review as not independent.
    store, control, goals, goal, author, review = _review_goal(monkeypatch, "rebind-review")
    _author_on(store, author, "trae-impl", "trae-cn/glm-5.3-max")
    calls = []
    def resolve(plan_task, *, goal, **kwargs):
        calls.append((plan_task.id, kwargs))
        return dict(INDEPENDENT)
    goals.task_resolver = resolve
    [moved] = goals.escalate_failed_tasks(goal.id)
    assert moved["reason"] == "review_author_conflict_rebind" and moved["to_binding"] == "kimi-rev"
    assert calls and calls[0][0] == "T002" and "trae-cn/glm-5.3-max" in calls[0][1]["author_models"]
    task = store.get_task(review)
    assert (task.binding_ref, task.status) == ("kimi-rev", "QUEUED")
    latest = [e for e in store.get_events(review) if e.type == "MODEL_SELECTED"][-1]
    assert latest.metadata["reroute_reason"] == "review_author_conflict"
    assert control.list_task_escalations(goal.id) == ()  # a rebind, not a retry
    assert goals.escalate_failed_tasks(goal.id) == ()  # no conflict left


@pytest.mark.parametrize("author_model,choice", [
    ("kimi-k3", dict(INDEPENDENT)),                                               # no conflict: never re-selected
    ("trae-cn/glm-5.3-max", dict(INDEPENDENT, model_id="trae-cn/glm-5.3-max")),   # only the author's model
    ("trae-cn/glm-5.3-max", dict(INDEPENDENT, tier=2)),                           # below the review floor
    ("trae-cn/glm-5.3-max", TaskStoreError("review_not_independent")),           # no independent reviewer now
])
def test_review_stays_without_an_independent_qualifying_alternative(monkeypatch, author_model, choice):
    store, control, goals, goal, author, review = _review_goal(monkeypatch, f"rebind-stay-{author_model}-{choice!r}"[:60])
    _author_on(store, author, "author-binding", author_model)
    def resolve(plan_task, *, goal, **kwargs):
        if isinstance(choice, Exception):
            raise choice
        return dict(choice)
    goals.task_resolver = resolve
    assert goals.escalate_failed_tasks(goal.id) == ()
    assert store.get_task(review).binding_ref == "rev-binding"


def test_a_started_review_is_never_rebound(monkeypatch):
    store, control, goals, goal, author, review = _review_goal(monkeypatch, "rebind-started")
    _author_on(store, author, "trae-impl", "trae-cn/glm-5.3-max")
    store._conn.execute("INSERT INTO durable_runs (run_id, task_id, execution_id, worktree_path, lease_epoch, "
                        "lease_expiry_ms, created_at, updated_at) VALUES ('run-r', ?, 'e', 'w', 1, 1, 'x', 'x')", (review,))
    store._conn.commit()
    goals.task_resolver = lambda plan_task, *, goal, **kwargs: dict(INDEPENDENT)
    assert goals.escalate_failed_tasks(goal.id) == ()
    assert store.get_task(review).binding_ref == "rev-binding"


def _resolver_spy(calls, choice):
    def resolve(plan_task, *, goal, **kwargs):
        calls.append(kwargs)
        return dict(choice)
    return resolve


def test_a_channel_fault_retries_as_a_fresh_selection_not_a_capability_retry(monkeypatch):
    classification, detail = "api_error_429", "exit=1 name=APIError status=429 message=inference exceeds tpm/rpm limit"
    # #1597 live, 2026-11-28 06:32Z: a coding-kimi 429 on a tier-3 task was retried as a
    # capability retry (failed_model set, so only proven candidates) and landed on tier-5 Opus.
    store, control, goals, goal = _launched(monkeypatch, role="coder")
    first = _link(control, goal.id, "T001")["task_id"]
    store._conn.execute("UPDATE tasks SET status='FAILED', failure_classification=?, failure_detail=? WHERE id=?",
                        (classification, detail, first))
    store._conn.commit()
    calls = []
    goals.task_resolver = _resolver_spy(calls, {"binding_ref": "glm-free", "executor_kind": "opencode",
                                                "model_id": "glm-5.3", "tier": 3, "reason": "cheapest_qualifying"})
    [step] = goals.escalate_failed_tasks(goal.id)
    failed_binding = store.get_task(first).binding_ref
    assert calls[0]["failed_binding"] == "" and calls[0]["failed_tier"] == 0
    assert calls[0]["avoid_bindings"] == (failed_binding,)  # ranked last, never excluded
    planned = control.get_goal(goal.id).tasks[0]
    assert calls[0]["stall_tier"] == goals._normalize_task(planned, seq=0).difficulty
    assert store.get_task(step["to_task_id"]).binding_ref == "glm-free"


def test_a_capability_failure_still_retries_with_the_failed_model(monkeypatch):
    store, control, goals, goal = _launched(monkeypatch, role="coder")
    first = _link(control, goal.id, "T001")["task_id"]
    _fail(store, first)  # patch_hygiene_failed: the model's own work
    calls = []
    goals.task_resolver = _resolver_spy(calls, {"binding_ref": "strong", "executor_kind": "claude_code",
                                                "model_id": "opus", "tier": 5, "reason": "escalation_higher_tier"})
    goals.escalate_failed_tasks(goal.id)
    assert calls[0]["failed_binding"] == store.get_task(first).binding_ref
    assert "avoid_bindings" not in calls[0]


@pytest.mark.parametrize("classification,detail", [
    ("MODEL_UNAVAILABLE:model_not_supported", ""),
    ("MODEL_UNAVAILABLE", "model_not_supported"),
    ("codex_turn_failed", 'Terminal: {"error":{"type":"invalid_request_error","code":"model_not_supported"}}'),
    ("claude_code_turn_failed:api_error_401", ""),
    ("MODEL_UNAVAILABLE:authentication_error", ""),
    ("codex_managed_login_unavailable", ""),
    ("binding_resolution_failed:executor_not_operational", ""),
])
def test_access_denial_never_requeues_the_same_binding(monkeypatch, classification, detail):
    store, control, goals, goal = _launched(monkeypatch, role="coder")
    first = _link(control, goal.id, "T001")["task_id"]
    failed = store.get_task(first)
    _fail(store, first, classification=classification)
    store._conn.execute("UPDATE tasks SET failure_detail=? WHERE id=?", (detail, first))
    control.refresh_goal_status(goal.id)
    calls = []
    goals.task_resolver = _resolver_spy(calls, {"binding_ref": failed.binding_ref, "executor_kind": failed.executor_kind,
                                               "model_id": "denied", "tier": 3, "reason": "cheapest_qualifying"})
    for _ in range(5):
        assert not goals.escalate_failed_tasks(goal.id)
    assert len(calls) <= 1
    assert _link(control, goal.id, "T001")["task_id"] == first
    assert not control.list_task_escalations(goal.id)
    assert store.count_tasks() == 2


def test_access_denial_cannot_bounce_back_after_a_different_route_fails(monkeypatch):
    store, control, goals, goal = _launched(monkeypatch, role="coder")
    first = _link(control, goal.id, "T001")["task_id"]
    blocked = store.get_task(first).binding_ref
    _fail(store, first, classification="MODEL_UNAVAILABLE:model_not_found")
    control.refresh_goal_status(goal.id)
    goals.task_resolver = _resolver_spy([], {"binding_ref": "other", "executor_kind": "opencode",
                                             "model_id": "other", "tier": 3, "reason": "cheapest_qualifying"})
    [step] = goals.escalate_failed_tasks(goal.id)
    second = step["to_task_id"]
    _fail(store, second, classification="MODEL_UNAVAILABLE:model_not_supported")
    control.refresh_goal_status(goal.id)
    goals.task_resolver = _resolver_spy([], {"binding_ref": blocked, "executor_kind": "opencode",
                                             "model_id": "first", "tier": 3, "reason": "cheapest_qualifying"})
    assert not goals.escalate_failed_tasks(goal.id)
    assert _link(control, goal.id, "T001")["task_id"] == second
