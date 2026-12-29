"""Durable lease, checkpoint, quota pause, and fenced-mutation mixin for TaskStore (R-A2 split of #1575)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from .run_store_locking import _with_store_lock


def _rs() -> Any:
    from . import run_store as rs

    return rs


class TaskStoreDurableMixin:
    """Durable execution leases, checkpoints, external ops, and fenced writes."""

    _conn: Any
    _lock: Any
    _db_path: str

    def _research_lease_control(self):
        if self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'platform_research_goal_sources'",
        ).fetchone():
            # Resolve the control store before BEGIN so older connections can
            # initialize control schema without committing this lease write.
            from .control_store import PlatformControlStore
            return PlatformControlStore(self)
        return None

    @_with_store_lock
    def _acquire_durable_lease(
        self,
        *,
        task_id: str,
        execution_id: str,
        lease_owner: str,
        expiry_ms: int = 600000,
        execution_authority_sha: str = "",
        planning_sha: str = "",
        task_status: str | None = None,
        repository_base_sha: str = "",
        worktree_path: str = "",
        checkpoint_db_path: str = "",
    ) -> Any:
        """Atomically claim a durable lease in a single SQLite write transaction.

        Validates in ONE BEGIN IMMEDIATE transaction:
        - _rs().Task exists
        - _rs().Task.status == QUEUED (or matches the provided task_status override)
        - _rs().Task.executor_kind == "opencode"
        - _rs().Task.orchestration_mode == "sequential_team"
        - No durable run already exists for this task
        - Creates the run with empty worktree identity and transitions
          _rs().Task QUEUED -> PREPARING_WORKSPACE.

        Two concurrent TaskStore connections racing on the same SQLite file
        are serialized at the SQLite level: only one wins.
        """
        research_control = self._research_lease_control()
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            task_row = cur.execute(
                "SELECT id, status, execution_id, executor_kind, "
                "orchestration_mode, repository FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if task_row is None:
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(f"task_not_found:{task_id}")
            current_status = task_row["status"]
            current_executor_kind = task_row["executor_kind"]
            current_orchestration_mode = task_row["orchestration_mode"]
            if current_executor_kind not in ("opencode", "deterministic_fixture", "codex", "claude_code"):
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(
                    f"durable_claim_wrong_executor_kind:{task_id}:"
                    f"expected=opencode_or_deterministic_fixture:actual={current_executor_kind}"
                )
            if current_orchestration_mode not in ("sequential_team", "single"):
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(
                    f"durable_claim_wrong_orchestration_mode:{task_id}:"
                    f"expected=sequential_team_or_single:actual={current_orchestration_mode}"
                )
            if task_status is not None and current_status != task_status:
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(
                    f"durable_claim_wrong_task_status:{task_id}:"
                    f"expected={task_status}:actual={current_status}"
                )
            if task_status is None and current_status not in (
                "QUEUED", "PREPARING_WORKSPACE", "RUNNING",
                "RUNNING_FIXTURE", "VALIDATING",
            ):
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(
                    f"durable_claim_task_not_active:{task_id}:"
                    f"status={current_status}"
                )
            if research_control is not None:
                research_control._require_research_worker_slot(task_id, task_row["repository"])
            existing = cur.execute(
                "SELECT dr.run_id FROM durable_runs dr WHERE dr.task_id = ? "
                "LIMIT 1",
                (task_id,),
            ).fetchone()
            if existing is not None:
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(
                    f"durable_run_already_active:{task_id}"
                )
            now = _rs()._utc_now()
            now_ms = _rs()._utc_now_ms()
            run_id = f"run-{task_id}-{_rs()._short_uuid()}"
            cur.execute(
                "INSERT INTO durable_runs "
                "(run_id, task_id, execution_id, execution_authority_sha, planning_sha, "
                "repository_base_sha, worktree_path, worktree_head_sha, worktree_prepared_at, "
                "current_role, role_attempt, accepted_checkpoint, "
                "planner_handoff_digest, coder_product_diff_digest, reviewer_handoff_digest, "
                "partial_coder_diff_digest, "
                "validation_command_id, validation_exit_code, validation_output_digest, "
                "lease_owner, lease_epoch, heartbeat_at_ms, lease_expiry_ms, "
                "checkpoint_db_path, "
                "recovery_classification, interrupted_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, '', '', '', '', '', 1, '', '', '', '', '', '', "
                "NULL, '', ?, 1, ?, ?, '', 'normal', '', ?, ?)",
                (
                    run_id, task_id, execution_id,
                    execution_authority_sha or "",
                    planning_sha or "",
                    lease_owner, now_ms, now_ms + expiry_ms,
                    now, now,
                ),
            )
            cur.execute(
                "UPDATE tasks SET status = 'PREPARING_WORKSPACE', updated_at = ? "
                "WHERE id = ?",
                (now, task_id),
            )
            cur.execute("COMMIT")
            row = cur.execute(
                "SELECT * FROM durable_runs WHERE run_id = ?", (run_id,),
            ).fetchone()
            return self._lease_handle_from_row(row)
        except _rs().TaskStoreError:
            if self._conn.in_transaction:
                cur.execute("ROLLBACK")
            raise
        except Exception as exc:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise _rs().TaskStoreError(
                f"acquire_durable_lease_failed:{exc}"
            ) from exc

    def _find_active_durable_run(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT dr.*, t.status FROM durable_runs dr "
                "JOIN tasks t ON t.id = dr.task_id "
                "WHERE dr.task_id = ? "
                "AND t.status NOT IN ('READY_FOR_REVIEW', 'READY_FOR_REVIEW_FIXTURE', "
                "'FAILED', 'BLOCKED', 'CANCELLED') "
                "ORDER BY dr.created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if row is None:
                return None
            return dict(row)

    def _get_durable_run(self, run_id: str) -> Any:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM durable_runs WHERE run_id = ?", (run_id,),
            ).fetchone()
            if row is None:
                raise _rs().TaskStoreError(f"durable_run_not_found:{run_id}")
            return _rs()._row_to_durable_run(row)

    def get_latest_durable_run_observation(
        self, task_id: str
    ) -> "_rs().DurableRunObservation | None":
        """Return the bounded durable facts safe for RunReadModel.

        This is deliberately a read-only projection accessor.  The durable
        run remains owned by this TaskStore and the query does not reconcile,
        claim, heartbeat, or otherwise mutate the run.  Unlike
        ``_find_active_durable_run`` it also returns terminal/interrupted runs
        so a read model can explain the complete lifecycle after completion.
        Sensitive execution identity such as worktree, checkpoint DB,
        lease-owner, authority and planning fields are intentionally excluded.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT run_id, execution_id, current_role, role_attempt, "
                "accepted_checkpoint, heartbeat_at_ms, lease_expiry_ms, "
                "recovery_classification, interrupted_at, updated_at "
                "FROM durable_runs WHERE task_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if row is None:
                return None
            return _rs().DurableRunObservation(
                run_id=row["run_id"],
                execution_id=row["execution_id"],
                current_role=row["current_role"],
                role_attempt=int(row["role_attempt"]),
                accepted_checkpoint=row["accepted_checkpoint"],
                heartbeat_at_ms=int(row["heartbeat_at_ms"]),
                lease_expiry_ms=int(row["lease_expiry_ms"]),
                recovery_classification=row["recovery_classification"],
                interrupted_at=row["interrupted_at"],
                updated_at=row["updated_at"],
            )

    @_with_store_lock
    def _atomic_fenced_update(
        self,
        run_id: str,
        owner: str,
        epoch: int,
        mutation_sql: str,
        mutation_params: tuple,
        *,
        allow_not_found: bool = False,
    ) -> int:
        """Atomically validate owner/epoch at SQLite level and apply mutation.

        Uses BEGIN IMMEDIATE to obtain a RESERVED write lock on the SQLite
        database. This guarantees that no other TaskStore instance pointing
        to the SAME SQLite file can modify the durable_runs row between our
        validation read and our mutation write. Two distinct TaskStore
        instances opening the same file are serialized at the SQLite level.

        Returns the rowcount of the mutation UPDATE.
        """
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            row = cur.execute(
                "SELECT lease_owner, lease_epoch FROM durable_runs "
                "WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                cur.execute("ROLLBACK")
                if allow_not_found:
                    return 0
                raise _rs().TaskStoreError(f"durable_run_not_found:{run_id}")
            current_epoch = int(row["lease_epoch"])
            current_owner = row["lease_owner"]
            if current_epoch != epoch or current_owner != owner:
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(
                    f"lease_fenced:{run_id}:owner={owner}:epoch={epoch} "
                    f"current_owner={current_owner}:"
                    f"current_epoch={current_epoch}"
                )
            cur.execute(mutation_sql, mutation_params)
            rowcount = cur.rowcount
            cur.execute("COMMIT")
            return rowcount
        except _rs().TaskStoreError:
            raise
        except Exception as exc:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise _rs().TaskStoreError(
                f"atomic_durable_mutation_failed:{exc}"
            ) from exc

    def _validate_durable_lease(
        self, run_id: str, owner: str, epoch: int
    ) -> None:
        """Validate that the given owner/epoch is still the active lease.

        Raises _rs().TaskStoreError if the lease has been superseded (stale fencing).
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT lease_owner, lease_epoch FROM durable_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise _rs().TaskStoreError(f"durable_run_not_found:{run_id}")
            current_epoch = int(row["lease_epoch"])
            current_owner = row["lease_owner"]
            if current_epoch != epoch or current_owner != owner:
                raise _rs().TaskStoreError(
                    f"lease_fenced:{run_id}:owner={owner}:epoch={epoch} "
                    f"current_owner={current_owner}:current_epoch={current_epoch}"
                )

    def _heartbeat_durable_lease(
        self, run_id: str, owner: str, epoch: int,
        expiry_ms: int, *, renew_expired: bool = False,
    ) -> None:
        """Renew a live lease; ``renew_expired`` also renews one that only aged.

        ``renew_expired`` is for a holder whose machine slept past the expiry
        (#1321): it succeeds only while this owner and epoch still hold the run,
        i.e. nobody reconciled or took it over (reconciling clears the owner).
        """
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                now_ms = _rs()._utc_now_ms()
                row = cur.execute(
                    "SELECT lease_owner, lease_epoch, lease_expiry_ms FROM durable_runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(f"durable_run_not_found:{run_id}")
                if int(row["lease_epoch"]) != epoch or row["lease_owner"] != owner:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(
                        f"lease_fenced:{run_id}:owner={owner}:epoch={epoch} "
                        f"current_owner={row['lease_owner']}:"
                        f"current_epoch={row['lease_epoch']}"
                    )
                if int(row["lease_expiry_ms"] or 0) <= now_ms and not renew_expired:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(f"lease_expired:{run_id}:owner={owner}:epoch={epoch}")
                cur.execute(
                    "UPDATE durable_runs SET heartbeat_at_ms = ?, "
                    "lease_expiry_ms = ?, updated_at = ? WHERE run_id = ?",
                    (now_ms, now_ms + expiry_ms, _rs()._utc_now(), run_id),
                )
                cur.execute("COMMIT")
            except _rs().TaskStoreError:
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise _rs().TaskStoreError(
                    f"heartbeat_durable_lease_failed:{exc}"
                ) from exc

    def _release_durable_lease(
        self, run_id: str, owner: str, epoch: int
    ) -> None:
        """Release active ownership with fenced semantics.

        Requires run_id, owner, and epoch. Release succeeds only when the
        supplied owner+epoch still equals the current active lease. A stale
        release (after another worker has taken over) MUST NOT clear the
        new worker's owner, expiry, or epoch.
        """
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                row = cur.execute(
                    "SELECT lease_owner, lease_epoch FROM durable_runs "
                    "WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(f"durable_run_not_found:{run_id}")
                current_epoch = int(row["lease_epoch"])
                current_owner = row["lease_owner"]
                if current_epoch != epoch or current_owner != owner:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(
                        f"lease_fenced_release:{run_id}:"
                        f"owner={owner}:epoch={epoch} "
                        f"current_owner={current_owner}:"
                        f"current_epoch={current_epoch}"
                    )
                cur.execute(
                    "UPDATE durable_runs SET lease_owner = '', "
                    "lease_expiry_ms = 0, updated_at = ? "
                    "WHERE run_id = ? AND lease_owner = ? AND lease_epoch = ?",
                    (_rs()._utc_now(), run_id, owner, epoch),
                )
                if cur.rowcount == 0:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(
                        f"lease_release_failed:{run_id}:"
                        "lease_changed_during_release"
                    )
                cur.execute("COMMIT")
            except _rs().TaskStoreError:
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise _rs().TaskStoreError(
                    f"lease_release_error:{exc}"
                ) from exc

    def _set_repository_base_sha(
        self, run_id: str, base_sha: str,
        owner: str, epoch: int,
    ) -> None:
        """Persist repository_base_sha exactly once, fenced and immutable.

        The repository base SHA must be empty before this call; if already
        set, the mutation is rejected. This guarantees repository_base_sha
        remains immutable for the run's lifetime.
        """
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                row = cur.execute(
                    "SELECT lease_owner, lease_epoch, repository_base_sha "
                    "FROM durable_runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(f"durable_run_not_found:{run_id}")
                if int(row["lease_epoch"]) != epoch or row["lease_owner"] != owner:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(
                        f"lease_fenced:{run_id}:owner={owner}:epoch={epoch}"
                    )
                if row["repository_base_sha"] and row["repository_base_sha"] != "":
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(
                        f"repository_base_immutable:{run_id}:"
                        f"already_set={row['repository_base_sha']}"
                    )
                cur.execute(
                    "UPDATE durable_runs SET repository_base_sha = ?, "
                    "updated_at = ? WHERE run_id = ?",
                    (base_sha, _rs()._utc_now(), run_id),
                )
                cur.execute("COMMIT")
            except _rs().TaskStoreError:
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise _rs().TaskStoreError(
                    f"set_repository_base_failed:{exc}"
                ) from exc

    def native_quota_snapshot(self, run_id, owner, epoch):
        """Read frozen admission and current competing reservations under the lease."""
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._validate_durable_lease(run_id, owner, epoch)
                run = self._get_durable_run(run_id)
                if not self._conn.execute("SELECT 1 FROM sqlite_master WHERE name='platform_quota_admissions'").fetchone():
                    return None
                admission = self._conn.execute("SELECT * FROM platform_quota_admissions WHERE task_id=?", (run.task_id,)).fetchone()
                if admission is None:
                    return None
                own = self.active_quota_reservation(run.task_id)
                if own is None or own["account_ref"] != admission["account_ref"]:
                    raise _rs().TaskStoreError("native_quota_reservation_missing")
                rows = self._conn.execute("SELECT * FROM platform_budget_reservations WHERE account_ref=?", (own["account_ref"],)).fetchall()
                outstanding = []
                estimate = None
                for raw in rows:
                    row = dict(raw)
                    if row["task_id"] == run.task_id and row["state"] == "ACTIVE":
                        estimate = json.loads(row["estimate_json"])
                        continue
                    row["quota_windows"] = json.loads(row["quota_windows_json"])
                    fact = json.loads(row["settlement_json"])
                    row.update(actual_windows=fact.get("actual_windows", {}), actual_observations=fact.get("actual_observations", []))
                    outstanding.append(row)
                if not estimate:
                    raise _rs().TaskStoreError("native_quota_estimate_missing")
                return {"evidence": json.loads(admission["evidence_json"]), "need": estimate,
                        "outstanding": outstanding, "headroom": admission["safety_buffer"],
                        "account_ref": own["account_ref"], "reservation_id": run.task_id,
                        "attempt": str(run.role_attempt),
                        "usage_before": [r[0] for r in self._conn.execute(
                            "SELECT id FROM task_usage_observations WHERE task_id=?", (run.task_id,))],
                        "reservation_claim": dict(self._conn.execute(
                            "SELECT window_id,owner,epoch FROM platform_coordinator_claims WHERE task_id=?",
                            (run.task_id,)).fetchone())}
            finally:
                self._conn.execute("ROLLBACK")  # Read snapshot only; release its ownership fence.

    def interrupt_for_quota(self, run_id, task_id, owner, epoch, pause, *, recovering=False):
        """Atomically park verified work and settle its original reservation."""
        with self._lock:
            # Initialize the control view before BEGIN: schema initialization may commit.
            control = None
            if self._conn.execute("SELECT 1 FROM sqlite_master WHERE name='platform_quota_admissions'").fetchone():
                from .control_store import PlatformControlStore
                control = PlatformControlStore(self)
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                self._fenced_validate_lease(cur, run_id, owner, epoch)
                row = cur.execute("SELECT task_id,lease_expiry_ms FROM durable_runs WHERE run_id=?", (run_id,)).fetchone()
                if (row["task_id"] != task_id or (not recovering and row["lease_expiry_ms"] <= int(time.time()*1000))
                        or (recovering and row["lease_expiry_ms"] > int(time.time()*1000))):
                    raise _rs().TaskStoreError("quota_pause_lease_invalid")
                checkpoint = cur.execute("SELECT * FROM quota_partial_checkpoints WHERE checkpoint_id=?",
                                         (pause["checkpoint_id"],)).fetchone()
                if (checkpoint is None or checkpoint["run_id"] != run_id or checkpoint["request_epoch"] != epoch
                        or checkpoint["state"] != pause["state"] or pause["state"] not in {"PAUSED", "FAILED"}):
                    raise _rs().TaskStoreError("quota_pause_checkpoint_invalid")
                parked = pause["state"] == "PAUSED"
                task = self.get_task(task_id)
                encoded = json.dumps(pause, sort_keys=True)
                if task.status == "QUOTA_WAIT":
                    if task.failure_detail != encoded:
                        raise _rs().TaskStoreError("quota_pause_conflicting_retry")
                    cur.execute("COMMIT")
                    return
                reset = ""
                if parked:
                    from .native_quota import digest, workspace_manifest
                    from pathlib import Path
                    payload = json.loads(checkpoint["payload_json"])
                    proof = dict(payload)
                    artifact_digest = proof.pop("artifact_digest", None)
                    identity = Path(payload["workspace"]).stat()
                    if (artifact_digest != digest(proof)
                            or payload["workspace_identity"] != [identity.st_dev, identity.st_ino]
                            or payload["manifest"] != workspace_manifest(Path(payload["workspace"]))
                            or payload["resume_state"]["run_id"] != run_id
                            or payload["resume_state"]["epoch"] != epoch
                            or payload["resume_state"]["execution_id"] != task.execution_id
                            or payload["resume_state"]["checkpoint_id"] != pause["checkpoint_id"]
                            or any(payload[k] != pause[k] for k in ("provenance", "agent_acknowledged"))):
                        raise _rs().TaskStoreError("quota_pause_proof_changed")
                    verdict = payload.get("quota_wait")
                    if not verdict or verdict.get("decision") != "quota_wait":
                        raise _rs().TaskStoreError("quota_pause_wait_missing")
                    reset = verdict.get("until") or ""
                    claim = payload.get("reservation_claim")
                    if claim is None and self._conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='platform_budget_reservations'").fetchone():
                        if cur.execute("SELECT 1 FROM platform_budget_reservations WHERE task_id=? AND state='ACTIVE'",
                                       (task_id,)).fetchone():
                            raise _rs().TaskStoreError("quota_pause_claim_missing")
                    if claim is not None:
                        if control is None:
                            raise _rs().TaskStoreError("quota_pause_claim_missing")
                        current = cur.execute("SELECT * FROM platform_coordinator_claims WHERE task_id=?",
                                              (task_id,)).fetchone()
                        if (current is None or current["status"] != "ACTIVE"
                                or (not recovering and current["expires_at_ms"] <= int(time.time()*1000))
                                or any(current[k] != claim[k] for k in ("window_id", "owner", "epoch"))):
                            raise _rs().TaskStoreError("quota_pause_claim_fenced")
                        control._finalize_task_claim(window_id=claim["window_id"], task_id=task_id,
                            owner=claim["owner"], epoch=claim["epoch"], claim_status="FAILED",
                            count_completion=False, receipt_reason="native_quota_paused",
                            receipt_result="provider_exhaustion" if verdict.get("confirmed_exhaustion") else "quota_forecast_wait",
                            in_transaction=True, quota_usage_before=payload.get("usage_before", ()))
                        cur.execute("UPDATE platform_quota_admissions SET verdict_json=? WHERE task_id=?",
                                    (json.dumps(dict(verdict, checkpoint_id=pause["checkpoint_id"])), task_id))
                classification = "quota_paused" if parked else "quota_checkpoint_failed"
                cur.execute("UPDATE tasks SET status=?, failure_classification=?, failure_detail=?, failure_reset_at=?, updated_at=? WHERE id=?",
                            ("QUOTA_WAIT" if parked else "INTERRUPTED", classification, encoded, reset, _rs()._utc_now(), task_id))
                cur.execute("UPDATE durable_runs SET recovery_classification=? WHERE run_id=?",
                            ("quota_wait" if parked else "interrupted", run_id))
                cur.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    cur.execute("ROLLBACK")
                raise

    def recover_quota_pauses(self, *, now_ms):
        """Finish verified PAUSED journals left by a dead host; never dispatch work."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT dr.run_id,dr.task_id,dr.lease_owner,dr.lease_epoch,cp.checkpoint_id,cp.payload_json "
                "FROM durable_runs dr JOIN quota_partial_checkpoints cp ON cp.run_id=dr.run_id "
                "JOIN tasks t ON t.id=dr.task_id WHERE cp.state='PAUSED' "
                "AND cp.request_epoch=dr.lease_epoch AND dr.lease_expiry_ms<=? "
                "AND t.status IN ('RUNNING','PREPARING_WORKSPACE','INTERRUPTED','VALIDATING')",
                (now_ms,)).fetchall()
            recovered = []
            for row in rows:
                payload = json.loads(row["payload_json"])
                pause = {"state": "PAUSED", "checkpoint_id": row["checkpoint_id"],
                         "provenance": payload["provenance"], "agent_acknowledged": payload["agent_acknowledged"]}
                self.interrupt_for_quota(row["run_id"], row["task_id"], row["lease_owner"],
                                         row["lease_epoch"], pause, recovering=True)
                recovered.append({"run_id": row["run_id"], "task_id": row["task_id"],
                                  "recovery_classification": "quota_wait"})
            return tuple(recovered)

    def quota_live_signal(self, run_id, owner, epoch, attempt, account_ref, *,
                          source=None, sequence=None, signal=None, estimate=None):
        """Atomically fence, normalize and persist live accounting, never milestones."""
        from .quota_inflight import reduce_signal
        if not attempt or not account_ref:
            raise ValueError("live accounting identity required")
        if estimate is not None and estimate.get("account_ref", account_ref) != account_ref:
            raise ValueError("live estimate account mismatch")
        key = (run_id, epoch, str(attempt), account_ref)
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                self._fenced_validate_lease(cur, run_id, owner, epoch)
                lease = cur.execute("SELECT lease_expiry_ms FROM durable_runs WHERE run_id=?", (run_id,)).fetchone()
                if lease[0] <= int(time.time() * 1000):
                    raise _rs().TaskStoreError("quota_signal_lease_expired")
                row = cur.execute("SELECT payload_json FROM quota_live_signals WHERE run_id=? AND epoch=? AND attempt=? AND account_ref=?", key).fetchone()
                state = json.loads(row[0]) if row else {
                    "account_ref": account_ref, "estimate": estimate or {}, "sequences": {}, "sources": {},
                    "high_water": {}, "pressure": {}, "uncertain": False}
                if row and estimate is not None and state["estimate"] != estimate:
                    raise _rs().TaskStoreError("quota_signal_frozen_estimate_changed")
                accepted = False
                if source is not None:
                    state, accepted = reduce_signal(state, source, sequence, signal)
                cur.execute("INSERT OR REPLACE INTO quota_live_signals VALUES (?,?,?,?,?)",
                            (*key, json.dumps(state, sort_keys=True, allow_nan=False)))
                cur.execute("COMMIT")
                return dict(state, accepted=accepted)
            except BaseException:
                if self._conn.in_transaction:
                    cur.execute("ROLLBACK")
                raise

    def _quota_resume_payload(self, task_id):
        task = self.get_task(task_id)
        pause = json.loads(task.failure_detail)
        row = self._conn.execute(
            "SELECT cp.* FROM quota_partial_checkpoints cp JOIN durable_runs dr ON dr.run_id=cp.run_id "
            "WHERE dr.task_id=? AND cp.checkpoint_id=? AND cp.state IN ('PAUSED','RESUMING')",
            (task_id, pause["checkpoint_id"])).fetchone()
        if row is None:
            raise _rs().TaskStoreError("quota_resume_checkpoint_missing_or_ambiguous")
        value = json.loads(row["payload_json"])
        if (value["resume_state"]["run_id"] != row["run_id"]
                or value["resume_state"]["epoch"] != row["request_epoch"]
                or value["resume_state"]["checkpoint_id"] != row["checkpoint_id"]):
            raise _rs().TaskStoreError("quota_resume_checkpoint_identity_changed")
        return value

    def _verify_quota_resume(self, task_id):
        """Verify saved bytes without trusting native session persistence."""
        from pathlib import Path
        from .native_quota import digest, workspace_manifest
        try:
            task = self.get_task(task_id)
            value = self._quota_resume_payload(task_id)
            proof = dict(value)
            expected = proof.pop("artifact_digest")
            state = value["resume_state"]
            run = self._get_durable_run(state["run_id"])
            root = Path(value["workspace"])
            identity = root.stat()
            original = value.get("reservation_claim")
            if original and task.status == "QUOTA_WAIT":
                reservation = self._conn.execute("SELECT binding_ref,account_ref FROM platform_budget_reservations WHERE task_id=? AND claim_epoch=? AND window_id=?",
                    (task_id, original["epoch"], original["window_id"])).fetchone()
                if (reservation is None or reservation["binding_ref"] != task.binding_ref
                        or reservation["account_ref"] != state["account_ref"]):
                    raise ValueError("binding changed")
            if (task.orchestration_mode != "single" or task.executor_kind not in {"codex", "claude_code"}
                    or (task.status == "QUOTA_WAIT" and state["executor_kind"] != task.executor_kind)
                    or run.task_id != task_id or run.execution_id != task.execution_id
                    or str(root) != run.worktree_path or state["execution_id"] != task.execution_id
                    or expected != digest(proof)
                    or value["workspace_identity"] != [identity.st_dev, identity.st_ino]
                    or value["manifest"] != workspace_manifest(root)):
                raise ValueError("proof mismatch")
            return value
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise _rs().TaskStoreError("quota_resume_proof_changed") from exc

    def quota_checkpoint(self, run_id, checkpoint_id, owner, epoch, *, state=None, payload=None):
        """Fenced partial-work journal, separate from completed role milestones.

        REQUESTED is never resume evidence. SAVED requires a host-verified payload;
        the transport/controller must verify workspace and artifact proof first.
        Mutations and lease validation share one SQLite transaction.
        """
        transitions = {None: {"REQUESTED", "LIMIT_HIT"}, "REQUESTED": {"SAVED", "LIMIT_HIT", "FAILED"},
                       "SAVED": {"PAUSED", "LIMIT_HIT"}, "PAUSED": {"RESUMING"},
                       "RESUMING": {"RESUMED", "FAILED"}}
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                self._fenced_validate_lease(cur, run_id, owner, epoch)
                lease = cur.execute("SELECT lease_expiry_ms FROM durable_runs WHERE run_id=?", (run_id,)).fetchone()
                if lease[0] <= int(time.time() * 1000):
                    raise _rs().TaskStoreError("quota_checkpoint_lease_expired")
                row = cur.execute("SELECT * FROM quota_partial_checkpoints WHERE checkpoint_id=?",
                                  (checkpoint_id,)).fetchone()
                if row is not None and row["run_id"] != run_id:
                    raise _rs().TaskStoreError("quota_checkpoint_identity_mismatch")
                if state == "RESUMING" and self.get_task(self._get_durable_run(run_id).task_id).status == "QUOTA_WAIT":
                    raise _rs().TaskStoreError("quota_pause_requires_readmission")
                old = row["state"] if row else None
                if payload is not None and state != "SAVED":
                    raise _rs().TaskStoreError("quota_checkpoint_payload_immutable")
                encoded = json.dumps(payload, sort_keys=True) if payload is not None else None
                transitioned = False
                if state is not None:
                    if old == state:
                        if encoded is not None and encoded != row["payload_json"]:
                            raise _rs().TaskStoreError("quota_checkpoint_conflicting_retry")
                    elif state not in transitions.get(old, set()):
                        raise _rs().TaskStoreError("quota_checkpoint_invalid_transition")
                    elif old is None:
                        cur.execute("INSERT INTO quota_partial_checkpoints VALUES (?,?,?,?,?)",
                                    (checkpoint_id, run_id, epoch, state, encoded or '{}'))
                    else:
                        if state == "SAVED" and (not payload or any(not payload.get(k) for k in
                                ("workspace", "artifact_digest", "summary", "remaining_work", "resume_state"))):
                            raise _rs().TaskStoreError("quota_checkpoint_save_proof_missing")
                        cur.execute("UPDATE quota_partial_checkpoints SET state=?, payload_json=? WHERE checkpoint_id=?",
                                    (state, encoded or row["payload_json"], checkpoint_id))
                    transitioned = old != state
                result = cur.execute("SELECT * FROM quota_partial_checkpoints WHERE checkpoint_id=?",
                                     (checkpoint_id,)).fetchone()
                cur.execute("COMMIT")
                return dict(result, transitioned=transitioned) if result else None
            except BaseException:
                if self._conn.in_transaction:
                    cur.execute("ROLLBACK")
                raise

    def _accept_checkpoint(
        self,
        run_id: str,
        checkpoint_name: str,
        artifact_digest: str,
        role_attempt: int,
        owner: str,
        epoch: int,
    ) -> Any:
        """Accept a checkpoint (append-only, idempotent). Never overwrite a completed checkpoint.

        Idempotency: if the same checkpoint already exists in history with
        the same accepted state, return the existing record without inserting
        a duplicate. Backward checkpoints always fail. Forward progression
        always inserts a new record.

        The owner+epoch validation and the checkpoint mutation are performed
        atomically at the SQLite level using BEGIN IMMEDIATE, so two
        TaskStore instances on the same file cannot race.
        """
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                run_row = cur.execute(
                    "SELECT * FROM durable_runs WHERE run_id = ?", (run_id,),
                ).fetchone()
                if run_row is None:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(f"durable_run_not_found:{run_id}")
                if int(run_row["lease_epoch"]) != epoch or run_row["lease_owner"] != owner:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(
                        f"lease_fenced:{run_id}:owner={owner}:epoch={epoch} "
                        f"current_owner={run_row['lease_owner']}:"
                        f"current_epoch={run_row['lease_epoch']}"
                    )
                current_accepted = run_row["accepted_checkpoint"]
                current_rank = _rs()._CHECKPOINT_INDEX.get(current_accepted, -1)
                new_rank = _rs()._CHECKPOINT_INDEX.get(checkpoint_name, -1)
                if new_rank < 0:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(f"invalid_checkpoint_name:{checkpoint_name}")
                if current_accepted == "" and checkpoint_name != "PRE_PLANNER":
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(
                        f"checkpoint_first_must_be_pre_planner:"
                        f"run={run_id}:first_attempted={checkpoint_name}"
                    )
                if new_rank < current_rank:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(
                        f"checkpoint_sequence_regression:"
                        f"{current_accepted}->{checkpoint_name}"
                    )
                if new_rank > current_rank + 1 and current_rank >= 0:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(
                        f"checkpoint_sequence_jump:"
                        f"{current_accepted}->{checkpoint_name}"
                    )

                if new_rank == current_rank:
                    existing = cur.execute(
                        "SELECT * FROM durable_checkpoint_history "
                        "WHERE run_id = ? AND checkpoint_name = ? "
                        "ORDER BY seq DESC LIMIT 1",
                        (run_id, checkpoint_name),
                    ).fetchone()
                    if existing is not None:
                        stored_digest = existing["artifact_digest"]
                        stored_attempt = int(existing["role_attempt"])
                        if stored_digest != artifact_digest or stored_attempt != role_attempt:
                            cur.execute("ROLLBACK")
                            raise _rs().TaskStoreError(
                                f"conflicting_checkpoint_acceptance:"
                                f"run={run_id}:checkpoint={checkpoint_name}:"
                                f"stored_digest={stored_digest}:"
                                f"attempted_digest={artifact_digest}:"
                                f"stored_attempt={stored_attempt}:"
                                f"attempted_attempt={role_attempt}"
                            )
                        cur.execute("COMMIT")
                        return _rs().DurableCheckpoint(
                            checkpoint_id=existing["checkpoint_id"],
                            run_id=existing["run_id"],
                            checkpoint_name=existing["checkpoint_name"],
                            artifact_digest=existing["artifact_digest"],
                            role_attempt=stored_attempt,
                            created_at=existing["created_at"],
                        )

                cp_id = f"cp-{run_id}-{_rs()._short_uuid()}"
                cur.execute(
                    "INSERT INTO durable_checkpoint_history "
                    "(checkpoint_id, run_id, checkpoint_name, artifact_digest, "
                    "role_attempt, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (cp_id, run_id, checkpoint_name, artifact_digest, role_attempt, _rs()._utc_now()),
                )
                cur.execute(
                    "UPDATE durable_runs SET "
                    "accepted_checkpoint = ?, "
                    "current_role = ?, "
                    "updated_at = ? "
                    "WHERE run_id = ?",
                    (
                        checkpoint_name,
                        _rs()._checkpoint_to_role(checkpoint_name),
                        _rs()._utc_now(),
                        run_id,
                    ),
                )
                cur.execute("COMMIT")
                return _rs().DurableCheckpoint(
                    checkpoint_id=cp_id,
                    run_id=run_id,
                    checkpoint_name=checkpoint_name,
                    artifact_digest=artifact_digest,
                    role_attempt=role_attempt,
                    created_at=_rs()._utc_now(),
                )
            except _rs().TaskStoreError:
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise _rs().TaskStoreError(
                    f"accept_checkpoint_failed:{exc}"
                ) from exc

    def _get_durable_checkpoints(self, run_id: str) -> tuple[Any, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM durable_checkpoint_history "
                "WHERE run_id = ? ORDER BY seq ASC",
                (run_id,),
            ).fetchall()
            return tuple(
                _rs().DurableCheckpoint(
                    checkpoint_id=r["checkpoint_id"],
                    run_id=r["run_id"],
                    checkpoint_name=r["checkpoint_name"],
                    artifact_digest=r["artifact_digest"],
                    role_attempt=int(r["role_attempt"]),
                    created_at=r["created_at"],
                )
                for r in rows
            )

    def _set_planner_handoff_digest(
        self, run_id: str, digest: str, owner: str, epoch: int
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET planner_handoff_digest = ?, "
                "updated_at = ? WHERE run_id = ?",
                (digest, _rs()._utc_now(), run_id),
            )

    def _set_coder_product_diff_digest(
        self, run_id: str, digest: str, owner: str, epoch: int
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET coder_product_diff_digest = ?, "
                "updated_at = ? WHERE run_id = ?",
                (digest, _rs()._utc_now(), run_id),
            )

    def _set_reviewer_handoff_digest(
        self, run_id: str, digest: str, owner: str, epoch: int
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET reviewer_handoff_digest = ?, "
                "updated_at = ? WHERE run_id = ?",
                (digest, _rs()._utc_now(), run_id),
            )

    def _set_role_attempt(
        self, run_id: str, role: str, attempt: int,
        owner: str, epoch: int,
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET current_role = ?, role_attempt = ?, "
                "updated_at = ? WHERE run_id = ?",
                (role, attempt, _rs()._utc_now(), run_id),
            )

    def _set_recovery_classification(
        self, run_id: str, classification: str, owner: str, epoch: int
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET recovery_classification = ?, "
                "updated_at = ? WHERE run_id = ?",
                (classification, _rs()._utc_now(), run_id),
            )

    def _set_validation_result(
        self,
        run_id: str,
        *,
        command_id: str,
        exit_code: int,
        output_digest: str,
        owner: str,
        epoch: int,
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET "
                "validation_command_id = ?, validation_exit_code = ?, "
                "validation_output_digest = ?, updated_at = ? "
                "WHERE run_id = ?",
                (command_id, exit_code, output_digest, _rs()._utc_now(), run_id),
            )

    def _set_worktree_identity(
        self, run_id: str, worktree_path: str, worktree_head_sha: str,
        owner: str, epoch: int,
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET "
                "worktree_path = ?, worktree_head_sha = ?, "
                "worktree_prepared_at = ?, updated_at = ? "
                "WHERE run_id = ?",
                (worktree_path, worktree_head_sha, _rs()._utc_now(), _rs()._utc_now(), run_id),
            )

    def _set_authority_identity(
        self, run_id: str, execution_authority_sha: str,
        planning_sha: str, owner: str, epoch: int,
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET "
                "execution_authority_sha = ?, planning_sha = ?, "
                "updated_at = ? WHERE run_id = ?",
                (execution_authority_sha, planning_sha, _rs()._utc_now(), run_id),
            )

    def _set_partial_coder_diff_digest(
        self, run_id: str, digest: str, owner: str, epoch: int,
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET partial_coder_diff_digest = ?, "
                "updated_at = ? WHERE run_id = ?",
                (digest, _rs()._utc_now(), run_id),
            )

    def _set_checkpoint_db_path(
        self, run_id: str, checkpoint_db_path: str,
        owner: str, epoch: int,
    ) -> None:
        with self._lock:
            self._atomic_fenced_update(
                run_id, owner, epoch,
                "UPDATE durable_runs SET checkpoint_db_path = ?, "
                "updated_at = ? WHERE run_id = ?",
                (checkpoint_db_path, _rs()._utc_now(), run_id),
            )

    @_with_store_lock
    def _recover_durable_lease(
        self, run_id: str, lease_owner: str,
        *, expiry_ms: int = 300000,
        require_interrupted: bool = False,
    ) -> Any:
        """Atomically recover a durable lease with a strictly larger epoch.

        In ONE BEGIN IMMEDIATE transaction:
        - Verify the durable run exists
        - Verify task status is INTERRUPTED (or matches the required recovery state)
        - Re-check orchestration_mode == "sequential_team"
        - Re-check executor_kind == "opencode"
        - Re-check valid recovery classification
        - Re-check current epoch has not already advanced (same durable run)
        - Advance epoch exactly once
        - Transition _rs().Task INTERRUPTED -> RUNNING
        - Set new owner and expiry

        Two concurrent TaskStore connections cannot produce the same epoch;
        only the first BEGIN IMMEDIATE holder wins.
        """
        research_control = self._research_lease_control()
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            row = cur.execute(
                "SELECT dr.*, t.status as task_status, "
                "t.orchestration_mode, t.executor_kind, t.repository FROM durable_runs dr "
                "JOIN tasks t ON t.id = dr.task_id "
                "WHERE dr.run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(f"durable_run_not_found:{run_id}")
            if research_control is not None:
                research_control._require_research_worker_slot(row["task_id"], row["repository"])
            paused = cur.execute("SELECT checkpoint_id FROM quota_partial_checkpoints WHERE run_id=? AND state='PAUSED'", (run_id,)).fetchall()
            if row["recovery_classification"] == "quota_wait":
                raise _rs().TaskStoreError("quota_pause_requires_readmission")
            if paused:
                claim = cur.execute(
                    "SELECT c.* FROM platform_coordinator_claims c JOIN platform_budget_reservations r "
                    "ON r.task_id=c.task_id AND r.claim_epoch=c.epoch AND r.window_id=c.window_id "
                    "JOIN platform_autonomous_windows w ON w.id=c.window_id "
                    "JOIN platform_goal_task_links l ON l.task_id=c.task_id "
                    "JOIN platform_goals g ON g.id=l.goal_id AND g.revision=l.goal_revision AND g.window_id=w.id "
                    "WHERE w.status='ACTIVE' AND ((w.confirmation_mode='OWNER_WINDOW' AND w.expires_at='') "
                    "OR julianday(w.expires_at)>julianday('now')) AND g.status='RUNNING' "
                    "AND c.task_id=? AND c.owner=? AND c.status='ACTIVE' AND c.expires_at_ms>? AND r.state='ACTIVE' AND r.binding_ref=(SELECT binding_ref FROM tasks WHERE id=c.task_id)",
                    (row["task_id"], lease_owner, _rs()._utc_now_ms())).fetchone()
                if len(paused) != 1 or claim is None or row["task_status"] != "INTERRUPTED":
                    raise _rs().TaskStoreError("quota_pause_requires_readmission")
                self._verify_quota_resume(row["task_id"])
                cur.execute("UPDATE quota_partial_checkpoints SET state='RESUMING' WHERE checkpoint_id=? AND state='PAUSED'", (paused[0][0],))
                cur.execute("UPDATE durable_runs SET recovery_classification='normal' WHERE run_id=?", (run_id,))
            elif cur.execute("SELECT 1 FROM quota_partial_checkpoints WHERE run_id=? AND state='RESUMING'", (run_id,)).fetchone():
                raise _rs().TaskStoreError("quota_resume_dispatch_ambiguous")
            task_status = row["task_status"]
            if require_interrupted and task_status != "INTERRUPTED":
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(
                    f"durable_recover_wrong_task_status:{run_id}:"
                    f"expected=INTERRUPTED:actual={task_status}"
                )
            if row["orchestration_mode"] not in ("sequential_team", "single"):
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(
                    f"durable_recover_wrong_orchestration_mode:{run_id}:"
                    f"actual={row['orchestration_mode']}"
                )
            if row["executor_kind"] not in ("opencode", "deterministic_fixture", "codex", "claude_code"):
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(
                    f"durable_recover_wrong_executor_kind:{run_id}:"
                    f"actual={row['executor_kind']}"
                )
            recovery_class = row["recovery_classification"]
            allowed_recovery = ("orphan_stale_lease", "interrupted", "recovering")
            all_recovery = allowed_recovery + ("normal",)
            if require_interrupted:
                if recovery_class not in allowed_recovery:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(
                        f"durable_recover_invalid_recovery_classification:{run_id}:"
                        f"actual={recovery_class}"
                    )
            else:
                if recovery_class not in all_recovery:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(
                        f"durable_recover_invalid_recovery_classification:{run_id}:"
                        f"actual={recovery_class}"
                    )
            existing_epoch = int(row["lease_epoch"])
            new_epoch = existing_epoch + 1
            now_ms = _rs()._utc_now_ms()
            now = _rs()._utc_now()
            cur.execute(
                "UPDATE durable_runs SET "
                "lease_owner = ?, lease_epoch = ?, heartbeat_at_ms = ?, "
                "lease_expiry_ms = ?, updated_at = ? "
                "WHERE run_id = ? AND lease_epoch = ?",
                (lease_owner, new_epoch, now_ms, now_ms + expiry_ms, now, run_id, existing_epoch),
            )
            if cur.rowcount == 0:
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(
                    f"durable_recover_lease_changed:{run_id}:"
                    f"epoch={existing_epoch}"
                )
            if require_interrupted:
                cur.execute(
                    "UPDATE tasks SET status = 'RUNNING', updated_at = ? "
                    "WHERE id = ? AND status = 'INTERRUPTED'",
                    (now, row["task_id"]),
                )
                if cur.rowcount == 0:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(
                        f"durable_recover_task_not_interrupted:{row['task_id']}"
                    )
            cur.execute("COMMIT")
            row2 = cur.execute(
                "SELECT * FROM durable_runs WHERE run_id = ?", (run_id,),
            ).fetchone()
            return self._lease_handle_from_row(row2)
        except _rs().TaskStoreError:
            if self._conn.in_transaction:
                cur.execute("ROLLBACK")
            raise
        except Exception as exc:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise _rs().TaskStoreError(
                f"recover_durable_lease_failed:{exc}"
            ) from exc
    @staticmethod
    def _external_operation_key_exists(
        reader: sqlite3.Connection | sqlite3.Cursor, idempotency_key: str,
    ) -> bool:
        # Any existing state or digest blocks re-dispatch of this exact key.
        return reader.execute(
            "SELECT 1 FROM durable_external_operations WHERE idempotency_key = ? LIMIT 1",
            (idempotency_key,),
        ).fetchone() is not None

    def single_resume_quota_blocker(self, run: "_rs().DurableRunObservation") -> str:
        with self._lock:
            if run.recovery_classification == "quota_wait":
                return "QUOTA_RESUME_REQUIRES_READMISSION"
            for state, reason in (
                ("PAUSED", "QUOTA_RESUME_REQUIRES_READMISSION"),
                ("RESUMING", "QUOTA_RESUME_ALREADY_STARTED"),
            ):
                if self._conn.execute(
                    "SELECT 1 FROM quota_partial_checkpoints WHERE run_id = ? AND state = ? LIMIT 1",
                    (run.run_id, state),
                ).fetchone() is not None:
                    return reason
            return ""

    def has_single_dispatch_receipt(self, task_id: str, execution_id: str) -> bool:
        with self._lock:
            return self._external_operation_key_exists(
                self._conn, _rs()._single_dispatch_idempotency_key(task_id, execution_id),
            )

    def _external_operation_prevents_dispatch(
        self, idempotency_key: str, request_digest: str,
        run_id: str = "", owner: str = "", epoch: int = 0,
    ) -> bool:
        """Return True if dispatch should be prevented (operation already exists/succeeded).

        Validates run_id + owner + epoch under the same lock as the query.
        """
        with self._lock:
            if not idempotency_key:
                return False
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                if run_id:
                    run_row = cur.execute(
                        "SELECT lease_owner, lease_epoch FROM durable_runs WHERE run_id = ?",
                        (run_id,),
                    ).fetchone()
                    if run_row is None:
                        cur.execute("ROLLBACK")
                        return False
                    if (
                        int(run_row["lease_epoch"]) != epoch
                        or run_row["lease_owner"] != owner
                    ):
                        cur.execute("ROLLBACK")
                        return False
                recorded = self._external_operation_key_exists(cur, idempotency_key)
                cur.execute("COMMIT")
                return recorded
            except Exception:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                return False

    def _record_external_operation(
        self,
        *,
        operation_key: str,
        idempotency_key: str,
        request_digest: str,
        run_id: str = "",
        task_id: str = "",
        owner: str = "",
        epoch: int = 0,
        require_new: bool = False,
    ) -> Any:
        """Record an external operation BEFORE dispatch.

        Validates run_id + owner + epoch under the same lock as the INSERT.
        With ``require_new`` the caller must win the reservation: an existing
        identical row raises ``external_operation_already_recorded`` instead of
        being replayed, so only the inserting caller may dispatch.
        """
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                if run_id:
                    run_row = cur.execute(
                        "SELECT lease_owner, lease_epoch FROM durable_runs WHERE run_id = ?",
                        (run_id,),
                    ).fetchone()
                    if run_row is None:
                        cur.execute("ROLLBACK")
                        raise _rs().TaskStoreError(f"durable_run_not_found:{run_id}")
                    if (
                        int(run_row["lease_epoch"]) != epoch
                        or run_row["lease_owner"] != owner
                    ):
                        cur.execute("ROLLBACK")
                        raise _rs().TaskStoreError(
                            f"lease_fenced_external_op:{run_id}:"
                            f"owner={owner}:epoch={epoch} "
                            f"current_owner={run_row['lease_owner']}:"
                            f"current_epoch={run_row['lease_epoch']}"
                        )
                existing_rows = cur.execute(
                    "SELECT * FROM durable_external_operations "
                    "WHERE idempotency_key = ? "
                    "ORDER BY created_at ASC LIMIT 2",
                    (idempotency_key,),
                ).fetchall()
                if len(existing_rows) > 1:
                    # Historical duplicate rows: fail closed, touch nothing.
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(
                        f"external_operation_idempotency_ambiguous:{idempotency_key}"
                    )
                if existing_rows:
                    existing = dict(existing_rows[0])
                    mismatched = [
                        name for name, requested in (
                            ("request_digest", request_digest),
                            ("operation_key", operation_key),
                            ("run_id", run_id),
                            ("task_id", task_id),
                        )
                        if existing[name] != requested
                    ]
                    if mismatched:
                        cur.execute("ROLLBACK")
                        raise _rs().TaskStoreError(
                            f"external_operation_idempotency_conflict:"
                            f"{idempotency_key}:{','.join(mismatched)}"
                        )
                    if require_new:
                        cur.execute("ROLLBACK")
                        raise _rs().TaskStoreError(
                            f"external_operation_already_recorded:"
                            f"{idempotency_key}:{existing['state']}"
                        )
                    cur.execute("COMMIT")
                    return _rs()._row_to_external_operation(existing)
                now = _rs()._utc_now()
                op_id = f"op-{_rs()._short_uuid()}"
                cur.execute(
                    "INSERT INTO durable_external_operations "
                    "(operation_id, run_id, task_id, operation_key, idempotency_key, "
                    "request_digest, state, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)",
                    (op_id, run_id, task_id, operation_key, idempotency_key, request_digest, now, now),
                )
                cur.execute("COMMIT")
                row = cur.execute(
                    "SELECT * FROM durable_external_operations WHERE operation_id = ?",
                    (op_id,),
                ).fetchone()
                return _rs()._row_to_external_operation(dict(row))
            except _rs().TaskStoreError:
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise _rs().TaskStoreError(
                    f"record_external_operation_failed:{exc}"
                ) from exc

    def _reconcile_external_operation(
        self,
        *,
        operation_id: str,
        external_operation_id: str,
        result_state: str,
        run_id: str = "",
        owner: str = "",
        epoch: int = 0,
    ) -> Any:
        """Reconcile an external operation with the result of a dispatch.

        Validates run_id + owner + epoch under the same lock as the UPDATE.
        Only PENDING may transition; terminal rows are immutable.
        """
        if result_state not in ("success", "failure"):
            raise _rs().TaskStoreError(
                f"invalid_external_operation_result_state:{result_state}"
            )
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                if run_id:
                    run_row = cur.execute(
                        "SELECT lease_owner, lease_epoch FROM durable_runs WHERE run_id = ?",
                        (run_id,),
                    ).fetchone()
                    if run_row is None:
                        cur.execute("ROLLBACK")
                        raise _rs().TaskStoreError(f"durable_run_not_found:{run_id}")
                    if (
                        int(run_row["lease_epoch"]) != epoch
                        or run_row["lease_owner"] != owner
                    ):
                        cur.execute("ROLLBACK")
                        raise _rs().TaskStoreError(
                            f"lease_fenced_external_op_reconcile:{run_id}:"
                            f"owner={owner}:epoch={epoch} "
                            f"current_owner={run_row['lease_owner']}:"
                            f"current_epoch={run_row['lease_epoch']}"
                        )
                if run_id:
                    row = cur.execute(
                        "SELECT * FROM durable_external_operations WHERE operation_id = ? "
                        "AND run_id = ?",
                        (operation_id, run_id),
                    ).fetchone()
                else:
                    row = cur.execute(
                        "SELECT * FROM durable_external_operations WHERE operation_id = ?",
                        (operation_id,),
                    ).fetchone()
                if row is None:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(f"external_operation_not_found:{operation_id}")
                target_state = "SUCCESS" if result_state == "success" else "RECONCILED"
                if row["state"] != "PENDING":
                    # Terminal receipts are immutable: only an exact replay of
                    # the same result and provider ID is accepted, unchanged.
                    if (
                        row["state"] == target_state
                        and row["result_state"] == result_state
                        and row["external_operation_id"] == external_operation_id
                    ):
                        cur.execute("ROLLBACK")
                        return _rs()._row_to_external_operation(dict(row))
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(
                        f"external_operation_terminal_conflict:{operation_id}:"
                        f"state={row['state']}:result={row['result_state']} "
                        f"requested={result_state}"
                    )
                updated_count = cur.execute(
                    "UPDATE durable_external_operations SET "
                    "external_operation_id = ?, result_state = ?, "
                    "state = ?, updated_at = ? "
                    "WHERE operation_id = ? AND state = 'PENDING'",
                    (
                        external_operation_id, result_state, target_state,
                        _rs()._utc_now(), operation_id,
                    ),
                ).rowcount
                if updated_count != 1:
                    cur.execute("ROLLBACK")
                    raise _rs().TaskStoreError(
                        f"external_operation_terminal_conflict:{operation_id}"
                    )
                cur.execute("COMMIT")
                updated = cur.execute(
                    "SELECT * FROM durable_external_operations WHERE operation_id = ?",
                    (operation_id,),
                ).fetchone()
                return _rs()._row_to_external_operation(dict(updated))
            except _rs().TaskStoreError:
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise _rs().TaskStoreError(
                    f"reconcile_external_operation_failed:{exc}"
                ) from exc

    @_with_store_lock
    def _reconcile_expired_runs(
        self,
        *,
        now_ms: int,
        max_age_ms: int,
        live_owner: str = "",
        live_task_ids: Any = (),
    ) -> tuple[dict[str, Any], ...]:
        """Reconcile expired leases to INTERRUPTED and ownerless preparation to FAILED.

        For each candidate stale run, re-checks expiry/epoch/task_status
        inside a BEGIN IMMEDIATE transaction. Only interrupts if the run
        is STILL expired and STILL in the same observed stale epoch/state.

        If heartbeat renewed the lease: NO OP.
        If another worker already owns a newer epoch: NO OP.
        If another reconciler already handled it: NO OP.

        This guarantees exactly one interruption event per stale run, even
        when two reconcilers run concurrently.
        """
        runs = self._conn.execute(
            "SELECT dr.*, t.status as task_status FROM durable_runs dr "
            "JOIN tasks t ON t.id = dr.task_id "
            "WHERE ((dr.lease_expiry_ms > 0 "
            "AND dr.lease_expiry_ms < ?) OR "
            "(t.status = 'PREPARING_WORKSPACE' AND dr.lease_owner = '')) "
            "AND t.status IN ('PREPARING_WORKSPACE', 'RUNNING', "
            "'RUNNING_FIXTURE', 'VALIDATING') "
            "ORDER BY dr.created_at ASC",
            (now_ms,),
        ).fetchall()
        records: list[dict[str, Any]] = []
        live = frozenset(live_task_ids or ())
        for row in runs:
            run_id = row["run_id"]
            task_id = row["task_id"]
            task_status = row["task_status"]
            if live_owner and row["lease_owner"] == live_owner and task_id in live:
                # This process's own executor is still running it: an expiry here means the
                # machine slept past the lease, not that the run was orphaned (#1321). Its
                # heartbeat renews the lease on wake.
                continue
            if task_status in {"RUNNING", "VALIDATING"}:
                from .local_drafts import desktop_owns_recovery
                if desktop_owns_recovery(self, task_id):
                    continue
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                recheck = cur.execute(
                    "SELECT dr.lease_expiry_ms, dr.lease_epoch, dr.lease_owner, "
                    "dr.recovery_classification, t.status as task_status2 "
                    "FROM durable_runs dr "
                    "JOIN tasks t ON t.id = dr.task_id "
                    "WHERE dr.run_id = ?",
                    (run_id,),
                ).fetchone()
                if recheck is None:
                    cur.execute("ROLLBACK")
                    continue
                current_expiry = int(recheck["lease_expiry_ms"])
                orphaned = (
                    recheck["task_status2"] == "PREPARING_WORKSPACE"
                    and not recheck["lease_owner"]
                )
                if (int(recheck["lease_epoch"]) != int(row["lease_epoch"])
                        or recheck["lease_owner"] != row["lease_owner"]):
                    cur.execute("ROLLBACK")
                    continue
                if not orphaned and current_expiry >= now_ms:
                    cur.execute("ROLLBACK")
                    continue
                current_status = recheck["task_status2"]
                if current_status not in (
                    "PREPARING_WORKSPACE", "RUNNING",
                    "RUNNING_FIXTURE", "VALIDATING",
                ):
                    cur.execute("ROLLBACK")
                    continue
                try:
                    pre_dispatch = (not orphaned and current_status == "PREPARING_WORKSPACE"
                                    and _rs().pre_dispatch_interruption(cur.connection, self.get_task(task_id),
                                                                  now_ms=now_ms))
                except _rs().TaskStoreError:
                    pre_dispatch = False  # unreadable: the INTERRUPTED path below, as before
                if pre_dispatch:
                    # A host restart stopped preparation before anything was dispatched
                    # (2026-11-17): resume has no reconstruction path for such a run, so it
                    # is closed as a host fault that the goal's retry path replaces.
                    fenced = cur.execute(
                        "UPDATE durable_runs SET recovery_classification = 'orphan_stale_lease', "
                        "lease_owner = '', interrupted_at = ?, updated_at = ? "
                        "WHERE run_id = ? AND lease_owner = ? AND lease_epoch = ? AND lease_expiry_ms < ? "
                        "AND recovery_classification IN ('normal', 'orphan_stale_lease')",
                        (_rs()._utc_now(), _rs()._utc_now(), run_id, row["lease_owner"], int(row["lease_epoch"]),
                         now_ms)).rowcount
                    closed = fenced and cur.execute(
                        "UPDATE tasks SET status = 'FAILED', failure_classification = ?, failure_detail = ?, "
                        "failure_at = ?, updated_at = ? WHERE id = ? AND status = 'PREPARING_WORKSPACE'",
                        (_rs().ORPHANED_PREPARATION, _rs().ORPHANED_PREPARATION, _rs()._utc_now(), _rs()._utc_now(),
                         task_id)).rowcount
                    if not closed:
                        cur.execute("ROLLBACK")
                        continue
                    cur.execute(
                        "INSERT INTO task_events "
                        "(id, task_id, type, timestamp, title, description, raw_log, metadata) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (f"event-{task_id}-{_rs()._short_uuid()}", task_id, "EXECUTOR_FINISHED",
                         _rs()._utc_now(), "Orphaned preparation failed",
                         "lease expired before anything was dispatched", "",
                         _rs().json_dumps_stable({"run_id": run_id, "failure_classification": _rs().ORPHANED_PREPARATION,
                                            "previous_status": task_status,
                                            "lease_owner": row["lease_owner"],
                                            "lease_epoch": int(row["lease_epoch"])})),
                    )
                    cur.execute("COMMIT")
                    records.append({"run_id": run_id, "task_id": task_id,
                                    "previous_status": task_status,
                                    "recovery_classification": _rs().ORPHANED_PREPARATION})
                    continue
                if orphaned:
                    cur.execute(
                        "UPDATE tasks SET status = 'FAILED', "
                        "failure_classification = 'orphaned_preparation', "
                        "failure_detail = 'orphaned_preparation', updated_at = ? WHERE id = ?",
                        (_rs()._utc_now(), task_id),
                    )
                    cur.execute(
                        "INSERT INTO task_events "
                        "(id, task_id, type, timestamp, title, description, raw_log, metadata) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (f"event-{task_id}-{_rs()._short_uuid()}", task_id, "EXECUTOR_FINISHED",
                         _rs()._utc_now(), "Orphaned preparation failed", "orphaned_preparation",
                         "", _rs().json_dumps_stable({"run_id": run_id})),
                    )
                    cur.execute("COMMIT")
                    records.append({"run_id": run_id, "task_id": task_id,
                                    "previous_status": task_status,
                                    "recovery_classification": "orphaned_preparation"})
                    continue
                cur.execute(
                    "UPDATE durable_runs SET "
                    "recovery_classification = 'orphan_stale_lease', "
                    "lease_owner = '', "
                    "interrupted_at = ?, updated_at = ? "
                    "WHERE run_id = ? "
                    "AND lease_expiry_ms < ? "
                    "AND recovery_classification IN ('normal', 'orphan_stale_lease')",
                    (_rs()._utc_now(), _rs()._utc_now(), run_id, now_ms),
                )
                if cur.rowcount == 0:
                    cur.execute("ROLLBACK")
                    continue
                cur.execute(
                    "UPDATE tasks SET status = 'INTERRUPTED', "
                    "updated_at = ? "
                    "WHERE id = ? AND status IN (?, ?, ?, ?)",
                    (_rs()._utc_now(), task_id,
                     "PREPARING_WORKSPACE", "RUNNING",
                     "RUNNING_FIXTURE", "VALIDATING"),
                )
                if cur.rowcount == 0:
                    cur.execute("ROLLBACK")
                    continue
                cur.execute(
                    "INSERT INTO task_events "
                    "(id, task_id, type, timestamp, title, description, raw_log, metadata) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        f"event-{task_id}-{_rs()._short_uuid()}",
                        task_id, "EXECUTOR_FINISHED",
                        _rs()._utc_now(), "Durable run interrupted",
                        "lease expired, reconciled to INTERRUPTED",
                        "",
                        _rs().json_dumps_stable({
                            "run_id": run_id,
                            "recovery_classification": "orphan_stale_lease",
                            "previous_status": task_status,
                        }),
                    ),
                )
                cur.execute("COMMIT")
                records.append({
                    "run_id": run_id,
                    "task_id": task_id,
                    "previous_status": task_status,
                    "recovery_classification": "orphan_stale_lease",
                })
            except Exception:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                continue
        return tuple(records)

    def _lease_handle_from_row(self, row: sqlite3.Row) -> Any:
        cols = set(row.keys())
        return _rs().LeaseHandle(
            run_id=row["run_id"],
            task_id=row["task_id"],
            execution_id=row["execution_id"],
            owner=row["lease_owner"],
            epoch=int(row["lease_epoch"]),
            expiry_ms=int(row["lease_expiry_ms"]),
            worktree_path=row["worktree_path"],
            repository_base_sha=row["repository_base_sha"],
            checkpoint_db_path=row["checkpoint_db_path"] if "checkpoint_db_path" in cols else "",
        )

    # ------------------------------------------------------------------
    # Fenced durable-path _rs().Task/business mutations
    # ------------------------------------------------------------------

    @_with_store_lock
    def _fenced_transition_to(
        self,
        run_id: str,
        task_id: str,
        status: str,
        owner: str,
        epoch: int,
    ) -> _rs().Task:
        """SQLite-atomic: validate lease owner+epoch AND perform status transition
        under ONE BEGIN IMMEDIATE transaction. No TOCTOU window across processes."""
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._fenced_validate_lease(cur, run_id, owner, epoch)
            if status not in _rs().TASK_STATUS_ORDER:
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(f"invalid_status:{status}")
            current_row = cur.execute(
                "SELECT status FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            if current_row is None:
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(f"task_not_found:{task_id}")
            current_status = current_row["status"]
            if current_status == status:
                cur.execute("COMMIT")
                return self.get_task(task_id)
            allowed = _rs().TRANSITION_RULES.get(current_status, ())
            if status not in allowed:
                cur.execute("ROLLBACK")
                raise _rs().InvalidTransitionError(
                    f"invalid_transition:{current_status}->{status} allowed={allowed}"
                )
            if current_status in _rs().TERMINAL_STATUSES:
                cur.execute("ROLLBACK")
                raise _rs().InvalidTransitionError(f"terminal_status:{current_status}")
            cur.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                (status, _rs()._utc_now(), task_id),
            )
            cur.execute("COMMIT")
            return self.get_task(task_id)
        except (_rs().TaskStoreError, _rs().InvalidTransitionError):
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise _rs().TaskStoreError(
                f"fenced_transition_to_failed:{exc}"
            ) from exc

    @_with_store_lock
    def _fenced_set_changed_files(
        self,
        run_id: str,
        task_id: str,
        files: _rs().Sequence[Mapping[str, Any]],
        owner: str,
        epoch: int,
    ) -> _rs().Task:
        """SQLite-atomic fenced set_changed_files."""
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._fenced_validate_lease(cur, run_id, owner, epoch)
            cur.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone()
            cur.execute("DELETE FROM task_changed_files WHERE task_id = ?", (task_id,))
            for f in files:
                cur.execute(
                    "INSERT INTO task_changed_files "
                    "(task_id, path, status, additions, deletions, diff_digest) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        task_id,
                        str(f.get("path", "")),
                        str(f.get("status", "modified")),
                        int(f.get("additions", 0)),
                        int(f.get("deletions", 0)),
                        str(f.get("diff_digest", "")),
                    ),
                )
            cur.execute(
                "UPDATE tasks SET updated_at = ? WHERE id = ?",
                (_rs()._utc_now(), task_id),
            )
            cur.execute("COMMIT")
            return self.get_task(task_id)
        except _rs().TaskStoreError:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise _rs().TaskStoreError(
                f"fenced_set_changed_files_failed:{exc}"
            ) from exc

    @_with_store_lock
    def _fenced_add_event(
        self,
        run_id: str,
        task_id: str,
        *,
        event_type: str,
        title: str,
        description: str = "",
        raw_log: str = "",
        metadata: Mapping[str, Any] | None = None,
        owner: str,
        epoch: int,
    ) -> _rs().TaskEvent:
        """SQLite-atomic fenced add_event."""
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._fenced_validate_lease(cur, run_id, owner, epoch)
            cur.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone()
            event = self._insert_task_event(
                cur, task_id=task_id, event_type=event_type, title=title,
                description=description, raw_log=raw_log, metadata=metadata,
            )
            cur.execute(
                "UPDATE tasks SET updated_at = ? WHERE id = ?",
                (event.timestamp, task_id),
            )
            cur.execute("COMMIT")
            return event
        except _rs().TaskStoreError:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise _rs().TaskStoreError(
                f"fenced_add_event_failed:{exc}"
            ) from exc

    @_with_store_lock
    def _fenced_add_evidence(
        self,
        run_id: str,
        task_id: str,
        *,
        category: str,
        label: str,
        value: str,
        status: str,
        detail: str = "",
        raw_json_digest: str = "",
        owner: str,
        epoch: int,
    ) -> _rs().Task:
        """SQLite-atomic fenced add_evidence."""
        if category in _rs()._DELIVERY_RESERVED:
            raise _rs().TaskStoreError("reserved_delivery_evidence")
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._fenced_validate_lease(cur, run_id, owner, epoch)
            cur.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone()
            ev_id = f"ev-{task_id}-{_rs()._short_uuid()}"
            cur.execute(
                "INSERT INTO task_evidence "
                "(id, task_id, category, label, value, status, detail, raw_json_digest) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ev_id, task_id, category, label, value, status, detail, raw_json_digest),
            )
            cur.execute(
                "UPDATE tasks SET updated_at = ? WHERE id = ?",
                (_rs()._utc_now(), task_id),
            )
            cur.execute("COMMIT")
            return self.get_task(task_id)
        except _rs().TaskStoreError:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise _rs().TaskStoreError(
                f"fenced_add_evidence_failed:{exc}"
            ) from exc

    def _fenced_append_usage_observation(
        self,
        run_id: str,
        task_id: str,
        *,
        observation_id: str,
        execution_id: str,
        role: str,
        model_id: str,
        provider_id: str,
        source_kind: str,
        source_id: str,
        status: str,
        input_units: int | None = None,
        output_units: int | None = None,
        reasoning_units: int | None = None,
        cache_read_units: int | None = None,
        cache_write_units: int | None = None,
        cost_micro_units: int | None = None,
        owner: str,
        epoch: int,
    ) -> _rs().UsageObservation:
        """Atomically fence and append one sanitized usage observation."""

        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                self._fenced_validate_lease(cur, run_id, owner, epoch)
                bound = cur.execute(
                    "SELECT task_id FROM durable_runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if bound is None or bound["task_id"] != task_id:
                    raise _rs().TaskStoreError("fenced_usage_task_mismatch")
                result = self.append_usage_observation(
                    task_id,
                    observation_id=observation_id,
                    execution_id=execution_id,
                    role=role,
                    model_id=model_id,
                    provider_id=provider_id,
                    source_kind=source_kind,
                    source_id=source_id,
                    status=status,
                    input_units=input_units,
                    output_units=output_units,
                    reasoning_units=reasoning_units,
                    cache_read_units=cache_read_units,
                    cache_write_units=cache_write_units,
                    cost_micro_units=cost_micro_units,
                )
                cur.execute("COMMIT")
                return result
            except _rs().TaskStoreError:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise _rs().TaskStoreError(
                    f"fenced_append_usage_failed:{type(exc).__name__}"
                ) from exc

    def _fenced_active_usage_reservation(
        self,
        run_id: str,
        task_id: str,
        *,
        owner: str,
        epoch: int,
    ) -> dict[str, int]:
        """Read a reservation only while the durable owner/epoch is current."""

        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN")
                self._fenced_validate_lease(cur, run_id, owner, epoch)
                bound = cur.execute(
                    "SELECT task_id FROM durable_runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if bound is None or bound["task_id"] != task_id:
                    raise _rs().TaskStoreError("fenced_usage_task_mismatch")
                result = self.active_usage_reservation(task_id)
                cur.execute("COMMIT")
                return result
            except _rs().TaskStoreError:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise _rs().TaskStoreError(
                    f"fenced_usage_reservation_failed:{type(exc).__name__}"
                ) from exc

    def _fenced_active_usage_budget_snapshot(
        self,
        run_id: str,
        task_id: str,
        *,
        owner: str,
        epoch: int,
    ) -> dict[str, int]:
        """Read cumulative budget truth only for the current durable lease."""

        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN")
                self._fenced_validate_lease(cur, run_id, owner, epoch)
                bound = cur.execute(
                    "SELECT task_id FROM durable_runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if bound is None or bound["task_id"] != task_id:
                    raise _rs().TaskStoreError("fenced_usage_task_mismatch")
                result = self.active_usage_budget_snapshot(task_id)
                cur.execute("COMMIT")
                return result
            except _rs().TaskStoreError:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            except Exception as exc:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise _rs().TaskStoreError(
                    f"fenced_usage_snapshot_failed:{type(exc).__name__}"
                ) from exc

    @_with_store_lock
    def _fenced_classify_failure(
        self,
        run_id: str,
        task_id: str,
        *,
        classification: str,
        detail: str = "",
        failure_reset_at: str = "",
        dispatch_phase: str = "",
        owner: str,
        epoch: int,
    ) -> _rs().Task:
        """SQLite-atomic fenced classify_failure."""
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._fenced_validate_lease(cur, run_id, owner, epoch)
            task_row = cur.execute(
                "SELECT status FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            if task_row is None:
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(f"task_not_found:{task_id}")
            if task_row["status"] in _rs().TERMINAL_STATUSES:
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(f"terminal_status:{task_row['status']}")
            target = "BLOCKED" if classification == "blocked" else "FAILED"
            cur.execute(
                "UPDATE tasks SET failure_classification = ?, failure_detail = ?, "
                "failure_reset_at = ?, failure_at = ?, status = ?, updated_at = ? WHERE id = ?",
                (classification, detail, failure_reset_at[:128], _rs()._utc_now(), target, _rs()._utc_now(), task_id),
            )
            now = _rs()._utc_now()
            event_id = f"event-{task_id}-{_rs()._short_uuid()}"
            event_meta: dict[str, Any] = {"failure_classification": classification, "detail": detail}
            if dispatch_phase in {"pre_prompt", "post_prompt"}:
                event_meta["dispatch_phase"] = dispatch_phase
            cur.execute(
                "INSERT INTO task_events "
                "(id, task_id, type, timestamp, title, description, raw_log, metadata) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    event_id, task_id, "EXECUTOR_FINISHED", now,
                    "Executor failed",
                    f"failure_classification={classification}",
                    "",
                    _rs().json_dumps_stable(event_meta),
                ),
            )
            cur.execute("COMMIT")
            return self.get_task(task_id)
        except _rs().TaskStoreError:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise _rs().TaskStoreError(
                f"fenced_classify_failure_failed:{exc}"
            ) from exc

    @_with_store_lock
    def _fenced_set_task_validation(
        self,
        run_id: str,
        task_id: str,
        *,
        command_id: str,
        exit_code: int,
        output_digest: str,
        owner: str,
        epoch: int,
    ) -> _rs().Task:
        """SQLite-atomic fenced set_task_validation."""
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._fenced_validate_lease(cur, run_id, owner, epoch)
            cur.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone()
            cur.execute(
                "UPDATE tasks SET validation_command_id = ?, "
                "validation_exit_code = ?, validation_output_digest = ?, "
                "updated_at = ? WHERE id = ?",
                (command_id, exit_code, output_digest, _rs()._utc_now(), task_id),
            )
            cur.execute("COMMIT")
            return self.get_task(task_id)
        except _rs().TaskStoreError:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise _rs().TaskStoreError(
                f"fenced_set_task_validation_failed:{exc}"
            ) from exc

    @_with_store_lock
    def _fenced_terminalize(
        self,
        run_id: str,
        task_id: str,
        *,
        terminal_status: str,
        validation_command_id: str,
        validation_exit_code: int,
        validation_output_digest: str,
        failure_classification: str,
        failure_detail: str,
        failure_reset_at: str = "",
        owner: str,
        epoch: int,
    ) -> _rs().Task:
        """SQLite-atomic fenced terminal publication."""
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            self._fenced_validate_lease(cur, run_id, owner, epoch)
            task_row = cur.execute(
                "SELECT status FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            if task_row is None:
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(f"task_not_found:{task_id}")
            if task_row["status"] in _rs().TERMINAL_STATUSES:
                cur.execute("COMMIT")
                return self.get_task(task_id)
            if terminal_status not in _rs().TERMINAL_STATUSES:
                cur.execute("ROLLBACK")
                raise _rs().TaskStoreError(f"invalid_terminal_status:{terminal_status}")
            cur.execute(
                "UPDATE tasks SET "
                "validation_command_id = ?, validation_exit_code = ?, "
                "validation_output_digest = ?, failure_classification = ?, "
                "failure_detail = ?, failure_reset_at = ?, failure_at = ?, status = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    validation_command_id, validation_exit_code,
                    validation_output_digest, failure_classification,
                    failure_detail, failure_reset_at[:128], _rs()._utc_now(), terminal_status, _rs()._utc_now(), task_id,
                ),
            )
            cur.execute("COMMIT")
            return self.get_task(task_id)
        except _rs().TaskStoreError:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                cur.execute("ROLLBACK")
            except Exception:
                pass
            raise _rs().TaskStoreError(
                f"fenced_terminalize_failed:{exc}"
            ) from exc

    @staticmethod
    def _fenced_validate_lease(
        cur: Any, run_id: str, owner: str, epoch: int
    ) -> sqlite3.Row:
        """Validate owner+epoch under the caller's BEGIN IMMEDIATE transaction.

        Must be called AFTER BEGIN IMMEDIATE and BEFORE any mutation.
        Raises _rs().TaskStoreError on mismatch (caller must ROLLBACK).
        """
        row = cur.execute(
            "SELECT lease_owner, lease_epoch, task_id, execution_id, current_role, role_attempt, "
            "accepted_checkpoint FROM durable_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise _rs().TaskStoreError(f"durable_run_not_found:{run_id}")
        if int(row["lease_epoch"]) != epoch or row["lease_owner"] != owner:
            raise _rs().TaskStoreError(
                f"lease_fenced:{run_id}:owner={owner}:epoch={epoch} "
                f"current_owner={row['lease_owner']}:"
                f"current_epoch={row['lease_epoch']}"
            )
        return row
