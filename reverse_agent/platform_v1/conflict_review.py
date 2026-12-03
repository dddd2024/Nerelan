"""Immutable repair provenance for the existing artifact review pipeline.

This is a staging contract, not an acceptance or a review scheduling shortcut.
The original AcceptedArtifact and ArtifactInput remain unchanged.
"""
from __future__ import annotations

import json
import hashlib
import os
import re
import subprocess
from pathlib import Path, PurePosixPath

from . import artifact_handoff as artifacts
from . import model_router
from .control_store import PlatformControlStore
from .functional_validation import git_output
from .run_store import TaskStoreError

CATEGORY = "ConflictMergeBinding"


def _candidate(store, task, *, old_identity, claim_id, resolver_task_id, live_head):
    control = PlatformControlStore(store)
    contract = artifacts.load_handoff_contract(task)
    if not artifacts.model_review_input(task) or contract["capability"] != "validate_task":
        raise TaskStoreError("conflict_review_recipient_invalid")
    # Reuse the normal checks of goal/version, accepted producer and object store.
    binding = artifacts.bind_consumer_input(store, task.id, allow_create=False)
    producer = binding["producer"]
    state = control.get_landing(old_identity)
    operation = control.landing_operation(old_identity, "conflict_push")
    if (state["repository"] != task.repository or state["goal_id"] != contract["goal_id"]
            or control.get_goal(contract["goal_id"]).status == "SUPERSEDED"
            or (state["phase"], state["parking_reason"]) not in {
                ("BLOCKED", "pull_request_merge_conflict"),
                ("SUPERSEDED", "conflict_repair_superseded")}
            or state["head_sha"] != producer["commit"]
            or operation is None or operation["claim_id"] != claim_id
            or operation["status"] != "SUCCEEDED"):
        raise TaskStoreError("conflict_review_push_unverified")
    intent = control.conflict_push_intent(old_identity, claim_id)
    hashes = {"head_sha", "main_sha", "new_head_sha", "tree_sha"}
    if (set(intent) != hashes | {"head_branch", "worktree"}
            or any(not isinstance(intent[key], str) or not re.fullmatch(r"[0-9a-f]{40}", intent[key])
                   for key in hashes)
            or not isinstance(intent["head_branch"], str) or not intent["head_branch"]
            or intent["head_branch"] in {"main", "master"}
            or not isinstance(intent["worktree"], str) or not os.path.isabs(intent["worktree"])
            or store._conn.execute("SELECT COUNT(*) FROM platform_landing_receipts WHERE identity=? "
                "AND operation='conflict_push' AND claim_id=? AND outcome='CLAIMED'",
                (old_identity, claim_id)).fetchone()[0] != 1):
        raise TaskStoreError("conflict_review_push_unverified")
    rows = store._conn.execute(
        "SELECT evidence_json FROM platform_landing_receipts WHERE identity=? "
        "AND operation='conflict_push' AND claim_id=? AND outcome='SUCCEEDED'",
        (old_identity, claim_id)).fetchall()
    expected = {"sha": intent["new_head_sha"], "tree": intent["tree_sha"],
                "parents": [intent["head_sha"], intent["main_sha"]]}
    if (len(rows) != 1 or intent["head_sha"] != producer["commit"]
            or live_head != expected["sha"]
            or len(set([expected["sha"], *expected["parents"]])) != 3):
        raise TaskStoreError("conflict_review_head_mismatch")
    receipt = json.loads(rows[0]["evidence_json"])
    if receipt.get("commit") != expected or receipt.get("observed_head") != live_head:
        raise TaskStoreError("conflict_review_push_unverified")
    # Resolve only through the configured repository, never an evidence-supplied path.
    from .repository_workspace import resolve_repository_workspace
    root = Path(resolve_repository_workspace(task.repository).repo_dir)
    if (git_output(root, "rev-parse", f"{live_head}^{{tree}}") != expected["tree"]
            or git_output(root, "rev-list", "--parents", "-n", "1", live_head).split()
                != [live_head, *expected["parents"]]):
        raise TaskStoreError("conflict_review_git_mismatch")
    resolver = store.get_task(resolver_task_id)
    resolver_links = store._conn.execute(
        "SELECT goal_id,goal_revision,plan_task_id FROM platform_goal_task_links WHERE task_id=?",
        (resolver.id,)).fetchall()
    attempt = artifacts._load_evidence(resolver, "ConflictRepairAttempt", resolver.execution_id)
    resolution = artifacts._load_evidence(resolver, "ConflictRepairResolution", resolver.execution_id)
    if (resolver.repository != task.repository or resolver.status != "READY_FOR_REVIEW"
            or resolver.id in {task.id, producer["task_id"]}
            or attempt is None or not resolution
            or attempt.get("landing_identity") != old_identity
            or attempt.get("goal_id") != contract["goal_id"]
            or attempt.get("head_sha") != intent["head_sha"]
            or attempt.get("main_sha") != intent["main_sha"]
            or len(resolver_links) != 1
            or resolver_links[0]["goal_id"] != contract["goal_id"]
            or resolver_links[0]["goal_revision"] != contract["goal_revision"]
            or resolver_links[0]["plan_task_id"] != "conflict-repair:" + old_identity
            or resolver.id != getattr(store.find_by_idempotency_key(
                "conflict-repair:" + old_identity), "id", None)):
        raise TaskStoreError("conflict_review_resolver_mismatch")
    if set(resolution) != set(attempt.get("conflicted_files", ())):
        raise TaskStoreError("conflict_review_resolution_mismatch")
    for name, digest in resolution.items():
        if (not isinstance(name, str) or PurePosixPath(name).is_absolute()
                or ".." in PurePosixPath(name).parts or "\\" in name):
            raise TaskStoreError("conflict_review_resolution_mismatch")
        blob = subprocess.run(["git", "-C", str(root), "cat-file", "blob", f"{live_head}:{name}"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=False)
        if blob.returncode or hashlib.sha256(blob.stdout).hexdigest() != digest:
            raise TaskStoreError("conflict_review_resolution_mismatch")
    observations = store.list_usage_observations(resolver.id)
    groups = model_router.store_groups(store)
    raw_models = {row.model_id for row in observations}
    models = {model_router.model_identity(row.model_id, groups) for row in observations}
    if (not observations or len(raw_models) != 1 or len(models) != 1 or "" in models
            or any(row.execution_id != resolver.execution_id or not (
                row.status == "OBSERVED" or row.status == "PARTIAL"
                and row.source_kind == "native_summary") for row in observations)):
        raise TaskStoreError("conflict_review_authorship_ambiguous")
    if resolver.executor_kind in {"codex", "claude_code"}:
        reported = {model_router.model_identity(model, groups)
                    for event in store.get_events(resolver.id) if event.type == "EXECUTOR_COMPLETED"
                    for model in event.metadata.get("models", ())}
        if reported != models:
            raise TaskStoreError("conflict_review_authorship_ambiguous")
    if store._conn.execute("SELECT 1 FROM durable_external_operations WHERE task_id=? "
            "AND state NOT IN ('SUCCESS','FAILED','RECONCILED') LIMIT 1", (resolver.id,)).fetchone():
        raise TaskStoreError("conflict_review_authorship_ambiguous")
    usage = [dict(row) for row in store._conn.execute(
        "SELECT * FROM task_usage_observations WHERE task_id=? ORDER BY id", (resolver.id,))]
    return {"version": 1, "task_id": task.id, "execution_id": task.execution_id,
            "contract_digest": artifacts._digest(contract), "input_digest": artifacts._digest(binding),
            "producer": producer, "old_identity": old_identity, "claim_id": claim_id,
            "push_intent_digest": artifacts._digest(intent),
            "commit": expected, "head_branch": intent["head_branch"],
            "resolver_task_id": resolver.id, "resolver_execution_id": resolver.execution_id,
            "resolver_model": next(iter(raw_models)), "usage_digest": artifacts._digest(usage),
            "attempt_digest": artifacts._digest(attempt),
            "resolution_digest": artifacts._digest(resolution)}


def bind_merge_review(store, task_id, *, old_identity, claim_id, resolver_task_id, live_head):
    """Stage a fresh review recipient; this does not authorize its dispatch.

    ``live_head`` must come from the host's fresh PR observation. This local
    primitive does not observe GitHub or grant authority to send a request.
    Scheduling still needs a workspace and checks over exactly this merge,
    with both the original authors and resolver excluded as reviewers.
    """
    with store._lock:
        owns_transaction = not store._conn.in_transaction
        if owns_transaction:
            store._conn.execute("BEGIN IMMEDIATE")
        try:
            task = store.get_task(task_id)
            if (task.status != "QUEUED" or store.list_usage_observations(task.id)
                    or store._conn.execute("SELECT 1 FROM durable_runs WHERE task_id=? LIMIT 1", (task.id,)).fetchone()
                    or any(row.get("category") == "ModelReview" for row in task.evidence_refs)):
                raise TaskStoreError("conflict_review_fresh_recipient_required")
            document = _candidate(store, task, old_identity=old_identity, claim_id=claim_id,
                                  resolver_task_id=resolver_task_id, live_head=live_head)
            store._bind_artifact_evidence(task.id, category=CATEGORY, label=task.execution_id,
                                         document=document)
            if owns_transaction:
                store._conn.commit()
            return document
        except BaseException:
            if owns_transaction:
                store._conn.rollback()
            raise


def verified_merge_review(store, task_id, *, live_head):
    """Revalidate all durable provenance and exact Git parents on every use."""
    task = store.get_task(task_id)
    document = artifacts._load_evidence(task, CATEGORY, task.execution_id)
    if document is None:
        raise TaskStoreError("conflict_review_binding_required")
    try:
        current = _candidate(store, task, old_identity=document["old_identity"],
            claim_id=document["claim_id"], resolver_task_id=document["resolver_task_id"],
            live_head=live_head)
        if current != document:
            raise TaskStoreError("conflict_review_binding_changed")
        return document
    except (KeyError, TypeError, ValueError) as exc:
        raise TaskStoreError("conflict_review_binding_invalid") from exc
