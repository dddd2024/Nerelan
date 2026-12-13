"""Accepted native reviewers remain authors of downstream reviews."""
import hashlib
import json
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from reverse_agent.platform_v1 import artifact_handoff as artifacts, model_review
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.run_store import TaskStoreError
from test_artifact_handoff import git
from test_functional_execution import durable
from test_goal_functional_checks import goal_checks  # noqa: F401 - shared fixture
from test_model_review_execution import REJECT, Reviewer, evidence, review_setup, run_review


def review_observation(store, reviewer, model):
    task = store.get_task(reviewer)
    receipt = json.loads(evidence(store, reviewer)[0]["detail"])
    turn = hashlib.sha256(f"{task.execution_id}:{receipt['request_id']}".encode()).hexdigest()
    # A bound assistant message can identify the model without token counters.
    counted = task.executor_kind == "codex"
    store.append_usage_observation(reviewer,
        observation_id="usage-review-" + hashlib.sha256((turn + model).encode()).hexdigest(),
        execution_id=task.execution_id, role="reviewer", model_id=model,
        provider_id=task.executor_kind.replace("_", "-"),
        source_kind="native_summary" if counted else "assistant_message",
        source_id="review-turn-" + turn, status="PARTIAL" if counted else "UNKNOWN",
        input_units=1 if counted else None)


@pytest.fixture
def accepted_native_review_chain(review_setup, request):
    store, router, _, reviewer, _, _, _ = review_setup
    if getattr(request, "param", "codex") == "claude_code":
        store._conn.execute("UPDATE tasks SET executor_kind = 'claude_code' WHERE id = ?", (reviewer,))
        router.replace("claude_code", lambda **kwargs: router.create_executor(executor_kind="codex", **kwargs))
    assert run_review(review_setup).success
    review_observation(store, reviewer, "local/test")
    control = PlatformControlStore(store)
    links = {row["plan_task_id"]: row["task_id"]
             for row in control.list_goal_tasks(control.goal_id_for_task(reviewer))}
    binding = artifacts.bind_consumer_input(store, links["C"], preview=True, include_merge=False)
    assert not any(event.type == "EXECUTOR_COMPLETED" for event in store.get_events(reviewer))
    return store, reviewer, links, binding


@pytest.mark.parametrize("review_setup", ["review_chain"], indirect=True)
@pytest.mark.parametrize("accepted_native_review_chain", ["codex", "claude_code"], indirect=True)
def test_accepted_native_reviewer_is_author(accepted_native_review_chain, review_setup):
    store, reviewer, links, binding = accepted_native_review_chain
    before = tuple(store.get_task(reviewer).evidence_refs)
    _, _, authors = model_review.review_authors(store, store.get_task(links["C"]), binding)
    assert set(authors) == {"author", "test"}
    model_review.require_independent(["local/second"], "local/second", authors)
    for same_model in ("local/test", "local/author"):
        with pytest.raises(TaskStoreError, match="review_not_independent"):
            model_review.require_independent([same_model], same_model, authors)
    assert tuple(store.get_task(reviewer).evidence_refs) == before
    _, router, _, _, created, _, root = review_setup
    result = durable(store, router).execute_durable_single(links["C"], workspace_root=str(root))
    assert not result.success and result.failure_classification == "review_not_independent"
    assert len(created) == 1  # The upstream reviewer's own model never dispatches downstream.


@pytest.mark.parametrize("review_setup", ["review_chain"], indirect=True)
def test_native_reviewer_proof_fails_closed(accepted_native_review_chain):
    # Build the real durable chain once. Roll back each independent corruption
    # to that same accepted state, so the Windows suite fits the host timeout.
    store, reviewer, links, binding = accepted_native_review_chain
    downstream = store.get_task(links["C"])
    for damage in ("usage_missing", "usage_model", "usage_execution", "usage_source", "usage_role",
                   "usage_provider", "usage_status", "run_execution", "run_task", "run_missing",
                   "usage_payload", "usage_empty", "usage_unknown_count", "usage_rehashed_empty",
                   "usage_rehashed_unknown", "run_checkpoint", "run_role", "run_exit", "run_command",
                   "run_validation", "history_input", "history_review", "history_missing", "history_attempt",
                   "receipt_late", "receipt_workspace", "receipt_alias", "input_late", "input_run",
                   "journal_absent", "journal_pending", "journal_reply", "journal_scope", "receipt_missing",
                   "receipt_digest", "receipt_stale", "receipt_model", "receipt_reject", "artifact_missing",
                   "artifact_digest", "artifact_tree", "not_ready", "completion_conflict"):
        assert set(model_review.review_authors(store, downstream, binding)[2]) == {"author", "test"}
        store._conn.execute("SAVEPOINT damage")
        try:
            damage_native_review(store, reviewer, damage)
            try:
                model_review.review_authors(store, downstream, binding)
            except TaskStoreError as exc:
                assert str(exc) == "review_not_independent", damage
            else:
                pytest.fail(f"accepted corrupted {damage}")
        finally:
            store._conn.execute("ROLLBACK TO damage")
            store._conn.execute("RELEASE damage")
    # The Git ref is outside SQLite. Change it last, in this disposable fixture.
    assert set(model_review.review_authors(store, downstream, binding)[2]) == {"author", "test"}
    damage_native_review(store, reviewer, "artifact_ref")
    with pytest.raises(TaskStoreError, match="review_not_independent"):
        model_review.review_authors(store, downstream, binding)


def damage_native_review(store, reviewer, damage):
    task = store.get_task(reviewer)
    receipt = json.loads(evidence(store, reviewer)[0]["detail"])
    if damage == "usage_missing":
        store._conn.execute("DELETE FROM task_usage_observations WHERE task_id = ?", (reviewer,))
    elif damage in {"usage_empty", "usage_unknown_count", "usage_rehashed_empty", "usage_rehashed_unknown"}:
        from reverse_agent.platform_v1.run_store import json_dumps_stable
        if damage.endswith("empty"):
            store._conn.execute("UPDATE task_usage_observations SET input_units = NULL WHERE task_id = ?", (reviewer,))
        else:
            store._conn.execute("UPDATE task_usage_observations SET source_kind='assistant_message', "
                                "status='UNKNOWN' WHERE task_id = ?", (reviewer,))
        if damage.startswith("usage_rehashed"):
            values = dict(store._conn.execute("SELECT id AS observation_id, execution_id, role, model_id, provider_id, "
                "source_kind, source_id, status, input_units, output_units, reasoning_units, cache_read_units, "
                "cache_write_units, cost_micro_units FROM task_usage_observations WHERE task_id = ?", (reviewer,)).fetchone())
            hashed = hashlib.sha256(json_dumps_stable(values).encode()).hexdigest()
            store._conn.execute("UPDATE task_usage_observations SET payload_digest=? WHERE task_id=?", (hashed, reviewer))
    elif damage.startswith("usage_"):
        column = {"usage_payload": "payload_digest", "usage_model": "model_id", "usage_execution": "execution_id", "usage_source": "source_id",
                  "usage_role": "role", "usage_provider": "provider_id", "usage_status": "status"}[damage]
        value = {"usage_role": "executor", "usage_status": "UNKNOWN"}.get(damage, "other")
        store._conn.execute(f"UPDATE task_usage_observations SET {column} = ? WHERE task_id = ?", (value, reviewer))
    elif damage == "journal_absent":
        store._conn.execute("DELETE FROM durable_external_operations WHERE task_id = ?", (reviewer,))
    elif damage.startswith("journal_"):
        field, value = {"journal_pending": ("state", "PENDING"), "journal_reply": ("external_operation_id", "old"),
                        "journal_scope": ("request_digest", "x" * 64)}[damage]
        store._conn.execute(f"UPDATE durable_external_operations SET {field} = ? WHERE task_id = ?", (value, reviewer))
    elif damage.startswith("history_"):
        statement = "UPDATE durable_checkpoint_history SET artifact_digest='bad' "
        if damage == "history_missing":
            statement = "DELETE FROM durable_checkpoint_history "
        elif damage == "history_attempt":
            statement = "UPDATE durable_checkpoint_history SET role_attempt=2 "
        step = "PRE_PLANNER" if damage == "history_input" else "POST_REVIEWER"
        store._conn.execute(statement + "WHERE run_id=? AND checkpoint_name=?", (receipt["run_id"], step))
    elif damage.startswith("run_"):
        if damage == "run_missing":
            store._conn.execute("DELETE FROM durable_runs WHERE run_id = ?", (receipt["run_id"],))
        else:
            column, value = {"run_execution": ("execution_id", "other"), "run_task": ("task_id", "other"),
                             "run_checkpoint": ("accepted_checkpoint", "PRE_PLANNER"), "run_role": ("current_role", "coder"),
                             "run_exit": ("validation_exit_code", 1), "run_command": ("validation_command_id", "wrong"),
                             "run_validation": ("validation_output_digest", "bad")}[damage]
            store._conn.execute(f"UPDATE durable_runs SET {column} = ? WHERE run_id = ?", (value, receipt["run_id"]))
    elif damage.startswith(("receipt_", "artifact_", "input_")):
        category = {"receipt": "ModelReview", "artifact": artifacts.ACCEPTED_CATEGORY,
                    "input": artifacts.INPUT_CATEGORY}[damage.split("_", 1)[0]]
        row = next(row for row in task.evidence_refs if row["category"] == category)
        doc = json.loads(row["detail"])
        if damage.endswith("missing"):
            store._conn.execute("DELETE FROM task_evidence WHERE task_id = ? AND category = ?", (reviewer, category))
        elif damage.endswith("digest"):
            store._conn.execute("UPDATE task_evidence SET raw_json_digest = 'bad' WHERE task_id = ? AND category = ?",
                                (reviewer, category))
        else:
            if damage in {"receipt_late", "input_late"}:
                store._conn.execute("UPDATE durable_runs SET lease_epoch=2 WHERE run_id=?", (receipt["run_id"],))
                doc["lease_epoch"] = 2
            elif damage == "input_run":
                doc["run_id"] = "other"
            elif damage == "receipt_workspace":
                doc["workspace_identity"]["head"] = "f" * 40
            elif damage == "receipt_alias":
                doc["actual_models"].append("other/test")
            elif damage == "receipt_stale":
                doc["execution_id"] = "old-execution"
            elif damage == "receipt_model":
                doc["actual_models"] = ["other"]
            elif damage == "receipt_reject":
                doc.update(response=REJECT, response_digest=hashlib.sha256(REJECT.encode()).hexdigest(),
                           result=json.loads(REJECT))
            elif damage == "artifact_tree":
                doc["tree"] = "f" * 40
            elif damage == "artifact_ref":
                git(Path(store._get_durable_run(receipt["run_id"]).worktree_path),
                    "update-ref", doc["ref"], doc["source_head"])
            value = model_review.digest(doc)
            store._conn.execute("UPDATE task_evidence SET detail = ?, value = ?, raw_json_digest = ? "
                "WHERE task_id = ? AND category = ?", (json.dumps(doc), value, value, reviewer, category))
            # Keep the immutable digests consistent to test the underlying facts.
            if category == "ModelReview":
                store._conn.execute("UPDATE durable_checkpoint_history SET artifact_digest=? WHERE run_id=? AND "
                    "checkpoint_name IN ('POST_PLANNER','POST_CODER','POST_REVIEWER')", (value, receipt["run_id"]))
    elif damage == "completion_conflict":
        store.add_event(reviewer, event_type="EXECUTOR_COMPLETED", title="Conflicting completion",
                           metadata={"models": ["other"]})
    else:
        store._conn.execute("UPDATE tasks SET status = 'FAILED' WHERE id = ?", (reviewer,))


@pytest.mark.parametrize("review_setup", ["review_chain"], indirect=True)
def test_native_review_chain_shares_only_current_read_verification(
        accepted_native_review_chain, review_setup, goal_checks, monkeypatch):
    store, reviewer, links, _ = accepted_native_review_chain
    _, router, _, _, _, _, root = review_setup
    for name, model in (("C", "local/second"), ("D", "local/third")):
        service = durable(store, router)
        resolve = service.binding_resolver.resolve
        monkeypatch.setattr(service.binding_resolver, "resolve",
            lambda *args, _model=model, _resolve=resolve, **kwargs:
                replace(_resolve(*args, **kwargs), model_id=_model))
        router.replace("opencode", lambda _model=model, **kwargs:
            Reviewer(goal_checks[0], kwargs["base_ref"], actual=[_model]))
        result = service.execute_durable_single(links[name], workspace_root=str(root))
        assert result.success, result
        review_observation(store, links[name], model)

    binding = artifacts.bind_consumer_input(store, links["E"])
    original = model_review.verified_evidence
    calls = Counter()
    def counted(store, task, run, **kwargs):
        calls[task.id] += 1
        assert kwargs["receipt_only"] is True
        return original(store, task, run, **kwargs)
    monkeypatch.setattr(model_review, "verified_evidence", counted)
    def no_live_workspace(*args, **kwargs):
        raise AssertionError("author verification must use retained receipts")
    monkeypatch.setattr(model_review, "workspace_identity", no_live_workspace)
    for count in (1, 2):
        _, _, authors = model_review.review_authors(store, store.get_task(links["E"]), binding)
        assert set(authors) == {"author", "test", "second", "third"}
        assert calls == {links[name]: count for name in ("B", "C", "D")}
    # A recovered lease may be newer than all receipts, never the reverse.
    store._conn.execute("UPDATE durable_runs SET lease_epoch=lease_epoch+1 WHERE task_id=?", (reviewer,))
    assert set(model_review.review_authors(store, store.get_task(links["E"]), binding)[2]) == set(authors)
    damage_native_review(store, reviewer, "run_exit")
    with pytest.raises(TaskStoreError, match="review_not_independent"):
        model_review.review_authors(store, store.get_task(links["E"]), binding)
