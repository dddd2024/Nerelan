"""Settle one expired strict native success before a new native consent.

The ordinary desktop recovery owns its own path. This path never dispatches,
retires claims, reconciles historical UNKNOWN operations or grants authority.
"""
from datetime import datetime, timedelta
import json
from pathlib import Path
import re

from . import native_owner_identity
from .control_store import canonical_json, sha256_json
from .repository_workspace import resolve_repository_workspace
from .run_store import _utc_now_ms

_SHA256 = re.compile("[0-9a-f]{64}")


def recover_expired_native_success(control, workspace_root, owner):
    """Only the sole ACTIVE claim may qualify; an ambiguous set remains held."""
    with control.task_store._lock:
        if control._conn.execute("SELECT COUNT(*) FROM platform_coordinator_claims WHERE status='ACTIVE'").fetchone()[0] != 1:
            return False
        claims = control._conn.execute(
            "SELECT c.* FROM platform_coordinator_claims c "
            "JOIN platform_autonomous_windows w ON w.id=c.window_id "
            "JOIN tasks t ON t.id=c.task_id WHERE c.status='ACTIVE' "
            "AND w.confirmation_mode='NATIVE_OWNER' AND julianday(w.expires_at)<=julianday('now') "
            "AND t.status='READY_FOR_REVIEW' LIMIT 2").fetchall()
    if len(claims) != 1:
        return False
    claim = claims[0]
    from .local_drafts import _host_exited, _settle_dead_success
    if (not re.fullmatch(r"task-[A-Za-z0-9_-]+", claim["task_id"])
            or claim["expires_at_ms"] > _utc_now_ms() or not _host_exited(claim["owner"])):
        return False
    # The existing success checker takes BEGIN IMMEDIATE and rechecks the
    # exact owner, epoch, run, operation and published validation evidence.
    return _settle_dead_success(control, claim, Path(workspace_root).resolve() / claim["task_id"],
                                native_owner=owner)


def strict_success_repository(control, claim, task, goal, window, owner):
    """Read the exact native receipt under the existing settlement transaction."""
    conn = control._conn
    if (not conn.in_transaction or native_owner_identity.interactive_owner() != owner
            or window.confirmation_mode != "NATIVE_OWNER" or window.confirmation != "ACTIVATE"
            or window.capabilities != ("execute_task",) or window.policy_revision != 1
            or (window.status, window.stop_reason) not in {("ACTIVE", ""), ("EXPIRED", "window_expired")}
            or window.owner_identity != owner.sid
            or window.provider_quota_state != "UNKNOWN" or window.enforcement_class != "HARD_ADMISSION_ENFORCED"
            or (window.per_task_token_reservation, window.per_task_cost_reservation,
                window.observed_token_units, window.observed_cost_micro_units,
                window.unknown_observation_count) != (0, 0, 0, 0, 0)
            or task.executor_kind != "codex" or task.permission_profile != "AUTONOMOUS_WINDOW"
            or goal.executor_kind != "codex" or goal.orchestration_mode != "single"
            or not goal.binding_ref or goal.binding_ref != task.binding_ref
            or task.idempotency_key != f"goal:{goal.id}:r{goal.revision}:{goal.tasks[0]['id']}"
            or goal.tasks[0].get("agent_role") or goal.tasks[0].get("dependencies")
            or goal.tasks[0].get("validation_command_id")
            or goal.tasks[0].get("capability", "execute_task") != "execute_task"
            or not conn.execute("SELECT julianday(?) <= julianday('now')", (window.expires_at,)).fetchone()[0]
            or datetime.fromisoformat(window.expires_at) - datetime.fromisoformat(window.starts_at) != timedelta(minutes=30)
            or conn.execute("SELECT COUNT(*) FROM platform_coordinator_claims WHERE status='ACTIVE'").fetchone()[0] != 1
            or not conn.execute(
                "SELECT 1 FROM platform_coordinator_claims WHERE task_id=? AND window_id=? "
                "AND owner=? AND epoch=? AND status='ACTIVE' AND expires_at_ms<=?",
                (task.id, window.id, claim["owner"], claim["epoch"], _utc_now_ms())).fetchone()):
        return None
    artifact = {"goal_id": goal.id, "revision": goal.revision, "spec_markdown": goal.spec_markdown,
                "plan_markdown": goal.plan_markdown, "tasks": list(goal.tasks),
                "acceptance_criteria": list(goal.acceptance_criteria)}
    if sha256_json(artifact) != goal.artifact_digest:
        return None
    # NativeGoalAdmission's exact fixed payload. A damaged window is not a receipt.
    policy = {"window_id": window.id, "policy_id": window.policy_id, "policy_revision": 1,
              "owner_identity": owner.sid, "starts_at": window.starts_at, "expires_at": window.expires_at,
              "repositories": list(window.repositories), "capabilities": ["execute_task"],
              "max_tasks": 1, "max_concurrent_tasks": 1, "max_retries": 0,
              "max_token_units": 0, "max_cost_micro_units": 0,
              "provider_quota_state": "UNKNOWN", "enforcement_class": "HARD_ADMISSION_ENFORCED"}
    if sha256_json(policy) != window.policy_digest:
        return None
    rows = conn.execute(
        "SELECT * FROM platform_operation_receipts WHERE window_id=? AND operation_type='native_goal_admission'",
        (window.id,)).fetchall()
    if len(rows) != 1:
        return None
    r = rows[0]
    proof = json.loads(r["evidence_json"])
    authority = control.window_policy_binding(window.id)["authority"]
    receipt_preconditions = {"status": "ACTIVE", "starts_at": window.starts_at, "expires_at": window.expires_at,
                             "policy_digest": window.policy_digest, "capabilities": window.capabilities,
                             "repositories": window.repositories, "authority_digest": sha256_json(authority)}
    receipt_budget = {"tasks_remaining": 1, "retries_remaining": 0, "max_concurrent_tasks": 1,
                      "observed_token_units": 0, "observed_cost_micro_units": 0, "unknown_observation_count": 0}
    if (not isinstance(proof, dict) or proof.get("unknown_claim_isolation") is not None
            or "unknown_claim_isolation" not in proof
            or r["subject_id"] != goal.id or r["repository"] != task.repository
            or r["reason"] != "native_owner_exact_scope" or r["decision"] != "allowed"
            or r["confirmation_mode"] != "NATIVE_OWNER" or r["capability"] != "execute_task"
            or r["actor"] != owner.sid or r["policy_revision"] != 1 or r["policy_digest"] != window.policy_digest
            or r["external_id"] or r["remaining_tasks"] != 1
            or r["preconditions_digest"] != sha256_json(receipt_preconditions)
            or json.loads(r["budget_json"]) != receipt_budget
            or not datetime.fromisoformat(window.starts_at) - timedelta(seconds=1)
                <= datetime.fromisoformat(r["created_at"]) <= datetime.fromisoformat(window.expires_at)
            or r["input_digest"] != sha256_json(proof) or r["result"] != canonical_json(proof)[:300]
            or proof.get("goal_revision") != goal.revision or proof.get("base_sha") != task.branch
            or proof.get("binding_ref") != task.binding_ref
            or not _SHA256.fullmatch(str(proof.get("scope_digest", "")))
            or not re.fullmatch("[0-9a-f]{32}", str(proof.get("host_instance_id", "")))
            or proof.get("native_mechanism") != "Windows token SID + WTS console + native desktop dialog"):
        return None
    identity = proof.get("owner")
    binding = proof.get("approved_binding")
    if (not isinstance(identity, dict) or set(identity) != {"sid", "session_id"}
            or identity["sid"] != owner.sid or type(identity["session_id"]) is not int
            or not isinstance(binding, dict)
            or set(binding) != {"binding_ref", "model_id", "connection_id", "executor_id",
                                "provider_id", "auth_method", "base_url"}
            or binding["binding_ref"] != task.binding_ref or binding["executor_id"] != "codex"
            or binding["auth_method"] != "external_cli_session"
            or any(not isinstance(v, str) or not v for v in binding.values())):
        return None
    if (conn.execute("SELECT COUNT(*) FROM platform_budget_reservations WHERE task_id=?", (task.id,)).fetchone()[0] != 1
            or not conn.execute(
                "SELECT 1 FROM platform_budget_reservations WHERE task_id=? AND window_id=? AND claim_epoch=? "
                "AND state='ACTIVE' AND reserved_token_units=0 AND reserved_cost_micro_units=0 "
                "AND observed_token_units IS NULL AND observed_cost_micro_units IS NULL "
                "AND reconciled_at='' AND settlement_json='{}'",
                (task.id, window.id, claim["epoch"])).fetchone()
            or conn.execute("SELECT 1 FROM platform_usage_charges WHERE task_id=?", (task.id,)).fetchone()):
        return None
    workspace = resolve_repository_workspace(task.repository)
    repo = workspace.repo_dir.resolve(strict=True)
    if (workspace.repository != task.repository or workspace.mode not in {"local", "github"}
            or Path(proof["workspace"]).resolve(strict=True) != repo):
        return None
    return repo


def strict_success_still_current(control, claim, task, window, run, owner):
    """Recheck external identity and fresh clocks after Git/validation I/O."""
    from .local_drafts import _host_exited
    conn = control._conn
    if (not conn.in_transaction or native_owner_identity.interactive_owner() != owner
            or not _host_exited(claim["owner"])):
        return False
    # This is still the settlement BEGIN IMMEDIATE, not a new transaction.
    now = _utc_now_ms()
    return conn.execute(
        "SELECT 1 FROM platform_coordinator_claims c "
        "JOIN platform_autonomous_windows w ON w.id=c.window_id "
        "JOIN durable_runs r ON r.task_id=c.task_id "
        "WHERE c.task_id=? AND c.window_id=? AND c.owner=? AND c.epoch=? "
        "AND c.status='ACTIVE' AND c.expires_at_ms=? AND c.expires_at_ms<=? "
        "AND w.confirmation_mode='NATIVE_OWNER' AND w.owner_identity=? AND w.policy_digest=? "
        "AND w.expires_at=? AND w.status=? AND w.stop_reason=? AND julianday(w.expires_at)<=julianday('now') "
        "AND r.run_id=? AND r.execution_id=? AND r.lease_owner=? AND r.lease_epoch=? "
        "AND r.lease_expiry_ms=? AND 0<r.lease_expiry_ms AND r.lease_expiry_ms<=? "
        "AND r.recovery_classification='normal' AND r.accepted_checkpoint='POST_VALIDATION' "
        "AND (SELECT COUNT(*) FROM platform_coordinator_claims WHERE status='ACTIVE')=1",
        (task.id, window.id, claim["owner"], claim["epoch"], claim["expires_at_ms"], now,
         owner.sid, window.policy_digest, window.expires_at, window.status, window.stop_reason,
         run["run_id"], task.execution_id, claim["owner"], claim["epoch"], run["lease_expiry_ms"], now),
    ).fetchone() is not None
