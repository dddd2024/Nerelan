"""Landing state and conflict-repair persistence mixin for PlatformControlStore (R-A2 split of #1575)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from typing import Any, Mapping

from .run_store import TaskStoreError


def _cs() -> Any:
    from . import control_store as cs

    return cs


class LandingStoreMixin:
    """Durable landing progression, operation claims, receipts, and conflict repairs."""

    _conn: sqlite3.Connection
    _lock: Any

    def landing_progress(self, goal_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM platform_landing_state WHERE goal_id=? ORDER BY rowid DESC LIMIT 1",
                (goal_id,)).fetchone()
        return dict(row) if row else None

    def recoverable_landing(self, goal_id: str) -> dict[str, Any]:
        """Only an execution-complete Goal parked at the authorization boundary."""
        with self._lock:
            goal = self.get_goal(goal_id)
            landing = self.landing_progress(goal_id)
            if (goal.status != "COMPLETED" or not goal.window_id or not landing
                    or landing["phase"] != "BLOCKED"
                    or landing["parking_reason"] != "landing_denied_by_window"
                    or landing["tick_lease_ms"] > _cs()._utc_now_ms()):
                raise TaskStoreError("landing_recovery_not_eligible")
            return landing

    def landing_recovery_identity(self, window: Any) -> str:
        if window is None or window.capabilities != (_cs().OWNER_LANDING_CAPABILITY,) or not self.is_owner_window(window):
            return ""
        with self._lock:
            row = self._conn.execute(
                "SELECT subject_id FROM platform_operation_receipts WHERE window_id=? AND operation_type=? "
                "AND decision='allowed' AND confirmation_mode=? ORDER BY seq LIMIT 1",
                (window.id, _cs().OWNER_LANDING_RECOVERY_RECEIPT, _cs().OWNER_WINDOW_MODE)).fetchone()
            return str(row["subject_id"]) if row is not None else ""

    def lease_landing_tick(self, identity: str, now: int) -> bool:
        # A persisted lease also fences competing host processes. Remote writes
        # have their own non-expiring claims and must be reconciled after a crash.
        with self._lock:
            return self._conn.execute(
                "UPDATE platform_landing_state SET tick_lease_ms=? WHERE identity=? "
                "AND next_attempt_ms<=? AND tick_lease_ms<=? AND phase NOT IN ('BLOCKED','COMPLETE','SUPERSEDED')",
                (now + 300000, identity, now, now)).rowcount == 1

    def finish_landing_tick(self, identity: str, phase: str, reason: str, retry: int, *, lease: int | None = None) -> dict[str, Any]:
        with self._lock:
            self._conn.execute(
                "UPDATE platform_landing_state SET phase=?,parking_reason=?,next_attempt_ms=?,tick_lease_ms=0 "
                "WHERE identity=? AND (? IS NULL OR tick_lease_ms=?)",
                (phase, reason, retry, identity, lease, lease))
        return self.get_landing(identity)

    def ensure_landing(self, *, repository: str, goal_id: str, pr_number: int,
                       head_sha: str, review_round: int) -> dict[str, Any]:
        """Persist local intent, never a replica of GitHub state or authority."""
        if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
                or type(pr_number) is not int or pr_number <= 0
                or not re.fullmatch(r"[0-9a-f]{40}", head_sha)
                or type(review_round) is not int or review_round < 1):
            raise TaskStoreError("invalid_landing_identity")
        if self.get_goal(goal_id).repository != repository:
            raise TaskStoreError("landing_goal_repository_mismatch")
        identity = _cs().sha256_json([repository, goal_id, pr_number, head_sha, review_round])
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO platform_landing_state "
                "(identity,repository,goal_id,pr_number,head_sha,review_round) VALUES (?,?,?,?,?,?)",
                (identity, repository, goal_id, pr_number, head_sha, review_round))
        return self.get_landing(identity)

    def get_landing(self, identity: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM platform_landing_state WHERE identity=?",
                                     (identity,)).fetchone()
        if row is None:
            raise TaskStoreError("landing_not_found")
        return dict(row)

    def schedule_landing(self, identity: str, *, expected_phase: str, phase: str,
                         next_attempt_ms: int = 0) -> dict[str, Any]:
        """Compare-and-set local coordination state, never external completion."""
        if (phase not in {"PENDING", "WAITING", "RECONCILING", "BLOCKED"}
                or type(next_attempt_ms) is not int or next_attempt_ms < 0):
            raise TaskStoreError("invalid_landing_schedule")
        with self._lock:
            cur = self._conn.execute(
                "UPDATE platform_landing_state SET phase=?,next_attempt_ms=? "
                "WHERE identity=? AND phase=?",
                (phase, next_attempt_ms, identity, expected_phase))
            if cur.rowcount != 1:
                raise TaskStoreError("landing_state_changed")
            return self.get_landing(identity)

    def list_conflict_blocked_landings(self, *, limit: int = 10) -> tuple[dict[str, Any], ...]:
        """List BLOCKED/pull_request_merge_conflict landing rows under the store lock."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT identity, goal_id FROM platform_landing_state "
                "WHERE phase = 'BLOCKED' AND parking_reason = 'pull_request_merge_conflict' "
                "ORDER BY next_attempt_ms ASC, rowid ASC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return tuple(dict(row) for row in rows)

    # Parking reasons that are host failures by construction: a newer host authority may
    # re-arm each of them once (#1887), as may any ``conflict_repair_host_failure:<class>``
    # the resolver reports for a host/executor-class task failure (#1912).
    _HOST_CONFLICT_REPAIR_REASONS = (
        "conflict_repair_branch_unknown", "conflict_repair_repo_unavailable",
        "conflict_repair_commits_unavailable", "conflict_repair_worktree_add_failed",
        "conflict_repair_merge_failed_without_conflicts", "conflict_repair_resolver_exception",
    )
    _HOST_FAILURE_PREFIX = "conflict_repair_host_failure:"
    _LEGACY_RESOLVER_FALSE = "conflict_repair_resolver_returned_false"

    @staticmethod
    def _host_failure_classes() -> tuple[str, ...]:
        from .model_availability import HOST_RETRY_CLASSES
        from .model_profiles import HOST_PLUMBING_CLASSES
        from .conflict_repair import UNSETTLED_EXECUTION_CLASSES
        # An attempt whose execution is unsettled stays held: re-arming it could start a
        # second executor beside the first.
        return tuple(sorted((HOST_PLUMBING_CLASSES | HOST_RETRY_CLASSES) - UNSETTLED_EXECUTION_CLASSES))

    def _host_failure_reasons(self) -> tuple[str, ...]:
        """Every re-armable ``conflict_repair_host_failure:<class>`` reason: the suffix must
        be a current host failure class, so a persisted reason naming an unsettled class
        (or anything else) is never re-armed."""
        return tuple(self._HOST_FAILURE_PREFIX + name for name in self._host_failure_classes())

    def _rearmable_host_reason(self, reason: str) -> bool:
        return reason in self._HOST_CONFLICT_REPAIR_REASONS or reason in self._host_failure_reasons()

    def _legacy_host_failure_sql(self, alias: str) -> tuple[str, tuple[str, ...]]:
        """SQL for a landing parked before #1912 whose repair never failed on its merits.

        Before #1912 the resolver collapsed every non-success into
        ``conflict_repair_resolver_returned_false``. Such a landing is a host failure when its
        latest repair task either never executed (still QUEUED: the resolver gave up during
        host-side preparation) or FAILED with a host/executor class. A task that ran and
        failed for any other reason stays a logical failure and is never re-armed.
        """
        classes = self._host_failure_classes()
        marks = ",".join("?" * len(classes))
        sql = (
            f"({alias}.parking_reason='{self._LEGACY_RESOLVER_FALSE}' AND EXISTS ("
            "SELECT 1 FROM tasks t WHERE t.id=(SELECT t2.id FROM tasks t2 "
            f"WHERE t2.idempotency_key=('conflict-repair:'||{alias}.identity) "
            f"OR t2.idempotency_key LIKE ('conflict-repair:'||{alias}.identity||':%') "
            "ORDER BY t2.created_at DESC, t2.rowid DESC LIMIT 1) "
            f"AND (t.status='QUEUED' OR (t.status='FAILED' AND lower(t.failure_classification) IN ({marks})))))"
        )
        return sql, classes

    def rearm_host_conflict_repairs(self, window_id: str, authority: str) -> None:
        """Scan a bounded batch of eligible failures in the active window."""
        if not authority:
            return
        legacy_sql, legacy_args = self._legacy_host_failure_sql("s")
        reasons = (*self._HOST_CONFLICT_REPAIR_REASONS, *self._host_failure_reasons())
        host = ",".join("?" * len(reasons))
        with self._lock:
            rows = self._conn.execute(
                "SELECT s.identity FROM platform_landing_state s JOIN platform_goals g ON g.id=s.goal_id "
                "WHERE s.phase='BLOCKED' AND g.window_id=? AND ("
                f"(s.parking_reason IN ({host}) "
                "AND EXISTS (SELECT 1 FROM platform_conflict_repair_attempts a WHERE a.identity=s.identity "
                "AND a.failure_reason=s.parking_reason AND a.authority<>?)) "
                f"OR {legacy_sql}) "
                "AND NOT EXISTS (SELECT 1 FROM platform_conflict_repair_attempts a "
                "WHERE a.identity=s.identity AND a.authority=?) ORDER BY s.rowid LIMIT 10",
                (window_id, *reasons, authority, *legacy_args, authority)).fetchall()
        for row in rows:
            self.prepare_conflict_repair(row["identity"], authority)

    def prepare_conflict_repair(self, identity: str, authority: str) -> dict[str, Any]:
        """Re-arm known host failures once per authority and preserve the reason."""
        legacy_sql, legacy_args = self._legacy_host_failure_sql("s")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                landing = self.get_landing(identity)
                reason = landing["parking_reason"]
                prior = self._conn.execute(
                    "SELECT authority FROM platform_conflict_repair_attempts WHERE identity=? "
                    "AND failure_reason=? AND authority<>? ORDER BY rowid DESC LIMIT 1",
                    (identity, reason, authority)).fetchone()
                if authority and landing["phase"] == "BLOCKED":
                    rearmed_from = None
                    if reason == "pull_request_merge_conflict":
                        self._conn.execute(
                            "INSERT OR IGNORE INTO platform_conflict_repair_attempts(identity,authority) VALUES (?,?)",
                            (identity, authority))
                    elif prior is not None and self._rearmable_host_reason(reason):
                        rearmed_from = {"authority": prior["authority"], "reason": reason}
                    elif reason == self._LEGACY_RESOLVER_FALSE and self._conn.execute(
                            f"SELECT 1 FROM platform_landing_state s WHERE s.identity=? AND {legacy_sql}",
                            (identity, *legacy_args)).fetchone() is not None:
                        rearmed_from = {"authority": prior["authority"] if prior is not None else "",
                                        "reason": reason, "legacy": True}
                    if rearmed_from is not None:
                        inserted = self._conn.execute(
                            "INSERT OR IGNORE INTO platform_conflict_repair_attempts "
                            "(identity,authority,rearmed_from) VALUES (?,?,?)",
                            (identity, authority, json.dumps(rearmed_from)))
                        if inserted.rowcount == 1:
                            self._conn.execute(
                                "UPDATE platform_landing_state SET parking_reason='pull_request_merge_conflict', "
                                "next_attempt_ms=0 WHERE identity=? AND phase='BLOCKED' AND parking_reason=?",
                                (identity, reason))
                self._conn.commit()
                return self.get_landing(identity)
            except BaseException:
                self._conn.rollback()
                raise

    def count_conflict_repairs(self, goal_id: str, pr_number: int) -> int:
        """Count completed conflict repairs (pushed and superseded) for (goal_id, pr_number).

        A failed attempt parks only its own head and published nothing, so it must not
        consume the round allowance of a later head of the same PR.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM platform_landing_state "
                "WHERE goal_id = ? AND pr_number = ? AND phase = 'SUPERSEDED' "
                "AND parking_reason = 'conflict_repair_superseded'",
                (goal_id, int(pr_number)),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def transition_conflict_landing(
        self,
        identity: str,
        *,
        phase: str,
        parking_reason: str,
    ) -> dict[str, Any]:
        """Compare-and-set transition for a BLOCKED/pull_request_merge_conflict landing row."""
        if phase not in {"BLOCKED", "SUPERSEDED"} or not parking_reason.strip():
            raise TaskStoreError("invalid_landing_schedule")
        with self._lock:
            cur = self._conn.execute(
                "UPDATE platform_landing_state SET phase=?, parking_reason=?, next_attempt_ms=0 "
                "WHERE identity=? AND phase='BLOCKED' AND parking_reason='pull_request_merge_conflict'",
                (phase, parking_reason.strip(), identity),
            )
            if cur.rowcount != 1:
                raise TaskStoreError("landing_state_changed")
            self._conn.execute(
                "UPDATE platform_conflict_repair_attempts SET failure_reason=? WHERE identity=? "
                "AND rowid=(SELECT MAX(rowid) FROM platform_conflict_repair_attempts WHERE identity=?)",
                (parking_reason.strip(), identity, identity))
            return self.get_landing(identity)

    def complete_conflict_repair_landing(
        self,
        *,
        old_identity: str,
        repository: str,
        goal_id: str,
        pr_number: int,
        new_head_sha: str,
        review_round: int,
    ) -> dict[str, Any]:
        """Atomically supersede the conflict-blocked landing and register the repaired head."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "UPDATE platform_landing_state SET phase='SUPERSEDED', "
                    "parking_reason='conflict_repair_superseded', next_attempt_ms=0 "
                    "WHERE identity=? AND phase='BLOCKED' AND parking_reason='pull_request_merge_conflict'",
                    (old_identity,),
                )
                if cur.rowcount != 1:
                    raise TaskStoreError("landing_state_changed")
                new_state = self.ensure_landing(
                    repository=repository,
                    goal_id=goal_id,
                    pr_number=pr_number,
                    head_sha=new_head_sha,
                    review_round=review_round,
                )
                self._conn.execute("COMMIT")
                return new_state
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def claim_landing_operation(self, identity: str, operation: str, *, window_id: str,
                                conflict_intent: Mapping[str, str] | None = None) -> str | None:
        """Atomic cross-connection claim. Interrupted claims are never auto-replayed."""
        if operation not in {"review_comment", "resolve_comment", "update_branch", "mark_ready", "verdict", "merge",
                             "conflict_push"}:
            raise TaskStoreError("unsupported_landing_operation")
        conflict_push = operation == "conflict_push"
        intent = dict(conflict_intent) if conflict_intent is not None else {}
        if conflict_push or conflict_intent is not None:
            hashes = ("head_sha", "main_sha", "new_head_sha", "tree_sha")
            if (not conflict_push or set(intent) != {*hashes, "head_branch", "worktree"}
                    or any(not isinstance(intent.get(k), str) or not re.fullmatch(r"[0-9a-f]{40}", intent[k])
                           for k in hashes)
                    or len({intent["head_sha"], intent["main_sha"], intent["new_head_sha"]}) != 3
                    or not isinstance(intent["head_branch"], str) or not intent["head_branch"]
                    or intent["head_branch"] in {"main", "master"}
                    or not isinstance(intent["worktree"], str) or not os.path.isabs(intent["worktree"])):
                raise TaskStoreError("conflict_push_intent_invalid")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                state = self.get_landing(identity)
                if self.get_goal(state["goal_id"]).status == "SUPERSEDED":
                    raise TaskStoreError("goal_source_issue_closed")
                window = self.get_window(window_id)
                if (not self._window_current_locked(window_id)
                        or state["repository"] not in window.repositories
                        or not (_cs().OWNER_LANDING_CAPABILITY in window.capabilities
                                or operation in _cs().COMMENT_OPERATIONS and "open_draft_pr" in window.capabilities)
                        or window.confirmation_mode == "DELEGATED_CONTROLLER"
                        or self.window_policy_binding(window_id)["policy_digest_sha256"]):
                    raise TaskStoreError("landing_window_denied")
                if (self.is_owner_window(window) and window.capabilities == (_cs().OWNER_LANDING_CAPABILITY,)
                        and operation in {*_cs().COMMENT_OPERATIONS, "update_branch", "conflict_push"}):
                    raise TaskStoreError("landing_recovery_write_outside_scope")
                if operation not in _cs().COMMENT_OPERATIONS:
                    self.check_owner_landing_scope(window, state["goal_id"], identity=identity)
                now = _cs()._utc_now_ms()
                row = self._conn.execute(
                    "SELECT * FROM platform_landing_operations WHERE identity=? AND operation=?",
                    (identity, operation)).fetchone()
                if conflict_push:
                    if (state["phase"] != "BLOCKED" or state["parking_reason"] != "pull_request_merge_conflict"
                            or intent["head_sha"] != state["head_sha"]):
                        raise TaskStoreError("conflict_push_state_changed")
                elif state["phase"] in {"BLOCKED", "COMPLETE", "SUPERSEDED"}:
                    self._conn.commit()
                    return None
                if state["next_attempt_ms"] > now or (row and (
                        row["status"] != "ABSENT" or row["next_attempt_ms"] > now)):
                    self._conn.commit()
                    return None
                claim = _cs()._id("landing")
                self._conn.execute(
                    "INSERT INTO platform_landing_operations VALUES (?,?,?,?,?,0) "
                    "ON CONFLICT(identity,operation) DO UPDATE SET claim_id=excluded.claim_id, "
                    "window_id=excluded.window_id,status=excluded.status,next_attempt_ms=0",
                    (identity, operation, claim, window_id, "CLAIMED"))
                self._landing_receipt(identity, operation, claim, window_id, "CLAIMED", intent)
                self._conn.commit()
                return claim
            except BaseException:
                self._conn.rollback()
                raise

    def landing_operation(self, identity: str, operation: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM platform_landing_operations WHERE identity=? AND operation=?",
                (identity, operation)).fetchone()
            return dict(row) if row else None

    def conflict_push_intent(self, identity: str, claim_id: str) -> dict[str, str]:
        """Read the immutable parameters recorded before the matching push."""
        with self._lock:
            receipt = self._conn.execute(
                "SELECT evidence_json FROM platform_landing_receipts "
                "WHERE identity=? AND operation='conflict_push' AND claim_id=? AND outcome='CLAIMED'",
                (identity, claim_id),
            ).fetchone()
        if receipt is None:
            raise TaskStoreError("conflict_push_intent_missing")
        return json.loads(receipt["evidence_json"])

    def pending_landing_operations(self, identity: str) -> tuple[str, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT operation FROM platform_landing_operations WHERE identity = ? "
                "AND status IN ('CLAIMED', 'UNKNOWN') ORDER BY operation", (identity,),
            ).fetchall()
        return tuple(str(row["operation"]) for row in rows)

    def record_landing_outcome(self, identity: str, operation: str, claim_id: str, *,
                               outcome: str, evidence: Mapping[str, Any],
                               next_attempt_ms: int = 0) -> None:
        """Only reconciled external evidence can establish success or safe retry.

        UNKNOWN and FAILED remain blocked; ABSENT explicitly proves safe retry.
        Receipts record observations and never advance a loop to merged.
        """
        if (outcome not in {"SUCCEEDED", "ABSENT", "UNKNOWN", "FAILED"}
                or type(next_attempt_ms) is not int or next_attempt_ms < 0
                or not evidence):
            raise TaskStoreError("invalid_landing_outcome")
        _cs().reject_sensitive_keys(evidence)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "UPDATE platform_landing_operations SET status=?,next_attempt_ms=? "
                    "WHERE identity=? AND operation=? AND claim_id=? AND status IN ('CLAIMED','UNKNOWN')",
                    (outcome, next_attempt_ms, identity, operation, claim_id))
                if cur.rowcount != 1:
                    raise TaskStoreError("landing_claim_mismatch")
                row = self.landing_operation(identity, operation)
                self._conn.execute(
                    "UPDATE platform_landing_state SET next_attempt_ms=? WHERE identity=?",
                    (next_attempt_ms, identity))
                self._landing_receipt(identity, operation, claim_id, row["window_id"], outcome, evidence)
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    def _landing_receipt(self, identity, operation, claim, window, outcome, evidence):
        self._conn.execute(
            "INSERT INTO platform_landing_receipts "
            "(identity,operation,claim_id,window_id,outcome,evidence_json,created_at) VALUES (?,?,?,?,?,?,?)",
            (identity, operation, claim, window, outcome, _cs().canonical_json(evidence), _cs()._utc_now_precise()))

    def landing_receipts(self, identity: str) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return tuple(dict(row) for row in self._conn.execute(
                "SELECT * FROM platform_landing_receipts WHERE identity=? ORDER BY id", (identity,)))
