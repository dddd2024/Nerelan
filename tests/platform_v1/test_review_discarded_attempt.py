"""Discarded trees do not confer review authorship, even with usage (#1597).

On 2026-11-14 an implement attempt exited before its first model request
(``executor_nonzero`` after one second). The host recorded its tree as
discarded and the next attempt started over; that attempt produced the diff.
Every later review of the step was refused as ``review_not_independent``,
because review authorship demanded model observations for the empty attempt.
"""
from __future__ import annotations

import pytest

from test_goal_functional_checks import goal_checks  # noqa: F401 - fixture
from test_model_review_execution import review_setup, run_review  # noqa: F401 - fixture
from reverse_agent.platform_v1.control_store import PlatformControlStore


def _earlier_attempt(store, producer, *, disposition, usage_model=None, status="FAILED"):
    control = PlatformControlStore(store)
    goal_id = control.goal_id_for_task(producer)
    goal = control.get_goal(goal_id)
    step = 1 + store._conn.execute(
        "SELECT coalesce(max(step), 0) FROM platform_task_escalations "
        "WHERE goal_id=? AND goal_revision=? AND plan_task_id='A'", (goal_id, goal.revision)).fetchone()[0]
    attempt = store.create_task(title="earlier implement attempt", executor_kind="opencode",
                                binding_ref="fixture-earlier", idempotency_key=f"earlier-{producer}-{step}")
    execution_id = "exec-" + attempt.id
    store._conn.execute("UPDATE tasks SET status = ?, execution_id = ?, failure_classification = "
                        "'executor_nonzero' WHERE id = ?", (status, execution_id, attempt.id))
    if disposition is not None:
        store._bind_artifact_evidence(attempt.id, category="AttemptDisposition", label=execution_id,
            document={"task_id": attempt.id, "execution_id": execution_id, "disposition": disposition,
                      "snapshot_digest": "", "tokens": None})
    if usage_model:
        store.append_usage_observation(attempt.id, observation_id="earlier-" + attempt.id,
            execution_id=execution_id, role="executor", model_id=usage_model, provider_id="local",
            source_kind="assistant_message", source_id="earlier-turn", status="UNKNOWN")
    store._conn.execute("UPDATE platform_task_escalations SET to_task_id=? WHERE to_task_id=?",
                        (attempt.id, producer))
    store._conn.execute(
        "INSERT INTO platform_task_escalations (goal_id, goal_revision, plan_task_id, step, from_task_id, "
        "to_task_id, from_role, to_role, reason, created_at) VALUES (?, ?, 'A', ?, ?, ?, 'coder', 'coder', "
        "'failed:executor_nonzero', '2026-11-14T14:32:57Z')", (goal_id, goal.revision, step, attempt.id, producer))
    return attempt.id


def test_discarded_attempt_without_model_call_does_not_block_review(review_setup):
    store, _, producer, *_ = review_setup
    _earlier_attempt(store, producer, disposition="discarded")
    result = run_review(review_setup)
    assert result.success, result


@pytest.mark.parametrize("disposition", ["reused", None])
def test_attempt_whose_tree_may_have_been_reused_still_needs_its_model(review_setup, disposition):
    store, _, producer, *_ = review_setup
    _earlier_attempt(store, producer, disposition=disposition)
    result = run_review(review_setup)
    assert result.failure_classification == "review_not_independent"


def test_discarded_attempt_with_usage_does_not_exclude_its_model(review_setup):
    # The reviewer answers as local/test; its earlier discarded tree contributed nothing.
    store, _, producer, *_ = review_setup
    _earlier_attempt(store, producer, disposition="discarded", usage_model="local/test")
    assert _authors(review_setup)["author_models"] == ("local/author",)
    result = run_review(review_setup)
    assert result.success, result


def test_discarded_attempt_later_carried_by_a_fixup_stays_an_author(review_setup):
    # PR #1536 review: a contract miss is recorded "discarded" when the retry budget
    # runs out, and its tree can still be carried forward once budget returns. The
    # disposition keeps its first value, so the ContractFixup binding is the proof.
    store, _, producer, *_ = review_setup
    earlier = _earlier_attempt(store, producer, disposition="discarded")
    successor = store.create_task(title="contract fix-up attempt", executor_kind="opencode",
                                  binding_ref="fixture-earlier", idempotency_key="fixup-" + producer)
    store._conn.execute("UPDATE tasks SET execution_id = ? WHERE id = ?",
                        ("exec-" + successor.id, successor.id))
    store._bind_artifact_evidence(successor.id, category="ContractFixup", label="exec-" + successor.id,
        document={"task_id": successor.id, "execution_id": "exec-" + successor.id,
                  "source_task_id": earlier, "snapshot_digest": "0" * 64, "feedback": "fix the target"})
    result = run_review(review_setup)
    assert result.failure_classification == "review_not_independent"


def test_reused_unchanged_attempt_without_model_call_does_not_block_review(review_setup):
    import subprocess
    from reverse_agent.platform_v1.functional_validation import load_contract
    from reverse_agent.platform_v1.repository_workspace import resolve_repository_workspace

    store, _, producer, *_ = review_setup
    earlier = _earlier_attempt(store, producer, disposition="reused")
    task = store.get_task(earlier)
    producer_task = store.get_task(producer)
    base_commit = load_contract(producer_task)["base_commit"]
    root = resolve_repository_workspace(producer_task.repository).repo_dir
    base_tree = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", f"{base_commit}^{{tree}}"], encoding="utf-8"
    ).strip()
    store._conn.execute("UPDATE tasks SET repository = ? WHERE id = ?", (producer_task.repository, earlier))
    store._conn.commit()
    store._bind_artifact_evidence(earlier, category="FailedAttemptTree", label=task.execution_id,
        document={"task_id": earlier, "execution_id": task.execution_id, "repository": producer_task.repository,
                  "binding_ref": task.binding_ref, "executor_kind": task.executor_kind,
                  "base_commit": base_commit, "head": base_commit, "tree": base_tree,
                  "ref": f"refs/nerelan/failed-attempts/{earlier}/{task.execution_id}",
                  "changed_paths": []})
    result = run_review(review_setup)
    assert result.success, result


def test_reused_unchanged_attempt_with_restored_tree_match_does_not_block_review(review_setup):
    store, _, producer, *_ = review_setup
    earlier = _earlier_attempt(store, producer, disposition="reused")
    task = store.get_task(earlier)
    restored_tree = "a" * 40
    store._bind_artifact_evidence(earlier, category="FailedTreeRestored", label=task.execution_id,
        document={"task_id": earlier, "execution_id": task.execution_id,
                  "source_task_id": "prior-task", "recovery_tree": restored_tree})
    store._bind_artifact_evidence(earlier, category="FailedAttemptTree", label=task.execution_id,
        document={"task_id": earlier, "execution_id": task.execution_id, "tree": restored_tree,
                  "changed_paths": ["app.py"]})
    result = run_review(review_setup)
    assert result.success, result


def test_reused_attempt_with_tree_modification_still_requires_model(review_setup):
    store, _, producer, *_ = review_setup
    earlier = _earlier_attempt(store, producer, disposition="reused")
    task = store.get_task(earlier)
    store._bind_artifact_evidence(earlier, category="FailedTreeRestored", label=task.execution_id,
        document={"task_id": earlier, "execution_id": task.execution_id,
                  "source_task_id": "prior-task", "recovery_tree": "a" * 40})
    store._bind_artifact_evidence(earlier, category="FailedAttemptTree", label=task.execution_id,
        document={"task_id": earlier, "execution_id": task.execution_id, "tree": "b" * 40,
                  "changed_paths": ["app.py"]})
    result = run_review(review_setup)
    assert result.failure_classification == "review_not_independent"


def _authors(setup, **kwargs):
    from reverse_agent.platform_v1.goal_service import GoalService
    store, _, producer, *_ = setup
    control = PlatformControlStore(store)
    goal = control.get_goal(control.goal_id_for_task(producer))
    service = GoalService(store=store, control_store=control)
    planned = {raw["id"]: service._normalize_task(raw, seq=i) for i, raw in enumerate(goal.tasks)}
    return service._review_authors(planned["B"], goal, planned, **kwargs)


def _carry(store, successor, source, category="ContractFixup"):
    task = store.get_task(successor)
    store._bind_artifact_evidence(successor, category=category, label=task.execution_id,
        document={"task_id": successor, "execution_id": task.execution_id, "source_task_id": source})


@pytest.mark.parametrize("category", ["ContractFixup", "FailedTreeRestored"])
def test_discarded_with_usage_restored_into_producer_stays_author(review_setup, category):
    store, _, producer, *_ = review_setup
    earlier = _earlier_attempt(store, producer, disposition="discarded", usage_model="local/test")
    _carry(store, producer, earlier, category)
    assert _authors(review_setup)["author_models"] == ("local/author", "local/test")
    assert run_review(review_setup).failure_classification == "review_not_independent"


def test_carry_chain_to_producer_keeps_every_contributor(review_setup):
    store, _, producer, *_ = review_setup
    first = _earlier_attempt(store, producer, disposition="discarded", usage_model="local/first")
    second = _earlier_attempt(store, producer, disposition="discarded", usage_model="local/test")
    _carry(store, second, first, "FailedTreeRestored")
    _carry(store, producer, second)
    assert _authors(review_setup)["author_models"] == ("local/author", "local/first", "local/test")
    assert run_review(review_setup).failure_classification == "review_not_independent"


def test_carry_chain_ending_in_discarded_tree_contributes_nothing(review_setup):
    store, _, producer, *_ = review_setup
    first = _earlier_attempt(store, producer, disposition="discarded", usage_model="local/first")
    second = _earlier_attempt(store, producer, disposition="discarded", usage_model="local/test")
    _carry(store, second, first)
    assert _authors(review_setup)["author_models"] == ("local/author",)
    assert run_review(review_setup).success


@pytest.mark.parametrize("evidence", ["disposition", "carry", "identity", "cycle"])
def test_ambiguous_lineage_keeps_attempt_as_author(review_setup, evidence):
    store, _, producer, *_ = review_setup
    earlier = _earlier_attempt(store, producer, disposition="discarded", usage_model="local/test")
    if evidence == "disposition":
        store._conn.execute("UPDATE task_evidence SET detail='unreadable' "
                            "WHERE task_id=? AND category='AttemptDisposition'", (earlier,))
    elif evidence == "carry":
        _carry(store, producer, earlier)
        store._conn.execute("UPDATE task_evidence SET detail='unreadable' "
                            "WHERE task_id=? AND category='ContractFixup'", (producer,))
    elif evidence == "identity":
        task = store.get_task(earlier)
        store._conn.execute("DELETE FROM task_evidence WHERE task_id=? AND category='AttemptDisposition'", (earlier,))
        store._bind_artifact_evidence(earlier, category="AttemptDisposition", label=task.execution_id,
            document={"task_id": "another-task", "execution_id": task.execution_id, "disposition": "discarded"})
    else:
        _carry(store, earlier, earlier)
    assert _authors(review_setup)["author_models"] == ("local/author", "local/test")
    assert run_review(review_setup).failure_classification == "review_not_independent"


def test_1597_discarded_kimi_reused_trae_raccoon_producer(review_setup):
    store, _, producer, *_ = review_setup
    kimi, trae, raccoon = "reverse-agent-relay/kimi-k3", "openai-compatible/trae-cn/glm-5.3-max", "openai-compatible/raccoon/raccoon-090dd3"
    store._conn.execute("UPDATE task_usage_observations SET model_id=? WHERE task_id=?", (raccoon, producer))
    for _ in range(4):
        _earlier_attempt(store, producer, disposition="discarded", usage_model=kimi)
    for disposition in ("reused", "reused", "reused", "discarded"):
        _earlier_attempt(store, producer, disposition=disposition, usage_model=trae)
    assert set(_authors(review_setup)["author_models"]) == {trae, raccoon}
    # Dispatch validates exactly the same authors as routing, using real observations.
    from reverse_agent.platform_v1.model_review import review_authors
    goal_id = PlatformControlStore(store).goal_id_for_task(producer)
    _, _, actual = review_authors(store, store.get_task(review_setup[3]), {"goal_id": goal_id, "plan_task_id": "B"})
    from reverse_agent.platform_v1.model_router import model_identity
    assert set(actual) == {model_identity(trae), model_identity(raccoon)}


def test_frozen_checks_still_cover_discarded_attempt_usage(review_setup):
    from reverse_agent.platform_v1.run_store import TaskStoreError
    store, _, producer, *_ = review_setup
    earlier = _earlier_attempt(store, producer, disposition="discarded", usage_model="local/test")
    _freeze_attempt_contracts(store, producer, earlier)
    store._conn.execute("UPDATE task_usage_observations SET status='OBSERVED' WHERE task_id=?", (producer,))
    assert _authors(review_setup)["author_models"] == ("local/author",)
    with pytest.raises(TaskStoreError, match="review_not_independent"):
        _authors(review_setup, require_frozen=True)


def test_native_partial_summary_and_truncated_timeout_pass_frozen_review_authors(review_setup):
    store, _, producer, *_ = review_setup
    earlier = _earlier_attempt(store, producer, disposition="discarded", usage_model="group/nerelan-deepseek-v4-1-flash")
    _freeze_attempt_contracts(store, producer, earlier)
    # Producer is a native CLI (claude_code) with PARTIAL native_summary and concrete model_id
    store._conn.execute(
        "UPDATE task_usage_observations SET source_kind='native_summary', status='PARTIAL', model_id='claude-sonnet-5-5' WHERE task_id=?",
        (producer,),
    )
    # Prior attempt timed out with codex_timeout and UNKNOWN usage status but concrete model_id
    store._conn.execute(
        "UPDATE tasks SET status='FAILED', executor_kind='codex', failure_classification='codex_timeout' WHERE id=?",
        (earlier,),
    )
    store._conn.execute(
        "UPDATE task_usage_observations SET status='UNKNOWN', model_id='group/nerelan-deepseek-v4-1-flash' WHERE task_id=?",
        (earlier,),
    )
    store._conn.commit()
    frozen = _authors(review_setup, require_frozen=True)
    assert frozen["author_models"] == ("claude-sonnet-5-5",)


def test_producer_cannot_be_omitted_by_discard_evidence(review_setup):
    store, _, producer, *_ = review_setup
    task = store.get_task(producer)
    store._conn.execute("UPDATE tasks SET status='FAILED' WHERE id=?", (producer,))
    store._bind_artifact_evidence(producer, category="AttemptDisposition", label=task.execution_id,
        document={"task_id": producer, "execution_id": task.execution_id, "disposition": "discarded"})
    assert _authors(review_setup)["author_models"] == ("local/author",)


def test_reused_with_usage_excludes_its_model(review_setup):
    store, _, producer, *_ = review_setup
    _earlier_attempt(store, producer, disposition="reused", usage_model="local/test")
    assert _authors(review_setup)["author_models"] == ("local/author", "local/test")
    assert run_review(review_setup).failure_classification == "review_not_independent"


def _freeze_attempt_contracts(store, producer, earlier):
    from reverse_agent.platform_v1.functional_validation import freeze_contract, load_contract
    from reverse_agent.platform_v1.artifact_handoff import freeze_handoff_contract
    from reverse_agent.platform_v1.goal_service import GoalService
    producer_task = store.get_task(producer)
    store._conn.execute("UPDATE tasks SET repository=? WHERE id=?", (producer_task.repository, earlier))
    control = PlatformControlStore(store)
    goal = control.get_goal(control.goal_id_for_task(producer))
    service = GoalService(store=store, control_store=control)
    plan = service._normalize_task(goal.tasks[0], seq=0)
    base = load_contract(producer_task)["base_commit"]
    for freeze in (freeze_contract, freeze_handoff_contract):
        freeze(store, store.get_task(earlier), goal=goal, plan_task=plan, base_commit=base)


def test_frozen_snapshot_keeps_discarded_attempt_evidence(review_setup):
    store, _, producer, *_ = review_setup
    earlier = _earlier_attempt(store, producer, disposition="discarded", usage_model="local/test")
    _freeze_attempt_contracts(store, producer, earlier)
    store._conn.execute("UPDATE task_usage_observations SET status='OBSERVED'")
    before = _authors(review_setup, require_frozen=True)
    assert any(row[1] == earlier for row in before["_initial_author_snapshot"])
    store.add_event(earlier, event_type="MODEL_SELECTED", title="new recorded selection",
                    description="fixture", metadata={"model_id": "local/test"})
    after = _authors(review_setup, require_frozen=True)
    assert before["author_models"] == after["author_models"] == ("local/author",)
    assert before["_initial_author_snapshot"] != after["_initial_author_snapshot"]


def test_a_long_doubly_carried_discarded_chain_is_evaluated_once_per_attempt(review_setup, monkeypatch):
    # Review thread on #1819: each restored successor carries both ContractFixup and
    # FailedTreeRestored evidence, so without memoization the walk grew exponentially.
    from reverse_agent.platform_v1.goal_service import GoalService
    store, _, producer, *_ = review_setup
    chain = [_earlier_attempt(store, producer, disposition="discarded", usage_model=f"local/m{i}") for i in range(12)]
    for source, successor in zip(chain, chain[1:]):
        _carry(store, successor, source, "ContractFixup")
        _carry(store, successor, source, "FailedTreeRestored")
    calls = []
    original = GoalService._discarded_tree_uncached
    def counted(self, attempt, **kwargs):
        calls.append(attempt.id)
        return original(self, attempt, **kwargs)
    monkeypatch.setattr(GoalService, "_discarded_tree_uncached", counted)
    assert _authors(review_setup)["author_models"] == ("local/author",)  # the chain ends discarded
    assert len(calls) <= 2 * len(chain)  # each attempt evaluated at most once per authorship pass
