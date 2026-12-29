"""Resume orchestration mixin for DurableExecutionService (R-A2 split of #1575)."""

from __future__ import annotations

import json
import logging
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from .artifact_handoff import bind_consumer_input, load_input_binding, model_review_input, prepared_original_base, validation_only_input
from .functional_validation import CONTRACT_CATEGORY, FUNCTIONAL_COMMAND_ID, accepted_checkpoint_proof, frozen_base, run_task_validation
from .model_availability import OWNER_WINDOW_POOL_MISROUTE
from .repository_workspace import RepositoryWorkspaceError, opencode_repository_directory, resolve_repository_workspace
from .run_store import InvalidTransitionError, TaskStore, TaskStoreError, _row_to_durable_run
from .task_execution import TaskExecutionError
from .task_runtime import ExecutorRuntimeError


def _de() -> Any:
    from . import durable_execution as de

    return de


class DurableResumeMixin:
    """Checkpoint-verified resume paths for sequential-team and single durable runs."""

    def resume_sequential_team(
        self,
        task_id: str,
        *,
        workspace_root: str = "",
        lease_owner: str = "local",
        repository_base_sha: str = "",
        execution_authority_sha: str | None = None,
        planning_sha: str | None = None,
        checkpointer: Any | None = None,
    ) -> TaskExecutionOutcome:
        """Resume a durable sequential-team run from the last accepted checkpoint.

        Validates ALL identity invariants fail-closed. None/empty/whitespace
        authority or planning SHA fail before any recovery claim or epoch
        increment.
        """
        from .task_execution import TaskExecutionOutcome

        from .unknown_claim_isolation import refuse_held
        refuse_held(self.store, task_id)
        auth_sha, plan_sha = self._assert_trusted_identity_for_resume(
            execution_authority_sha=execution_authority_sha,
            planning_sha=planning_sha,
        )
        if repository_base_sha:
            repo_sha = repository_base_sha
        else:
            repo_sha = ""

        completed = self.store.get_task(task_id)
        if model_review_input(completed) and completed.status == "READY_FOR_REVIEW":
            row = self.store._conn.execute(
                "SELECT run_id FROM durable_runs WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if row is None:
                raise _de().DurableResumeError(f"no_durable_run:{task_id}")
            completed_run = self.store._get_durable_run(row["run_id"])
            if (completed_run.execution_authority_sha != auth_sha or completed_run.planning_sha != plan_sha):
                raise _de().DurableResumeError("model_review_authority_mismatch")
            return self._functional_checkpoint_outcome(task_id, completed_run)

        run = self.store._find_active_durable_run(task_id)
        if run is None:
            raise _de().DurableResumeError(f"no_active_durable_run:{task_id}")

        run_obj = self.store._get_durable_run(run["run_id"])

        stored_task = self.store.get_task(task_id)

        if stored_task.executor_kind in {"opencode", "codex", "claude_code"}:
            try:
                _de().resolve_repository_workspace(stored_task.repository)
            except RepositoryWorkspaceError as exc:
                raise _de().DurableResumeError(
                    str(exc)
                )

        now_ms = _de()._utc_now_ms()
        lease_expiry_ms = int(getattr(run_obj, "lease_expiry_ms", 0) or 0)
        existing_owner = getattr(run_obj, "lease_owner", "") or ""
        existing_epoch = int(getattr(run_obj, "lease_epoch", 0) or 0)

        if stored_task.status in ("READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE"):
            if self._has_functional_contract(task_id):
                return self._functional_checkpoint_outcome(task_id, run_obj)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run_obj.execution_id,
                success=True,
                validation_command_id=run_obj.validation_command_id or "git_diff_check",
                validation_exit_code=run_obj.validation_exit_code or 0,
            )

        if stored_task.orchestration_mode != "sequential_team":
            raise _de().DurableResumeError(
                f"invalid_orchestration_mode:{stored_task.orchestration_mode}"
            )
        if stored_task.executor_kind != "opencode" and not model_review_input(stored_task):
            raise _de().DurableResumeError(
                f"invalid_executor_kind:{stored_task.executor_kind}"
            )

        if auth_sha and run_obj.execution_authority_sha != auth_sha:
            raise _de().DurableResumeError(
                f"authority_sha_mismatch:{run_obj.execution_authority_sha}!={auth_sha}"
            )
        if plan_sha and run_obj.planning_sha != plan_sha:
            raise _de().DurableResumeError(
                f"planning_sha_mismatch:{run_obj.planning_sha}!={plan_sha}"
            )
        if repo_sha and run_obj.repository_base_sha != repo_sha:
            raise _de().DurableResumeError(
                f"base_sha_mismatch:{run_obj.repository_base_sha}!={repo_sha}"
            )

        live_statuses = frozenset({
            "PREPARING_WORKSPACE", "RUNNING", "RUNNING_FIXTURE", "VALIDATING",
        })
        if (
            stored_task.status in live_statuses
            and lease_expiry_ms > now_ms
            and existing_owner
            and existing_epoch > 0
        ):
            raise _de().DurableResumeError(
                f"durable_run_lease_live:{task_id}:"
                f"status={stored_task.status}:epoch={existing_epoch}:"
                f"owner={existing_owner}"
            )

        recovery_class = getattr(run_obj, "recovery_classification", "") or ""
        if stored_task.status != "INTERRUPTED":
            if stored_task.status not in ("BLOCKED", "FAILED", "CANCELLED"):
                raise _de().DurableResumeError(
                    f"invalid_resume_status:{stored_task.status}"
                )

        if stored_task.status == "INTERRUPTED":
            if recovery_class not in ("orphan_stale_lease", "interrupted", "recovering"):
                raise _de().DurableResumeError(
                    f"invalid_recovery_classification:{recovery_class}"
                )

        wt_path = run_obj.worktree_path
        if not wt_path:
            wt_path = workspace_root
        if workspace_root and run_obj.worktree_path != workspace_root:
            raise _de().DurableResumeError(
                f"workspace_mismatch:{run_obj.worktree_path}!={workspace_root}"
            )

        if not Path(wt_path).exists():
            raise _de().DurableResumeError(f"worktree_not_found:{wt_path}")

        actual_head = self._git_rev_parse_head(wt_path)
        stored_base = self._resume_base_head(stored_task, run_obj)
        if stored_base and actual_head != stored_base:
            raise _de().DurableResumeError(
                f"repository_base_head_mismatch:{stored_base}!={actual_head}"
            )
        stored_wt_head = getattr(run_obj, "worktree_head_sha", "") or ""
        if stored_wt_head and actual_head != stored_wt_head:
            raise _de().DurableResumeError(
                f"worktree_head_mismatch:{stored_wt_head}!={actual_head}"
            )

        accepted_cp = getattr(run_obj, "accepted_checkpoint", "") or ""
        if accepted_cp == "" and not model_review_input(stored_task):
            raise _de().DurableResumeError(
                f"pre_pre_planner_no_reconstruction_path:{task_id}:"
                f"accepted_checkpoint_empty_fail_closed"
            )

        resume_owner = lease_owner or existing_owner or "task-api-resume"
        require_interrupted = stored_task.status == "INTERRUPTED"
        lease = self.store._recover_durable_lease(
            run_obj.run_id, resume_owner,
            expiry_ms=self.expiry_ms,
            require_interrupted=require_interrupted,
        )
        _hb = _de()._HeartbeatContext(
            store=self.store,
            run_id=lease.run_id,
            owner=lease.owner,
            epoch=lease.epoch,
            expiry_ms=self.expiry_ms,
            heartbeat_window_ms=self.heartbeat_window_ms,
        )
        try:
            return _hb.heartbeat_during(
                lambda: self._resume_with_lease(
                    task_id, wt_path, run_obj, lease,
                    checkpointer=checkpointer,
                )
            )
        except _de()._CrashSimulated:
            raise
        except Exception:
            self.store._release_durable_lease(lease.run_id, lease.owner, lease.epoch)
            raise

    # ---------------------------------------------------------------
    # Single-mode durable resume / recovery
    # ---------------------------------------------------------------

    def resume_single(
        self,
        task_id: str,
        *,
        workspace_root: str = "",
        lease_owner: str = "task-api-resume",
        repository_base_sha: str = "",
        execution_authority_sha: str | None = None,
        planning_sha: str | None = None,
    ) -> Any:
        """Resume/recover a durable single-mode run from the last accepted
        checkpoint. Uses same fencing, identity, and recovery semantics as
        sequential-team resume; executor dispatch is skipped when its result
        has already been durably accepted.
        """
        from .task_execution import TaskExecutionOutcome

        from .unknown_claim_isolation import refuse_held
        refuse_held(self.store, task_id)
        auth_sha, plan_sha = self._assert_trusted_identity_for_resume(
            execution_authority_sha=execution_authority_sha,
            planning_sha=planning_sha,
        )

        stored_task = self.store.get_task(task_id)
        if (self._has_functional_contract(task_id)
                and stored_task.status in ("READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE")):
            row = self.store._conn.execute("SELECT run_id FROM durable_runs WHERE task_id = ? ORDER BY created_at DESC LIMIT 1", (task_id,)).fetchone()
            if row is None:
                raise _de().DurableResumeError(f"no_durable_run:{task_id}")
            completed_run = self.store._get_durable_run(row["run_id"])
            if model_review_input(stored_task) and (completed_run.execution_authority_sha != auth_sha
                                                    or completed_run.planning_sha != plan_sha):
                raise _de().DurableResumeError("model_review_authority_mismatch")
            return self._functional_checkpoint_outcome(task_id, completed_run)
        if stored_task.status in ("READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE"):
            run_raw = self.store._find_active_durable_run(task_id)
            if run_raw is None:
                row = self.store._conn.execute(
                    "SELECT run_id, execution_id FROM durable_runs "
                    "WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if row is None:
                    raise _de().DurableResumeError(f"no_durable_run:{task_id}")
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=row["execution_id"] or "",
                    success=True,
                    validation_command_id="git_diff_check",
                    validation_exit_code=0,
                )
            if isinstance(run_raw, dict):
                run_id = run_raw["run_id"]
            else:
                run_id = run_raw.run_id
            run_obj = self.store._get_durable_run(run_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run_obj.execution_id,
                success=True,
                validation_command_id=run_obj.validation_command_id or "git_diff_check",
                validation_exit_code=run_obj.validation_exit_code or 0,
            )

        run_raw = self.store._find_active_durable_run(task_id)
        if run_raw is None:
            raise _de().DurableResumeError(f"no_active_durable_run:{task_id}")

        if isinstance(run_raw, dict):
            run_id = run_raw["run_id"]
        else:
            run_id = run_raw.run_id
        run_obj = self.store._get_durable_run(run_id)
        stored_task = self.store.get_task(task_id)

        if stored_task.status in ("READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE"):
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run_obj.execution_id,
                success=True,
                validation_command_id=run_obj.validation_command_id or "git_diff_check",
                validation_exit_code=run_obj.validation_exit_code or 0,
            )

        if stored_task.orchestration_mode != "single":
            raise _de().DurableResumeError(
                f"invalid_orchestration_mode:{stored_task.orchestration_mode}"
            )

        if stored_task.executor_kind in {"opencode", "codex", "claude_code"}:
            try:
                _de().resolve_repository_workspace(stored_task.repository)
            except RepositoryWorkspaceError as exc:
                raise _de().DurableResumeError(
                    str(exc)
                )

        if auth_sha and run_obj.execution_authority_sha != auth_sha:
            raise _de().DurableResumeError(
                f"authority_sha_mismatch:{run_obj.execution_authority_sha}!={auth_sha}"
            )
        if plan_sha and run_obj.planning_sha != plan_sha:
            raise _de().DurableResumeError(
                f"planning_sha_mismatch:{run_obj.planning_sha}!={plan_sha}"
            )

        now_ms = _de()._utc_now_ms()
        lease_expiry_ms = int(getattr(run_obj, "lease_expiry_ms", 0) or 0)
        existing_owner = getattr(run_obj, "lease_owner", "") or ""
        existing_epoch = int(getattr(run_obj, "lease_epoch", 0) or 0)

        live_statuses = frozenset({
            "PREPARING_WORKSPACE", "RUNNING", "RUNNING_FIXTURE", "VALIDATING",
        })
        fixture_validation_receipt = (
            stored_task.executor_kind == "deterministic_fixture"
            and run_obj.accepted_checkpoint == "POST_VALIDATION"
            and not self._has_functional_contract(task_id)
        )
        if (
            (stored_task.status in live_statuses or fixture_validation_receipt)
            and lease_expiry_ms > now_ms
            and existing_owner
            and existing_epoch > 0
        ):
            raise _de().DurableResumeError(
                f"durable_run_lease_live:{task_id}:"
                f"status={stored_task.status}:epoch={existing_epoch}:"
                f"owner={existing_owner}"
            )

        recovery_class = getattr(run_obj, "recovery_classification", "") or ""
        if stored_task.status == "INTERRUPTED":
            if recovery_class not in ("orphan_stale_lease", "interrupted", "recovering"):
                raise _de().DurableResumeError(
                    f"invalid_recovery_classification:{recovery_class}"
                )
        elif stored_task.status not in ("BLOCKED", "FAILED", "CANCELLED", "INTERRUPTED"):
            raise _de().DurableResumeError(
                f"invalid_resume_status:{stored_task.status}"
            )

        # An accepted fixture result can only be revalidated in the checkout
        # it produced. A legacy row with no identity must not fall back to cwd.
        fixture_worktree_required = (
            stored_task.executor_kind == "deterministic_fixture"
            and not fixture_validation_receipt
            and run_obj.accepted_checkpoint in {"POST_PLANNER", "POST_CODER", "POST_REVIEWER", "POST_VALIDATION"}
        )
        if fixture_worktree_required and not (run_obj.worktree_path and run_obj.worktree_head_sha):
            raise _de().DurableResumeError(f"fixture_worktree_identity_missing:{task_id}")

        wt_path = run_obj.worktree_path
        if not wt_path:
            wt_path = workspace_root
        if workspace_root and run_obj.worktree_path and run_obj.worktree_path != workspace_root:
            raise _de().DurableResumeError(
                f"workspace_mismatch:{run_obj.worktree_path}!={workspace_root}"
            )

        fixture_before_dispatch = (
            stored_task.executor_kind == "deterministic_fixture"
            and run_obj.accepted_checkpoint == "PRE_PLANNER" and not run_obj.worktree_path
        )
        if fixture_before_dispatch or fixture_validation_receipt:
            # Skipping a checkout read must not skip artifact admission before lease recovery.
            self._resume_base_head(stored_task, run_obj)

        if fixture_validation_receipt:
            # This checkpoint already accepted fixture hygiene. Read its saved
            # result even if the disposable checkout has since been removed.
            if (stored_task.status != "INTERRUPTED"
                    or run_obj.execution_id != stored_task.execution_id
                    or run_obj.validation_command_id != "git_diff_check"
                    or run_obj.validation_exit_code != 0
                    or not re.fullmatch(r"[0-9a-f]{64}", run_obj.validation_output_digest or "")):
                raise _de().DurableResumeError(f"fixture_post_validation_receipt_invalid:{task_id}")
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run_obj.execution_id,
                success=True,
                validation_command_id=run_obj.validation_command_id,
                validation_exit_code=run_obj.validation_exit_code,
            )

        accepted_cp_pre = getattr(run_obj, "accepted_checkpoint", "") or ""
        if not Path(wt_path).exists() and accepted_cp_pre != "PRE_PLANNER":
            raise _de().DurableResumeError(f"worktree_not_found:{wt_path}")

        if not fixture_before_dispatch and Path(wt_path).exists():
            if fixture_worktree_required and (Path(wt_path).name != task_id or Path(wt_path).resolve() != Path(wt_path)):
                raise _de().DurableResumeError(f"fixture_worktree_path_mismatch:{task_id}")
            actual_head = self._git_rev_parse_head(wt_path)
            if fixture_worktree_required and actual_head != run_obj.worktree_head_sha:
                raise _de().DurableResumeError(f"fixture_worktree_head_mismatch:{task_id}")
            stored_base = self._resume_base_head(stored_task, run_obj)
            if stored_base and actual_head != stored_base:
                raise _de().DurableResumeError(
                    f"repository_base_head_mismatch:{stored_base}!={actual_head}"
                )

        accepted_cp = getattr(run_obj, "accepted_checkpoint", "") or ""
        if accepted_cp == "POST_VALIDATION" and not self._has_functional_contract(task_id):
            if stored_task.executor_kind in {"opencode", "codex", "claude_code"}:
                # A checkpoint accepted before terminal publication is not a
                # verified successful task. Preserve the saved result and
                # stop before claiming a lease or dispatching validation again.
                code = run_obj.validation_exit_code
                if run_obj.validation_command_id and isinstance(code, int) and code != 0:
                    raise _de().DurableResumeError(
                        f"post_validation_saved_failure:{task_id}:exit={code}"
                    )
                raise _de().DurableResumeError(
                    f"post_validation_receipt_unverified:{task_id}:"
                    f"exit={code if code is not None else 'unknown'}"
                )
            stored = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run_obj.execution_id,
                success=True,
                validation_command_id=run_obj.validation_command_id or "git_diff_check",
                validation_exit_code=run_obj.validation_exit_code or 0,
            )

        if accepted_cp == "" and not model_review_input(stored_task):
            raise _de().DurableResumeError(
                f"pre_pre_planner_no_reconstruction_path:{task_id}:"
                f"accepted_checkpoint_empty_fail_closed"
            )

        resume_owner = lease_owner or existing_owner or "task-api-resume"
        require_interrupted = stored_task.status == "INTERRUPTED"
        lease = self.store._recover_durable_lease(
            run_id, resume_owner,
            expiry_ms=self.expiry_ms,
            require_interrupted=require_interrupted,
        )
        assert lease.epoch > existing_epoch, "recovery epoch must be strictly newer"

        _hb = _de()._HeartbeatContext(
            store=self.store,
            run_id=lease.run_id,
            owner=lease.owner,
            epoch=lease.epoch,
            expiry_ms=self.expiry_ms,
            heartbeat_window_ms=self.heartbeat_window_ms,
        )
        try:
            return _hb.heartbeat_during(
                lambda: self._resume_single_with_lease(
                    task_id, wt_path, run_obj, lease,
                )
            )
        except _de()._CrashSimulated:
            raise
        except _de()._FixtureCheckoutIdentityError as exc:
            # Dispatch finished without an accepted checkout. Settle RUNNING.
            self._fail_dispatch(task_id, lease, exc)
            raise
        except Exception:
            self.store._release_durable_lease(lease.run_id, lease.owner, lease.epoch)
            raise

    def _resume_single_with_lease(
        self,
        task_id: str,
        workspace_root: str,
        run: Any,
        lease: _de().LeaseHandle,
    ) -> Any:
        """Resume a single-mode durable run using an explicit checkpoint
        state machine. Each accepted checkpoint has its own path:

        A. PRE_PLANNER  -> executor dispatch (direct, fenced) -> validation
        B. POST_PLANNER -> no dispatch -> collect changed -> POST_CODER -> POST_REVIEWER -> validation
        C. POST_CODER   -> no dispatch -> POST_REVIEWER -> validation
        D. POST_REVIEWER -> no dispatch -> validation only
        E. POST_VALIDATION -> return persisted terminal truth

        Executor dispatch count is exactly 0 for B, C, D, E.
        """
        from .task_execution import TaskExecutionOutcome
        from .task_runtime import LocalValidationRunner
        from .opencode_executor import (
            _collect_product_diff,
            _collect_final_product_files,
        )

        self.store._validate_durable_lease(lease.run_id, lease.owner, lease.epoch)

        if model_review_input(self.store.get_task(task_id)):
            return self._execute_model_review(task_id, workspace_root, lease)

        artifact_failure = self._admit_artifact_input(task_id, lease, resume=True)
        if artifact_failure is not None:
            return artifact_failure

        stored = self.store.get_task(task_id)
        if validation_only_input(stored):
            return self._validate_input_without_roles(task_id, lease)
        if stored.status == "INTERRUPTED":
            self.store._fenced_transition_to(
                lease.run_id, task_id, "RUNNING",
                lease.owner, lease.epoch,
            )

        accepted = run.accepted_checkpoint
        task = self.store.get_task(task_id)
        executor_kind = task.executor_kind
        review_status = (
            "READY_FOR_REVIEW_FIXTURE"
            if executor_kind == "deterministic_fixture"
            else "READY_FOR_REVIEW"
        )
        role_attempt = run.role_attempt

        if accepted == "POST_VALIDATION":
            if self._has_functional_contract(task_id):
                return self._functional_checkpoint_outcome(task_id, run, lease)
            stored = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run.execution_id,
                success=True,
                validation_command_id=run.validation_command_id or "git_diff_check",
                validation_exit_code=run.validation_exit_code or 0,
            )

        wt_path = str(run.worktree_path or workspace_root)
        prepared_path = Path(wt_path)
        if not (accepted == "PRE_PLANNER" and executor_kind == "deterministic_fixture"):
            baseline_product = (
                _collect_product_diff(prepared_path)
                if prepared_path.exists() else ()
            )
            self.store._fenced_set_changed_files(
                lease.run_id, task_id, baseline_product,
                lease.owner, lease.epoch,
            )

        if accepted == "PRE_PLANNER":
            return self._resume_single_pre_planner(
                task_id, workspace_root, run, lease,
                task, executor_kind, role_attempt,
                prepared_path, review_status,
            )
        elif accepted == "POST_PLANNER":
            return self._resume_single_post_planner(
                task_id, prepared_path, run, lease,
                role_attempt, review_status,
            )
        elif accepted == "POST_CODER":
            return self._resume_single_post_coder(
                task_id, prepared_path, run, lease,
                role_attempt, review_status,
            )
        elif accepted == "POST_REVIEWER":
            return self._resume_single_post_reviewer(
                task_id, prepared_path, run, lease,
                role_attempt, review_status,
            )
        else:
            raise _de().DurableResumeError(
                f"unknown_accepted_checkpoint:{accepted}:{task_id}"
            )

    def _resume_single_pre_planner(
        self,
        task_id: str,
        workspace_root: str,
        run: Any,
        lease: _de().LeaseHandle,
        task: Any,
        executor_kind: str,
        role_attempt: int,
        prepared_path: Path,
        review_status: str,
    ) -> Any:
        """Resume from PRE_PLANNER: executor dispatch is needed.

        For opencode: reconstruct prepared context, use execute_role_prepared.
        For deterministic_fixture: create executor, call execute() directly.
        Both paths use fenced callbacks and store facades.
        """
        from .run_store import _single_dispatch_idempotency_key
        from .task_execution import TaskExecutionOutcome
        from .task_runtime import LocalValidationRunner
        from .opencode_executor import (
            _collect_final_product_files,
        )

        executor_kwargs = self._build_executor_kwargs(task)
        idempotency_key = _single_dispatch_idempotency_key(task_id, run.execution_id)
        partial = self.store._conn.execute(
            "SELECT checkpoint_id FROM quota_partial_checkpoints WHERE run_id=? AND state='RESUMING'",
            (lease.run_id,)).fetchone()
        if partial:
            # Saved work is a distinct dispatch; the interrupted call remains journaled.
            idempotency_key += "-quota-" + partial[0]
        request_digest = _de()._digest(_de()._json_payload({
            "task_id": task_id,
            "execution_id": run.execution_id,
            "workspace_root": workspace_root,
            "repo_base": run.repository_base_sha,
        }))

        # Check for ambiguous external operation.
        if self.store._external_operation_prevents_dispatch(
            idempotency_key, request_digest,
            run_id=lease.run_id,
            owner=lease.owner,
            epoch=lease.epoch,
        ):
            self.store._fenced_classify_failure(
                lease.run_id, task_id,
                classification="ambiguous_external_operation",
                detail="external operation already recorded; refusing second dispatch",
                owner=lease.owner, epoch=lease.epoch,
            )
            self.store._fenced_terminalize(
                lease.run_id, task_id,
                terminal_status="FAILED",
                validation_command_id="",
                validation_exit_code=-1,
                validation_output_digest="",
                failure_classification="ambiguous_external_operation",
                failure_detail="external operation already recorded; refusing second dispatch",
                owner=lease.owner, epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False, validation_command_id="",
                validation_exit_code=-1,
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        if executor_kind == "deterministic_fixture":
            if partial:
                raise _de().DurableResumeError(f"fixture_quota_checkpoint_unexpected:{task_id}")
            # PRE_PLANNER did not accept executor work. Use the same fixture
            # dispatch and checkout claims as a fresh run, after the PENDING
            # check above, instead of discovering an old directory by path.
            return self._dispatch_fixture_durable_single(
                task_id=task_id, run=run, lease=lease, task=task,
                workspace_root=workspace_root, executor_kwargs=executor_kwargs,
                idempotency_key=idempotency_key, request_digest=request_digest,
                role_attempt=role_attempt, revalidate_checkout=True,
            )

        ext_op = self.store._record_external_operation(
            operation_key=f"single-exec-{task_id}",
            idempotency_key=idempotency_key,
            request_digest=request_digest,
            run_id=lease.run_id,
            task_id=task_id,
            owner=lease.owner,
            epoch=lease.epoch,
        )

        try:
            executor = self.router.create_executor(
                executor_kind=executor_kind, **executor_kwargs
            )
        except Exception as exc:
            self.store._fenced_classify_failure(
                lease.run_id, task_id,
                classification="blocked", detail=str(exc),
                owner=lease.owner, epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False, validation_command_id="",
                validation_exit_code=-1,
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        store_facade = _de()._DurableFencedExecutorStore(
            self.store, lease.run_id, task_id,
            lease.owner, lease.epoch,
        )
        fenced_cb = _de()._DurableFencedCallback(
            self.store, lease.run_id, task_id,
            lease.owner, lease.epoch,
        )

        try:
            if executor_kind in {"opencode", "codex", "claude_code"}:
                from .opencode_executor import OpenCodeExecutor, RoleContext
                reconstruct = (executor.reconstruct_prepared_context if executor_kind in {"codex", "claude_code"}
                               else OpenCodeExecutor.reconstruct_prepared_context)
                prepared = reconstruct(
                    worktree_path=str(run.worktree_path or prepared_path),
                    base_sha=run.worktree_head_sha or run.repository_base_sha,
                    execution_id=run.execution_id,
                )
                exec_role_ctx = RoleContext(
                    role="executor",
                    task_id=task_id,
                    workspace=prepared.worktree,
                )
                exec_raw = executor.execute_role_prepared(
                    prepared,
                    store_facade,
                    role_context=exec_role_ctx,
                    event_callback=fenced_cb,
                )
                prepared_path = prepared.worktree
                wt_path = str(prepared_path)
                exec_result = {
                    "success": exec_raw.success,
                    "validation_command_id": exec_raw.validation_command_id,
                    "validation_exit_code": exec_raw.validation_exit_code,
                    "validation_output_digest": exec_raw.validation_output_digest,
                    "changed_files": exec_raw.changed_files or [],
                    "error": exec_raw.error,
                    "failure_classification": getattr(
                        exec_raw, "failure_classification", ""
                    ),
                    "failure_reset_at": getattr(exec_raw, "failure_reset_at", ""),
                }
            else:
                exec_raw = executor.execute(
                    task_id,
                    store_facade,
                    workspace_root=workspace_root,
                    event_callback=fenced_cb,
                )
                computed_wt = _de().os.path.join(workspace_root, task_id)
                if Path(computed_wt).exists():
                    self.store._set_worktree_identity(
                        lease.run_id, computed_wt,
                        self._git_rev_parse_head(computed_wt),
                        lease.owner, lease.epoch,
                    )
                    wt_path = computed_wt
                    prepared_path = Path(wt_path)
                exec_result = {
                    "success": exec_raw.success,
                    "validation_command_id": exec_raw.validation_command_id,
                    "validation_exit_code": exec_raw.validation_exit_code,
                    "validation_output_digest": exec_raw.validation_output_digest,
                    "changed_files": exec_raw.changed_files or [],
                    "error": exec_raw.error,
                    "failure_classification": getattr(
                        exec_raw, "failure_classification", ""
                    ),
                    "failure_reset_at": getattr(exec_raw, "failure_reset_at", ""),
                }
        except Exception as exc:
            from .model_availability import availability_error
            unavailable = availability_error(str(exc))
            dispatch_class = "MODEL_UNAVAILABLE" if unavailable else "executor_dispatch_failed"
            dispatch_detail = unavailable or f"executor_dispatch_exception:{exc}"
            self.store._fenced_classify_failure(
                lease.run_id, task_id,
                classification=dispatch_class,
                detail=dispatch_detail,
                owner=lease.owner, epoch=lease.epoch,
            )
            self.store._fenced_terminalize(
                lease.run_id, task_id,
                terminal_status="FAILED",
                validation_command_id="",
                validation_exit_code=-1,
                validation_output_digest="",
                failure_classification=dispatch_class,
                failure_detail=dispatch_detail,
                owner=lease.owner, epoch=lease.epoch,
            )
            self.store._reconcile_external_operation(
                operation_id=ext_op.operation_id,
                external_operation_id=ext_op.operation_id,
                result_state="failure",
                run_id=lease.run_id,
                owner=lease.owner,
                epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False, validation_command_id="",
                validation_exit_code=-1,
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        if partial:
            self.store.quota_checkpoint(lease.run_id, partial[0], lease.owner, lease.epoch, state="RESUMED")

        if getattr(exec_raw, "quota_pause", None) is not None:
            pause = exec_raw.quota_pause
            self.store._reconcile_external_operation(
                operation_id=ext_op.operation_id, external_operation_id=ext_op.operation_id,
                result_state="failure", run_id=lease.run_id, owner=lease.owner, epoch=lease.epoch)
            self.store.interrupt_for_quota(lease.run_id, task_id, lease.owner, lease.epoch, pause)
            return TaskExecutionOutcome(task_id=task_id, execution_id=run.execution_id,
                success=False, validation_command_id="", validation_exit_code=-1,
                failure_classification="quota_paused" if pause["state"] == "PAUSED" else "quota_checkpoint_failed",
                failure_detail=_de()._json_payload(pause), quota_pause=pause)

        from .model_availability import availability_error
        unavailable = availability_error(str(exec_result.get("failure_classification", "")) + " " + str(exec_result.get("error", "")))
        if unavailable:
            exec_result.update(success=False, failure_classification="MODEL_UNAVAILABLE", error=unavailable)
            fenced_cb(task_id, {"type": "MODEL_UNAVAILABLE", "title": "Model unavailable",
                                "metadata": {"reason": unavailable}})
        from .routing_inputs import model_refused
        finals = [event.metadata.get("final_text", "") for event in self.store.get_events(task_id)
                  if event.type == "EXECUTOR_COMPLETED"]
        explicit_refusal = exec_result.get("failure_classification") in {"policy_refusal", "MODEL_REFUSED"}
        if model_refused(finals[-1] if finals else "", changed_files=exec_result.get("changed_files"),
                         policy_refusal=explicit_refusal):
            exec_result.update(success=False, failure_classification="MODEL_REFUSED", error="MODEL_REFUSED")
            fenced_cb(task_id, {"type": "MODEL_REFUSED", "title": "Model declined task",
                                "metadata": {"content_class": next((e.metadata.get("content_class", "code")
                                    for e in self.store.get_events(task_id) if e.type == "MODEL_SELECTED"), "code")}})
        success_flag = exec_result["success"]
        self.store._reconcile_external_operation(
            operation_id=ext_op.operation_id,
            external_operation_id=ext_op.operation_id,
            result_state="success" if success_flag else "failure",
            run_id=lease.run_id,
            owner=lease.owner,
            epoch=lease.epoch,
        )

        if not success_flag:
            # Provider detail follows the trusted executor prefix; its
            # arbitrary text must not override the typed failure class here
            # either (resume path, review finding on the dispatch-path guard).
            classification = (
                "blocked"
                if "unapproved" in exec_result.get("error", "")
                and not exec_result.get("error", "").startswith("opencode_nonzero:exit=")
                else exec_result.get("failure_classification", "failed")
            ) or "failed"
            self.store._accept_checkpoint(
                lease.run_id, "POST_PLANNER",
                _de()._digest(str(exec_result.get("error", ""))),
                role_attempt, lease.owner, lease.epoch,
            )
            self.store._accept_checkpoint(
                lease.run_id, "POST_CODER", "",
                role_attempt, lease.owner, lease.epoch,
            )
            self.store._accept_checkpoint(
                lease.run_id, "POST_REVIEWER", "",
                role_attempt, lease.owner, lease.epoch,
            )
            self.store._accept_checkpoint(
                lease.run_id, "POST_VALIDATION", "",
                role_attempt, lease.owner, lease.epoch,
            )
            self.store._fenced_terminalize(
                lease.run_id, task_id,
                terminal_status="FAILED",
                validation_command_id=exec_result.get("validation_command_id", ""),
                validation_exit_code=exec_result.get("validation_exit_code", -1),
                validation_output_digest=exec_result.get("validation_output_digest", ""),
                failure_classification=classification,
                failure_detail=exec_result.get("error", "executor failed"),
                failure_reset_at=exec_result.get("failure_reset_at", ""),
                owner=lease.owner, epoch=lease.epoch,
            )
            final = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=final.execution_id,
                success=False,
                validation_command_id=exec_result.get("validation_command_id", ""),
                validation_exit_code=exec_result.get("validation_exit_code", -1),
                failure_classification=final.failure_classification,
                failure_detail=final.failure_detail,
            )

        # --- Success path: accept checkpoints through validation ---
        self.store._accept_checkpoint(
            lease.run_id, "POST_PLANNER",
            _de()._digest(_de()._json_payload(exec_result)),
            role_attempt, lease.owner, lease.epoch,
        )
        _de()._check_crash_seam("POST_PLANNER")
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, tuple(exec_result.get("changed_files", [])),
            lease.owner, lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_CODER", "",
            role_attempt, lease.owner, lease.epoch,
        )
        _de()._check_crash_seam("POST_CODER")

        exec_val_cmd = exec_result.get("validation_command_id", "git_diff_check")
        exec_val_exit = exec_result.get("validation_exit_code", 0)
        exec_val_digest = exec_result.get("validation_output_digest", "")
        self.store._set_validation_result(
            lease.run_id,
            command_id=exec_val_cmd,
            exit_code=exec_val_exit,
            output_digest=exec_val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_REVIEWER", "",
            role_attempt, lease.owner, lease.epoch,
        )
        _de()._check_crash_seam("POST_REVIEWER")

        return self._resume_single_validate_and_terminal(
            task_id, prepared_path, run, lease,
            role_attempt, review_status,
        )

    def _resume_single_post_planner(
        self,
        task_id: str,
        prepared_path: Path,
        run: Any,
        lease: _de().LeaseHandle,
        role_attempt: int,
        review_status: str,
    ) -> Any:
        """Resume from POST_PLANNER: no executor dispatch.

        Executor result already durably accepted. Collect changed files,
        persist, accept POST_CODER, then POST_REVIEWER, then validate.
        """
        from .task_execution import TaskExecutionOutcome
        from .opencode_executor import _collect_product_diff

        baseline_product = (
            _collect_product_diff(prepared_path)
            if prepared_path.exists() else ()
        )
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, tuple(baseline_product),
            lease.owner, lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_CODER", "",
            role_attempt, lease.owner, lease.epoch,
        )
        _de()._check_crash_seam("POST_CODER")
        self.store._accept_checkpoint(
            lease.run_id, "POST_REVIEWER", "",
            role_attempt, lease.owner, lease.epoch,
        )
        _de()._check_crash_seam("POST_REVIEWER")
        return self._resume_single_validate_and_terminal(
            task_id, prepared_path, run, lease,
            role_attempt, review_status,
        )

    def _resume_single_post_coder(
        self,
        task_id: str,
        prepared_path: Path,
        run: Any,
        lease: _de().LeaseHandle,
        role_attempt: int,
        review_status: str,
    ) -> Any:
        """Resume from POST_CODER: no executor dispatch.

        Accept POST_REVIEWER, then validate.
        """
        self.store._accept_checkpoint(
            lease.run_id, "POST_REVIEWER", "",
            role_attempt, lease.owner, lease.epoch,
        )
        _de()._check_crash_seam("POST_REVIEWER")
        return self._resume_single_validate_and_terminal(
            task_id, prepared_path, run, lease,
            role_attempt, review_status,
        )

    def _resume_single_post_reviewer(
        self,
        task_id: str,
        prepared_path: Path,
        run: Any,
        lease: _de().LeaseHandle,
        role_attempt: int,
        review_status: str,
    ) -> Any:
        """Resume from POST_REVIEWER: no executor dispatch.

        Validate only.
        """
        return self._resume_single_validate_and_terminal(
            task_id, prepared_path, run, lease,
            role_attempt, review_status,
        )

    def _resume_single_validate_and_terminal(
        self,
        task_id: str,
        prepared_path: Path,
        run: Any,
        lease: _de().LeaseHandle,
        role_attempt: int,
        review_status: str,
    ) -> Any:
        """Common validation + terminalization for all resume paths."""
        from .task_execution import TaskExecutionOutcome
        from .task_runtime import LocalValidationRunner
        from .opencode_executor import _collect_final_product_files

        val_command_id, val_exit, val_output, val_digest = self._validate_prepared_artifact(
            task_id, prepared_path, run, lease)

        self.store._set_validation_result(
            lease.run_id,
            command_id=val_command_id,
            exit_code=val_exit,
            output_digest=val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_VALIDATION", "",
            role_attempt, lease.owner, lease.epoch,
        )
        _de()._check_crash_seam("POST_VALIDATION")

        self.store._fenced_set_task_validation(
            lease.run_id, task_id,
            command_id=val_command_id,
            exit_code=val_exit,
            output_digest=val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )

        final_changed = _collect_final_product_files(prepared_path)
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, tuple(final_changed),
            lease.owner, lease.epoch,
        )

        self.store._fenced_transition_to(
            lease.run_id, task_id, "VALIDATING",
            lease.owner, lease.epoch,
        )
        if val_exit == 0:
            self.store._fenced_transition_to(
                lease.run_id, task_id, review_status,
                lease.owner, lease.epoch,
            )
            self.store._fenced_add_event(
                lease.run_id, task_id,
                event_type="VALIDATED",
                title="Durable single execution validated (resume)",
                description="resume validation completed",
                metadata={
                    "validation_exit_code": val_exit,
                    "validation_command_id": val_command_id,
                    "run_id": lease.run_id,
                },
                owner=lease.owner, epoch=lease.epoch,
            )
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run.execution_id,
                success=True,
                validation_command_id=val_command_id,
                validation_exit_code=val_exit,
            )

        self.store._fenced_terminalize(
            lease.run_id, task_id,
            terminal_status="FAILED",
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            validation_output_digest=val_digest,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
            owner=lease.owner, epoch=lease.epoch,
        )
        return TaskExecutionOutcome(
            task_id=task_id,
            execution_id=run.execution_id,
            success=False,
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
        )

    def _resume_with_lease(
        self,
        task_id: str,
        workspace_root: str,
        run: Any,
        lease: _de().LeaseHandle,
        *,
        checkpointer: Any | None = None,
    ) -> TaskExecutionOutcome:
        from .task_execution import TaskExecutionOutcome
        from .opencode_executor import _collect_product_diff

        if model_review_input(self.store.get_task(task_id)):
            return self._execute_model_review(task_id, workspace_root, lease)

        artifact_failure = self._admit_artifact_input(task_id, lease, resume=True)
        if artifact_failure is not None:
            return artifact_failure

        if validation_only_input(self.store.get_task(task_id)):
            return self._validate_input_without_roles(task_id, lease)

        if run.accepted_checkpoint == "POST_VALIDATION":
            if self._has_functional_contract(task_id):
                return self._functional_checkpoint_outcome(task_id, run, lease)
            stored = self.store.get_task(task_id)
            if stored.status == "READY_FOR_REVIEW":
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=run.execution_id,
                    success=True,
                    validation_command_id=run.validation_command_id or "git_diff_check",
                    validation_exit_code=run.validation_exit_code or 0,
                )

        if run.accepted_checkpoint == "":
            if not run.worktree_path:
                raise _de().DurableResumeError(
                    f"pre_pre_planner_crash_no_prepared_worktree:{task_id}:"
                    f"cannot_dispatch_roles_from_workspace_root_fail_closed"
                )
            actual_head = self._git_rev_parse_head(run.worktree_path)
            stored_wt_head = getattr(run, "worktree_head_sha", "") or ""
            if stored_wt_head and actual_head != stored_wt_head:
                raise _de().DurableResumeError(
                    f"pre_pre_planner_worktree_head_mismatch:{task_id}:"
                    f"stored={stored_wt_head}:actual={actual_head}"
                )
            if not stored_wt_head:
                raise _de().DurableResumeError(
                    f"pre_pre_planner_no_worktree_identity:{task_id}:"
                    f"cannot_prove_prepared_worktree_fail_closed"
                )

        if run.accepted_checkpoint == "POST_REVIEWER":
            return self._resume_from_post_reviewer(task_id, run, lease, run.role_attempt)

        run_role_attempt = run.role_attempt

        # Interrupted Coder handling: if Coder started but POST_CODER was not accepted,
        # preserve partial diff, persist bounded digest, increment attempt.
        if run.accepted_checkpoint in ("PRE_PLANNER", "POST_PLANNER") and run.current_role == "coder":
            wt_path = run.worktree_path or workspace_root
            partial = _collect_product_diff(Path(wt_path)) if Path(wt_path).exists() else ()
            if partial:
                partial_digest = _de()._digest(_de()._json_payload(list(partial)))
                self.store._set_partial_coder_diff_digest(
                    lease.run_id, partial_digest, lease.owner, lease.epoch
                )
                self.store._set_coder_product_diff_digest(
                    lease.run_id, partial_digest, lease.owner, lease.epoch
                )
            run_role_attempt = run_role_attempt + 1
            self.store._set_role_attempt(
                lease.run_id, "coder", run_role_attempt, lease.owner, lease.epoch
            )
            self.store._set_recovery_classification(
                lease.run_id, "interrupted", lease.owner, lease.epoch
            )

        return self._resume_roles(
            task_id=task_id,
            workspace_root=workspace_root,
            run=run,
            lease=lease,
            executor=None,
            accepted=run.accepted_checkpoint,
            current_role=run.current_role,
            role_attempt=run_role_attempt,
            checkpointer=checkpointer,
        )

    def _resume_roles(
        self,
        *,
        task_id: str,
        workspace_root: str,
        run: Any,
        lease: _de().LeaseHandle,
        executor: Any,
        accepted: str,
        current_role: str,
        role_attempt: int,
        checkpointer: Any | None = None,
    ) -> TaskExecutionOutcome:
        from .task_execution import TaskExecutionOutcome
        from .task_runtime import LocalValidationRunner
        from .opencode_executor import (
            _collect_product_diff,
            _collect_final_product_files,
            _handoff_digest,
            _remove_handoff,
            handoff_dir,
            redact_secrets,
        )
        from reverse_agent.workflows.team_graph import TeamGraphError

        self.store._validate_durable_lease(lease.run_id, lease.owner, lease.epoch)

        stored = self.store.get_task(task_id)
        if stored.status == "INTERRUPTED":
            self.store._fenced_transition_to(
                lease.run_id, task_id, "RUNNING",
                lease.owner, lease.epoch,
            )

        if accepted == "POST_REVIEWER":
            return self._resume_from_post_reviewer(task_id, run, lease, role_attempt)
        if accepted == "POST_VALIDATION":
            if self._has_functional_contract(task_id):
                return self._functional_checkpoint_outcome(task_id, run, lease)
            stored = self.store.get_task(task_id)
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run.execution_id,
                success=True,
                validation_command_id=run.validation_command_id or "git_diff_check",
                validation_exit_code=run.validation_exit_code or 0,
            )

        if executor is None:
            task = self.store.get_task(task_id)
            try:
                executor = self.router.create_executor(
                    executor_kind="opencode", **self._build_executor_kwargs(task)
                )
            except Exception as exc:
                self.store._fenced_classify_failure(
                    lease.run_id, task_id,
                    classification="blocked", detail=str(exc),
                    owner=lease.owner, epoch=lease.epoch,
                )
                final = self.store.get_task(task_id)
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=final.execution_id,
                    success=False, validation_command_id="",
                    validation_exit_code=-1,
                    failure_classification=final.failure_classification,
                    failure_detail=final.failure_detail,
                )

        wt_path = run.worktree_path or workspace_root
        prepared_path = Path(wt_path)
        handoff = handoff_dir(prepared_path) if prepared_path.exists() else None

        # A restarted host must reconstruct the complete executor context from
        # the durable run identity.  Passing only a Path works for lightweight
        # test doubles, but the real OpenCode executor requires the persisted
        # base SHA, execution ID, and locally resolved CLI identity before it
        # can dispatch the remaining role.
        prepared_for_executor: Any = prepared_path
        reconstruct = getattr(executor, "reconstruct_prepared_context", None)
        if callable(reconstruct):
            try:
                prepared_for_executor = reconstruct(
                    worktree_path=wt_path,
                    base_sha=run.worktree_head_sha or run.repository_base_sha,
                    execution_id=run.execution_id,
                    opencode_exe=getattr(executor, "_opencode_exe", None),
                )
            except Exception as exc:
                detail = "resume_prepared_context_invalid:" + redact_secrets(
                    f"{exc.__class__.__name__}:{exc}"
                )[:1024]
                self.store._fenced_classify_failure(
                    lease.run_id,
                    task_id,
                    classification="resume_context_invalid",
                    detail=detail,
                    owner=lease.owner,
                    epoch=lease.epoch,
                )
                final = self.store.get_task(task_id)
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=final.execution_id,
                    success=False,
                    validation_command_id="",
                    validation_exit_code=-1,
                    failure_classification="resume_context_invalid",
                    failure_detail=detail,
                )

        baseline_product = _collect_product_diff(prepared_path) if prepared_path.exists() else ()
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, baseline_product,
            lease.owner, lease.epoch,
        )

        plan_digest = run.planner_handoff_digest
        review_digest = run.reviewer_handoff_digest
        coder_product_snapshot: tuple[dict[str, Any], ...] = ()

        if accepted == "POST_CODER":
            persisted_coder_digest = run.coder_product_diff_digest
            if persisted_coder_digest == "":
                self.store._fenced_classify_failure(
                    lease.run_id, task_id,
                    classification="coder_snapshot_missing",
                    detail="persistent Coder snapshot digest is empty; refusing to resume Reviewer",
                    owner=lease.owner, epoch=lease.epoch,
                )
                final = self.store.get_task(task_id)
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=final.execution_id,
                    success=False, validation_command_id="",
                    validation_exit_code=-1,
                    failure_classification="coder_snapshot_missing",
                    failure_detail="persistent Coder snapshot digest is empty; refusing to resume Reviewer",
                )
            reconstructed_digest = _de()._digest(_de()._json_payload(list(baseline_product)))
            if reconstructed_digest != persisted_coder_digest:
                self.store._fenced_classify_failure(
                    lease.run_id, task_id,
                    classification="coder_snapshot_mismatch",
                    detail=f"persisted Coder snapshot digest {persisted_coder_digest} does not match reconstructed worktree digest {reconstructed_digest}; refusing to resume Reviewer",
                    owner=lease.owner, epoch=lease.epoch,
                )
                final = self.store.get_task(task_id)
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=final.execution_id,
                    success=False, validation_command_id="",
                    validation_exit_code=-1,
                    failure_classification="coder_snapshot_mismatch",
                    failure_detail=f"persisted Coder snapshot digest {persisted_coder_digest} does not match reconstructed worktree digest {reconstructed_digest}; refusing to resume Reviewer",
                )
            coder_product_snapshot = baseline_product

        _graph_config = {"configurable": {"thread_id": lease.run_id}}

        # Resolve production checkpointer from persisted checkpoint_db_path
        _resume_saver = checkpointer
        if _resume_saver is None and run.checkpoint_db_path:
            cp_path = run.checkpoint_db_path
            if Path(cp_path).exists():
                import sqlite3 as _sq3
                _cp_conn = _sq3.connect(
                    cp_path, isolation_level=None, check_same_thread=False
                )
                _cp_conn.execute("PRAGMA journal_mode=WAL")
                _resume_saver = _de()._make_strict_saver(_cp_conn)

        remaining_roles = [
            r for r, cp in [
                ("planner", "POST_PLANNER"),
                ("coder", "POST_CODER"),
                ("reviewer", "POST_REVIEWER"),
            ]
            if cp not in ("POST_PLANNER",) or accepted != "POST_PLANNER"
            if cp not in ("POST_PLANNER", "POST_CODER") or accepted != "POST_CODER"
        ]

        if accepted == "PRE_PLANNER":
            remaining_roles = ["planner", "coder", "reviewer"]
        elif accepted == "POST_PLANNER":
            remaining_roles = ["coder", "reviewer"]
        elif accepted == "POST_CODER":
            remaining_roles = ["reviewer"]
        elif accepted == "POST_REVIEWER":
            return self._resume_from_post_reviewer(task_id, run, lease, role_attempt)

        for role in remaining_roles:
            cp_name = _de()._checkpoint_name_for_role(role)
            if not cp_name:
                continue

            result = self._execute_single_role(
                role=role,
                task_id=task_id,
                prepared=prepared_for_executor,
                handoff=handoff or Path(wt_path) / ".handoff",
                executor=executor,
                baseline=baseline_product,
                plan_digest=plan_digest,
                role_attempt=role_attempt,
                lease=lease,
                coder_product_snapshot=coder_product_snapshot,
                checkpointer=_resume_saver,
                graph_config=_graph_config,
            )

            if not result["success"]:
                self._complete_durable_failure(
                    task_id, run, lease, baseline_product, plan_digest,
                    roles_executed=result.get("roles_executed", []),
                    role_results=result.get("role_results", []),
                    classification=result.get("classification", "failed"),
                    failure_detail=result.get("detail", "role failed"),
                )
                return TaskExecutionOutcome(
                    task_id=task_id,
                    execution_id=run.execution_id,
                    success=False, validation_command_id="",
                    validation_exit_code=result.get("val_exit", -1),
                    failure_classification=result.get("classification", "failed"),
                    failure_detail=result.get("detail", "role failed"),
                )

            if role == "planner":
                plan_digest = result["digest"]
                self.store._set_planner_handoff_digest(
                    lease.run_id, plan_digest, lease.owner, lease.epoch
                )
            elif role == "coder":
                coder_product_snapshot = result["snapshot"]
                coder_digest = _de()._digest(_de()._json_payload(list(coder_product_snapshot)))
                self.store._set_coder_product_diff_digest(
                    lease.run_id, coder_digest, lease.owner, lease.epoch
                )
                plan_digest = result.get("plan_digest", plan_digest)
            elif role == "reviewer":
                review_digest = result["digest"]
                self.store._set_reviewer_handoff_digest(
                    lease.run_id, review_digest, lease.owner, lease.epoch
                )

            self.store._accept_checkpoint(
                lease.run_id, cp_name,
                result.get("digest", ""),
                role_attempt, lease.owner, lease.epoch,
            )
            _de()._check_crash_seam(cp_name)

        if handoff:
            _remove_handoff(handoff)
        val_command_id, val_exit, val_output, val_digest = self._validate_prepared_artifact(
            task_id, wt_path, run, lease)

        self.store._set_validation_result(
            lease.run_id, command_id=val_command_id,
            exit_code=val_exit, output_digest=val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )
        self.store._accept_checkpoint(
            lease.run_id, "POST_VALIDATION", "",
            role_attempt, lease.owner, lease.epoch,
        )

        self.store._fenced_set_task_validation(
            lease.run_id, task_id,
            command_id=val_command_id,
            exit_code=val_exit,
            output_digest=val_digest,
            owner=lease.owner, epoch=lease.epoch,
        )

        final_changed = _collect_final_product_files(prepared_path)
        self.store._fenced_set_changed_files(
            lease.run_id, task_id, final_changed,
            lease.owner, lease.epoch,
        )

        self.store._fenced_transition_to(
            lease.run_id, task_id, "VALIDATING",
            lease.owner, lease.epoch,
        )
        if val_exit == 0:
            self.store._fenced_transition_to(
                lease.run_id, task_id, "READY_FOR_REVIEW",
                lease.owner, lease.epoch,
            )
            self.store._fenced_add_event(
                lease.run_id, task_id,
                event_type="VALIDATED",
                title="Durable sequential team validated (resume)",
                description="resume per-role checkpoint acceptance completed",
                metadata={
                    "validation_exit_code": val_exit,
                    "validation_command_id": val_command_id,
                    "plan_digest": plan_digest,
                    "review_digest": review_digest,
                    "run_id": lease.run_id,
                },
                owner=lease.owner, epoch=lease.epoch,
            )
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run.execution_id,
                success=True,
                validation_command_id=val_command_id,
                validation_exit_code=val_exit,
            )

        self.store._fenced_terminalize(
            lease.run_id, task_id,
            terminal_status="FAILED",
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            validation_output_digest=val_digest,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
            owner=lease.owner, epoch=lease.epoch,
        )
        return TaskExecutionOutcome(
            task_id=task_id,
            execution_id=run.execution_id,
            success=False,
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
        )

    def _resume_from_post_reviewer(
        self, task_id: str, run: _de().DurableRun, lease: _de().LeaseHandle,
        role_attempt: int,
    ) -> TaskExecutionOutcome:
        from .task_execution import TaskExecutionOutcome
        stored = self.store.get_task(task_id)
        if stored.status == "READY_FOR_REVIEW":
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run.execution_id,
                success=True,
                validation_command_id=run.validation_command_id or "git_diff_check",
                validation_exit_code=run.validation_exit_code or 0,
            )
        workspace = run.worktree_path
        from .task_runtime import LocalValidationRunner
        from .opencode_executor import _remove_handoff, handoff_dir
        _remove_handoff(handoff_dir(Path(workspace)))
        val_command_id, val_exit, val_output, val_digest = self._validate_prepared_artifact(
            task_id, workspace, run, lease)

        self.store._fenced_transition_to(
            lease.run_id, task_id, "VALIDATING",
            lease.owner, lease.epoch,
        )
        if val_exit == 0:
            self.store._fenced_transition_to(
                lease.run_id, task_id, "READY_FOR_REVIEW",
                lease.owner, lease.epoch,
            )
            self.store._fenced_add_event(
                lease.run_id, task_id,
                event_type="VALIDATED",
                title="Sequential team validated (resume from POST_REVIEWER)",
                description="post-reviewer validation passed",
                metadata={"validation_exit_code": val_exit},
                owner=lease.owner, epoch=lease.epoch,
            )
            self.store._set_validation_result(
                lease.run_id,
                command_id=val_command_id,
                exit_code=val_exit,
                output_digest=val_digest,
                owner=lease.owner, epoch=lease.epoch,
            )
            self.store._accept_checkpoint(
                lease.run_id, "POST_VALIDATION", "",
                role_attempt, lease.owner, lease.epoch,
            )
            self.store._fenced_set_task_validation(
                lease.run_id, task_id,
                command_id=val_command_id,
                exit_code=val_exit,
                output_digest=val_digest,
                owner=lease.owner, epoch=lease.epoch,
            )
            return TaskExecutionOutcome(
                task_id=task_id,
                execution_id=run.execution_id,
                success=True,
                validation_command_id=val_command_id,
                validation_exit_code=val_exit,
            )
        self.store._fenced_terminalize(
            lease.run_id, task_id,
            terminal_status="FAILED",
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            validation_output_digest=val_digest,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
            owner=lease.owner, epoch=lease.epoch,
        )
        return TaskExecutionOutcome(
            task_id=task_id,
            execution_id=run.execution_id,
            success=False,
            validation_command_id=val_command_id,
            validation_exit_code=val_exit,
            failure_classification="deterministic_validation_failure",
            failure_detail=val_output or f"{val_command_id} exit={val_exit}",
        )
