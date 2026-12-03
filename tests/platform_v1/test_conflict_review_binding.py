"""Real Git and SQLite repair provenance; no remote operations or model calls."""
import hashlib

import pytest

from test_artifact_handoff import git
from test_goal_functional_checks import goal_checks
from test_model_review_execution import review_setup
from reverse_agent.platform_v1 import artifact_handoff as artifacts, conflict_review, model_review
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError


@pytest.fixture
def tmp_path(tmp_path_factory):
    # Keep Git's internal worktree paths below Windows' legacy path limit.
    return tmp_path_factory.mktemp("cr")


@pytest.fixture
def repair_binding(review_setup, goal_checks):
    store, _, producer_id, recipient, *_ = review_setup
    root, base, _, control, _, _, window = goal_checks
    original = artifacts.bind_consumer_input(store, recipient)
    producer = original["producer"]
    goal = control.get_goal(original["goal_id"])
    state = control.ensure_landing(repository=goal.repository, goal_id=goal.id,
        pr_number=42, head_sha=producer["commit"], review_round=1)
    control.lease_landing_tick(state["identity"], 1000)
    control.finish_landing_tick(state["identity"], "BLOCKED", "pull_request_merge_conflict", 0,
                                lease=301000)
    main = git(root, "commit-tree", base + "^{tree}", "-p", base, "-m", "Main advancement")
    merge = git(root, "commit-tree", producer["tree"], "-p", producer["commit"],
                "-p", main, "-m", "Repair merge")
    intent = {"head_sha": producer["commit"], "main_sha": main, "new_head_sha": merge,
              "tree_sha": producer["tree"], "head_branch": "agent/repair", "worktree": str(root)}
    identity, claim = state["identity"], "fixture-conflict-push"
    # Seed the host's durable receipts, without sending any push.
    store._conn.execute("INSERT INTO platform_landing_operations VALUES (?,?,?,?,?,0)",
                        (identity, "conflict_push", claim, window.id, "SUCCEEDED"))
    control._landing_receipt(identity, "conflict_push", claim, window.id, "CLAIMED", intent)
    control._landing_receipt(identity, "conflict_push", claim, window.id, "SUCCEEDED",
        {"observed_head": merge, "commit": {"sha": merge, "tree": producer["tree"],
                                            "parents": [producer["commit"], main]}})
    resolver = store.create_task(title="Resolve conflict", repository=goal.repository,
        executor_kind="codex", binding_ref="local-test-binding",
        idempotency_key="conflict-repair:" + identity)
    control.link_goal_task(goal.id, goal_revision=goal.revision,
        plan_task_id="conflict-repair:" + identity, task_id=resolver.id, dependencies=(), seq=9042)
    store._bind_artifact_evidence(resolver.id, category="ConflictRepairAttempt",
        label=resolver.execution_id, document={"landing_identity": identity, "goal_id": goal.id,
        "window_id": window.id, "head_sha": producer["commit"], "main_sha": main,
        "conflicted_files": ["app.py"]})
    store._bind_artifact_evidence(resolver.id, category="ConflictRepairResolution",
        label=resolver.execution_id, document={"app.py": hashlib.sha256(b"value = 2\n").hexdigest()})
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (resolver.id,))
    store.append_usage_observation(resolver.id, observation_id="resolver-usage",
        execution_id=resolver.execution_id, role="executor", model_id="local/resolver",
        provider_id="local", source_kind="native_summary", source_id="resolver-turn", status="PARTIAL",
        input_units=10)
    store.add_event(resolver.id, event_type="EXECUTOR_COMPLETED", title="Resolution completed",
                    metadata={"models": ["local/resolver"]})
    return store, recipient, resolver.id, dict(old_identity=identity, claim_id=claim,
        resolver_task_id=resolver.id, live_head=merge), original


def test_immutable_merge_provenance_survives_reopen_preserving_accepted_input(repair_binding):
    store, recipient, resolver, args, original = repair_binding
    accepted = store.get_task(original["producer"]["task_id"]).evidence_refs
    usage = store.list_usage_observations(resolver)
    proof = conflict_review.bind_merge_review(store, recipient, **args)
    assert proof["commit"]["sha"] == args["live_head"]
    assert proof["producer"] == original["producer"]
    assert proof["resolver_model"] == "local/resolver"
    assert conflict_review.bind_merge_review(store, recipient, **args) == proof
    reopened = TaskStore(store.db_path)
    try:
        assert conflict_review.verified_merge_review(reopened, recipient, live_head=args["live_head"]) == proof
        assert artifacts.load_input_binding(reopened.get_task(recipient)) == original
        assert reopened.get_task(original["producer"]["task_id"]).evidence_refs == accepted
        assert reopened.list_usage_observations(resolver) == usage
    finally:
        reopened._conn.close()
    with pytest.raises(TaskStoreError, match="scheduling_required"):
        model_review.review_authors(store, store.get_task(recipient), original)
    from reverse_agent.platform_v1.landing_loop import LandingLoopController
    loop = LandingLoopController.__new__(LandingLoopController)
    loop.control_store = PlatformControlStore(store)
    loop._authorize = lambda *args, **kwargs: None
    # Even a request to publish against the original head must stop before any
    # evidence can be posted; the staging binding is never an ACCEPT verdict.
    with pytest.raises(TaskStoreError, match="scheduling_required"):
        loop.post_review(args["old_identity"], recipient, window_id="fixture")
    with pytest.raises(TaskStoreError, match="artifact_binding_conflict"):
        store._bind_artifact_evidence(recipient, category=conflict_review.CATEGORY,
            label=store.get_task(recipient).execution_id, document={**proof, "resolver_model": "other"})


@pytest.mark.parametrize("change,reason", [
    ("head", "head_mismatch"), ("push", "push_unverified"),
    ("parents", "push_unverified"), ("tree", "push_unverified"),
    ("model", "authorship_ambiguous"), ("execution", "authorship_ambiguous"),
    ("recipient", "binding_required"), ("resolution", "resolution_mismatch"),
    ("revision", "resolver_mismatch"),
    ("branch", "binding_changed"), ("claim", "push_unverified"),
    ("usage", "authorship_ambiguous"), ("source", "artifact_retained_object_changed"),
    ("git", "git_mismatch"),
])
def test_reverification_rejects_provenance_drift(repair_binding, change, reason):
    import json
    store, recipient, resolver, args, _ = repair_binding
    conflict_review.bind_merge_review(store, recipient, **args)
    head = args["live_head"]
    if change == "head":
        head = "a" * 40
    elif change == "push":
        store._conn.execute("UPDATE platform_landing_operations SET status='UNKNOWN'")
    elif change in {"parents", "tree"}:
        row = store._conn.execute("SELECT evidence_json FROM platform_landing_receipts WHERE outcome='SUCCEEDED'").fetchone()
        receipt = json.loads(row[0])
        if change == "parents":
            receipt["commit"]["parents"].reverse()
        else:
            receipt["commit"]["tree"] = "b" * 40
        store._conn.execute("UPDATE platform_landing_receipts SET evidence_json=? WHERE outcome='SUCCEEDED'",
                            (json.dumps(receipt),))
    elif change == "model":
        store._conn.execute("UPDATE task_usage_observations SET model_id='other' WHERE task_id=?", (resolver,))
    elif change == "execution":
        store._conn.execute("UPDATE task_usage_observations SET execution_id='other' WHERE task_id=?", (resolver,))
    elif change == "recipient":
        store._conn.execute("UPDATE tasks SET execution_id='other' WHERE id=?", (recipient,))
    elif change == "resolution":
        # A valid immutable seal for different bytes is still not this merge.
        store._conn.execute("UPDATE task_evidence SET detail=?,value=?,raw_json_digest=? WHERE task_id=? AND category='ConflictRepairResolution'",
            ('{"app.py":"wrong"}', artifacts._digest({"app.py": "wrong"}),
             artifacts._digest({"app.py": "wrong"}), resolver))
    elif change in {"branch", "git"}:
        row = store._conn.execute("SELECT evidence_json FROM platform_landing_receipts WHERE outcome='CLAIMED'").fetchone()
        intent = json.loads(row[0])
        if change == "branch":
            intent["head_branch"] = "other/branch"
        else:
            intent["main_sha"] = "b" * 40
            row = store._conn.execute("SELECT evidence_json FROM platform_landing_receipts WHERE outcome='SUCCEEDED'").fetchone()
            receipt = json.loads(row[0])
            receipt["commit"]["parents"][1] = intent["main_sha"]
            store._conn.execute("UPDATE platform_landing_receipts SET evidence_json=? WHERE outcome='SUCCEEDED'",
                                (json.dumps(receipt),))
        store._conn.execute("UPDATE platform_landing_receipts SET evidence_json=? WHERE outcome='CLAIMED'",
                            (json.dumps(intent),))
    elif change == "claim":
        store._conn.execute("UPDATE platform_landing_operations SET claim_id='other'")
    elif change == "usage":
        store.append_usage_observation(resolver, observation_id="ambiguous-usage",
            execution_id=store.get_task(resolver).execution_id, role="executor", model_id="other/model",
            provider_id="local", source_kind="native_summary", source_id="other-turn",
            status="PARTIAL", input_units=1)
    elif change == "source":
        source = artifacts.load_input_binding(store.get_task(recipient))["producer"]
        # Preserve the evidence envelope while simulating a changed source fact.
        value = {**source, "commit": "a" * 40}
        store._conn.execute("UPDATE task_evidence SET detail=?,value=?,raw_json_digest=? WHERE task_id=? AND category='AcceptedArtifact'",
            (json.dumps(value), artifacts._digest(value), artifacts._digest(value), source["task_id"]))
    else:
        store._conn.execute("UPDATE platform_goal_task_links SET goal_revision=goal_revision+1 WHERE task_id=?", (resolver,))
    with pytest.raises(TaskStoreError, match=reason):
        conflict_review.verified_merge_review(store, recipient, live_head=head)


def test_an_earlier_review_cannot_be_rebound_to_a_merge(repair_binding):
    store, recipient, _, args, _ = repair_binding
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (recipient,))
    with pytest.raises(TaskStoreError, match="fresh_recipient_required"):
        conflict_review.bind_merge_review(store, recipient, **args)
    assert artifacts._load_evidence(store.get_task(recipient), conflict_review.CATEGORY,
                                   store.get_task(recipient).execution_id) is None
