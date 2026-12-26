"""Failure escalation and review/check repair mixin for GoalService (R-A2 split of #1575)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence


def _gs() -> Any:
    from . import goal_service as gs

    return gs


class GoalEscalationMixin:
    """Rejected-review repairs, failed-check repairs, and failed-task escalation."""

    def _repair_rejected_reviews(self, goal_id: str) -> tuple[dict[str, Any], ...]:
        """Atomically admit bounded repairs per producer/revision.

        Escalation history counts review rounds separately from routing attempts;
        both replacement executions still spend an expiring window's retry budget. In a
        continuous run only max_review_rounds bounds them.
        """
        from . import model_review, artifact_handoff as artifacts
        from .conflict_review import CATEGORY as conflict_category
        outcomes = []
        with self.store._lock:
            owns_transaction = not self.store._conn.in_transaction
            if owns_transaction:
                self.store._conn.execute("BEGIN IMMEDIATE")
            try:
                goal = self.control_store.get_goal(goal_id)
                research_base = self.research_source_base(goal)
                active = self.store._conn.execute(
                    "SELECT 1 FROM platform_autonomous_windows WHERE id = ? AND status = 'ACTIVE' "
                    "AND julianday(starts_at) <= julianday('now') AND ((confirmation_mode='OWNER_WINDOW' AND expires_at='') OR julianday(expires_at)>julianday('now'))",
                    (goal.window_id,)).fetchone()
                if goal.orchestration_mode != "agent_team" or not active:
                    if owns_transaction:
                        self.store._conn.execute("COMMIT")
                    return ()
                window = self.control_store.get_window(goal.window_id)
                planned = {raw["id"]: self._normalize_task(raw, seq=seq) for seq, raw in enumerate(goal.tasks)}
                links = {row["plan_task_id"]: row for row in self.control_store.list_goal_tasks(goal_id)}
                history = self._escalations(goal_id)
                for review_id, link in links.items():
                    review_plan = planned[review_id]
                    failed = self.store.get_task(link["task_id"])
                    if artifacts._load_evidence(failed, conflict_category, failed.execution_id) is not None:
                        continue  # Exact merge review findings belong to this landing and head.
                    if review_plan.artifact_input and artifacts.model_review_input(failed):
                        source_id = review_plan.artifact_input["plan_task_id"]
                        producer = self.store.get_task(links[source_id]["task_id"])
                        rounds = [row for row in history if int(row["goal_revision"]) == goal.revision
                                  and row["plan_task_id"] == source_id and row["reason"].startswith("model_review_repair:")]
                        feedback = artifacts._load_evidence(producer, "ReviewRepair", producer.execution_id)
                        if (producer.status == "READY_FOR_REVIEW" and feedback is not None
                                and feedback["review_task_id"] == failed.id):
                            if self._review_intent_hold(failed, review_plan):
                                continue
                            if (not window.continuous
                                    and _gs()._routing_retries_spent(history) >= window.max_retries):
                                if failed.status != "BLOCKED":  # re-blocking a BLOCKED task raises
                                    self.store.block_model_selection(failed.id, decision={
                                        "reason": "routing_retry_budget_exhausted",
                                        "attempt_classification": failed.failure_classification})
                                continue
                            base = self._approved_base(producer)
                            decision = None
                            if self.task_resolver is not None:
                                import inspect
                                author_kwargs = dict(self._review_authors(review_plan, goal, planned))
                                if "prefer_binding" in inspect.signature(self.task_resolver).parameters:
                                    author_kwargs["prefer_binding"] = failed.binding_ref
                                try:
                                    decision = self.task_resolver(review_plan, goal=goal, **author_kwargs)
                                except _gs().TaskStoreError as exc:
                                    if failed.status != "BLOCKED":  # re-blocking a BLOCKED task raises
                                        self.store.block_model_selection(failed.id, decision=getattr(exc, "decision", {"reason": str(exc)}))
                                    continue
                            executor = decision["executor_kind"] if decision is not None else failed.executor_kind
                            binding_ref = decision["binding_ref"] if decision is not None else failed.binding_ref
                            fresh = self.store.create_task(title=self._execution_title(goal, review_plan), repository=goal.repository,
                                executor_kind=executor, binding_ref=binding_ref,
                                model_profile_ref="" if decision is not None else failed.model_profile_ref,
                                branch=base if research_base or executor in {"codex", "claude_code"} else "",
                                permission_profile=failed.permission_profile, policy_ref=failed.policy_ref,
                                idempotency_key=f"goal:{goal.id}:r{goal.revision}:{source_id}:review-round{len(rounds) + 1}:review")
                            if decision is not None:
                                self._record_model_selection(fresh, decision)
                            _gs().freeze_contract(self.store, fresh, goal=goal, plan_task=review_plan, base_commit=base)
                            _gs().freeze_handoff_contract(self.store, fresh, goal=goal, plan_task=review_plan, base_commit=base)
                            self.control_store.escalate_goal_task(goal.id, goal_revision=goal.revision, plan_task_id=review_id,
                                from_task_id=failed.id, to_task_id=fresh.id, from_role=review_plan.agent_role,
                                to_role=review_plan.agent_role, reason=f"model_review_refresh:{failed.id}")
                            outcomes.append({"plan_task_id": review_id, "from_task_id": failed.id, "to_task_id": fresh.id})
                            history = self._escalations(goal_id)
                            continue
                    # A rejection parked only because the budget looked spent is looked at again: a
                    # later reclassification of host-side history can free the budget (#1551, 2026-11-19).
                    budget_parked = (failed.status == "BLOCKED"
                                     and failed.failure_classification == "routing_retry_budget_exhausted")
                    if ((failed.status != "FAILED" or failed.failure_classification != "model_review_rejected")
                            and not budget_parked
                            or not artifacts.model_review_input(failed)):
                        continue
                    if self._review_intent_hold(failed, review_plan):
                        continue
                    try:
                        rows = [row for row in failed.evidence_refs if row.get("category") == "ModelReview"]
                        if len(rows) != 1:
                            continue
                        run = self.store._get_durable_run(json.loads(rows[0]["detail"])["run_id"])
                        evidence = model_review.verified_evidence(self.store, failed, run, require_accept=False)
                        if model_review.gate_decision(evidence["result"]) != "REJECT":
                            continue
                        binding = artifacts.load_input_binding(failed)
                    except (_gs().TaskStoreError, KeyError, ValueError, TypeError, OSError):
                        continue
                    source_id = review_plan.artifact_input["plan_task_id"]
                    producer = self.store.get_task(links[source_id]["task_id"])
                    landing = self.control_store.landing_progress(goal.id)
                    if (landing is not None
                            and (landing.get("phase") == "WAITING"
                                 or landing.get("phase") == "BLOCKED" and not landing.get("parking_reason"))
                            and landing.get("head_sha") == binding["producer"].get("commit")):
                        comment = self.control_store.landing_operation(landing["identity"], "review_comment")
                        if comment is None or comment.get("status") != "SUCCEEDED":
                            continue
                    rounds = [row for row in history if int(row["goal_revision"]) == goal.revision
                              and row["plan_task_id"] == source_id and row["reason"].startswith("model_review_repair:")]
                    if (len(rounds) + 1 >= self.max_review_rounds
                            or not window.continuous and _gs()._routing_retries_spent(history) + 2 > window.max_retries):
                        if not budget_parked:  # still parked: nothing to record again
                            round_limited = len(rounds) + 1 >= self.max_review_rounds
                            decision_payload: dict[str, Any] = {
                                "reason": "model_review_round_limit" if round_limited else "routing_retry_budget_exhausted"
                            }
                            if round_limited:
                                raw_open = list(evidence["result"].get("findings") or ())
                                kept_open = raw_open[:20]
                                decision_payload.update({
                                    "handoff_action": "open_draft_pr",
                                    "producer_task_id": producer.id,
                                    "open_findings": kept_open,
                                    "omitted_open_findings": max(0, len(raw_open) - len(kept_open)),
                                })
                            self.store.block_model_selection(failed.id, decision=decision_payload)
                        continue
                    source_plan = planned[source_id]
                    base = self._approved_base(producer)
                    try:
                        repair_decision = self._resolve_with_review(source_plan, goal=goal) if self.task_resolver is not None else None
                    except _gs().TaskStoreError as exc:
                        if not budget_parked:  # a parked review stays parked; re-blocking it raises
                            self.store.block_model_selection(failed.id, decision=getattr(exc, "decision", {"reason": str(exc)}))
                        continue
                    repair_executor =repair_decision["executor_kind"] if repair_decision else producer.executor_kind
                    repair = self.store.create_task(title=self._execution_title(goal, source_plan), repository=goal.repository,
                        executor_kind=repair_executor,
                        binding_ref=repair_decision["binding_ref"] if repair_decision else producer.binding_ref,
                        model_profile_ref="" if repair_decision else producer.model_profile_ref,
                        branch=base if research_base or repair_executor in {"codex", "claude_code"} else "",
                        permission_profile=producer.permission_profile, policy_ref=producer.policy_ref,
                        idempotency_key=f"goal:{goal.id}:r{goal.revision}:{source_id}:review-round{len(rounds) + 2}:repair")
                    if repair_decision is not None:
                        self._record_model_selection(repair, repair_decision)
                    _gs().freeze_contract(self.store, repair, goal=goal, plan_task=source_plan, base_commit=base)
                    _gs().freeze_handoff_contract(self.store, repair, goal=goal, plan_task=source_plan, base_commit=base)
                    self.store._bind_artifact_evidence(repair.id, category="ReviewRepair", label=repair.execution_id,
                        document={"review_task_id": failed.id, "review_digest": model_review.digest(evidence),
                                  "findings": evidence["result"]["findings"], "producer": binding["producer"]})
                    self.control_store.escalate_goal_task(goal.id, goal_revision=goal.revision, plan_task_id=source_id,
                        from_task_id=producer.id, to_task_id=repair.id, from_role=source_plan.agent_role,
                        to_role=source_plan.agent_role, reason=f"model_review_repair:{failed.id}")
                    outcomes.append({"plan_task_id": source_id, "from_task_id": producer.id, "to_task_id": repair.id})
                    history = self._escalations(goal_id)
                if owns_transaction:
                    self.store._conn.execute("COMMIT")
            except BaseException:
                if owns_transaction:
                    self.store._conn.execute("ROLLBACK")
                raise
        self.control_store.refresh_goal_status(goal_id)
        return tuple(outcomes)

    def request_failed_check_repair(
        self,
        goal_id: str,
        *,
        check_name: str,
        head_sha: str,
        failed_lines: Sequence[str] = (),
        identity: str = "",
    ) -> dict[str, Any] | None:
        """Create one bounded repair task reusing GoalService contracts when a PR check fails (#1895)."""
        from . import artifact_handoff as artifacts, model_review

        reason = f"model_review_repair:check:{head_sha}:{check_name}"
        outcome: dict[str, Any] | None = None
        with self.store._lock:
            owns_transaction = not self.store._conn.in_transaction
            if owns_transaction:
                self.store._conn.execute("BEGIN IMMEDIATE")
            try:
                self.control_store.require_github_goal(goal_id)
                goal = self.control_store.get_goal(goal_id)
                planned = {
                    raw["id"]: self._normalize_task(raw, seq=seq)
                    for seq, raw in enumerate(goal.tasks)
                    if isinstance(raw, Mapping) and raw.get("id")
                }
                links = {
                    row["plan_task_id"]: row
                    for row in self.control_store.list_goal_tasks(goal_id)
                    if int(row["goal_revision"]) == goal.revision
                }
                if not links:
                    if owns_transaction:
                        self.store._conn.execute("COMMIT")
                    return None
                review_pairs: list[tuple[str, str | None, str]] = []
                covered_sources: set[str] = set()
                for pid in links:
                    if pid in planned and planned[pid].kind == "review" and planned[pid].artifact_input:
                        sid = planned[pid].artifact_input["plan_task_id"]
                        if sid in links:
                            review_pairs.append((sid, pid, links[pid]["task_id"]))
                            covered_sources.add(sid)
                for pid in links:
                    if pid in covered_sources or pid == "review":
                        continue
                    if pid in planned and planned[pid].kind == "review":
                        continue
                    review_pairs.append((pid, None, links[pid]["task_id"]))

                matched: tuple[str, str | None, str, Any, Mapping[str, Any]] | None = None
                for sid, rev_id, rev_tid in review_pairs:
                    cand_producer = self.store.get_task(links[sid]["task_id"])
                    cand_accepted = artifacts._load_evidence(
                        cand_producer, artifacts.ACCEPTED_CATEGORY, cand_producer.execution_id
                    )
                    if (
                        isinstance(cand_accepted, Mapping)
                        and cand_accepted.get("task_id") == cand_producer.id
                        and cand_accepted.get("commit") == head_sha
                    ):
                        matched = (sid, rev_id, rev_tid, cand_producer, cand_accepted)
                        break
                if matched is None:
                    if owns_transaction:
                        self.store._conn.execute("COMMIT")
                    return None
                source_id, review_id, review_task_id, producer, accepted = matched

                history = self._escalations(goal_id)
                rounds = [
                    row for row in history
                    if int(row["goal_revision"]) == goal.revision
                    and row["plan_task_id"] == source_id
                    and row["reason"].startswith("model_review_repair:")
                ]
                if any(row["reason"] == reason for row in rounds):
                    if owns_transaction:
                        self.store._conn.execute("COMMIT")
                    return None
                if len(rounds) + 1 >= self.max_review_rounds:
                    raise _gs().TaskStoreError("model_review_round_limit")

                window = None
                if goal.window_id:
                    try:
                        window = self.control_store.get_window(goal.window_id)
                    except _gs().TaskStoreError:
                        window = None
                needed_retries = 2 if review_id is not None else 1
                if (
                    window is not None
                    and not window.continuous
                    and _gs()._routing_retries_spent(history) + needed_retries > window.max_retries
                ):
                    raise _gs().TaskStoreError("routing_retry_budget_exhausted")

                source_plan = planned.get(source_id)
                try:
                    base = self._approved_base(producer)
                except _gs().TaskStoreError:
                    base = head_sha
                repair_decision = None
                if self.task_resolver is not None and source_plan is not None:
                    repair_decision = self._resolve_with_review(source_plan, goal=goal)
                repair_executor = repair_decision["executor_kind"] if repair_decision else producer.executor_kind
                title = (
                    self._execution_title(goal, source_plan)
                    if source_plan is not None
                    else producer.title
                )
                idem = f"landing:{identity or goal.id}:head:{head_sha}:check:{check_name}:round:{len(rounds) + 1}"
                repair = self.store.create_task(
                    title=title,
                    repository=goal.repository,
                    executor_kind=repair_executor,
                    binding_ref=repair_decision["binding_ref"] if repair_decision else producer.binding_ref,
                    model_profile_ref="" if repair_decision else producer.model_profile_ref,
                    branch=base if repair_executor in {"codex", "claude_code"} else "",
                    permission_profile=producer.permission_profile,
                    policy_ref=producer.policy_ref,
                    idempotency_key=idem,
                )
                if repair_decision is not None:
                    self._record_model_selection(repair, repair_decision)
                if source_plan is not None and goal.artifact_digest:
                    _gs().freeze_contract(self.store, repair, goal=goal, plan_task=source_plan, base_commit=base)
                    _gs().freeze_handoff_contract(self.store, repair, goal=goal, plan_task=source_plan, base_commit=base)
                producer_identity = dict(accepted)
                nodeids = tuple(line for line in failed_lines if line.startswith("FAILED "))[:20]
                findings = [
                    {"severity": "high", "title": f"required check failed: {check_name}", "message": line}
                    for line in nodeids
                ] or [
                    {
                        "severity": "high",
                        "title": f"required check failed: {check_name}",
                        "message": f"CI check {check_name} failed on head {head_sha}",
                    }
                ]
                repair_doc = {
                    "review_task_id": review_task_id,
                    "findings": findings,
                    "producer": producer_identity,
                    "check_name": check_name,
                    "head_sha": head_sha,
                }
                repair_doc["review_digest"] = model_review.digest({"verdict": "REJECT", "findings": findings})
                self.store._bind_artifact_evidence(
                    repair.id,
                    category="ReviewRepair",
                    label=repair.execution_id,
                    document=repair_doc,
                )
                role = source_plan.agent_role if source_plan is not None else ""
                self.control_store.escalate_goal_task(
                    goal.id,
                    goal_revision=goal.revision,
                    plan_task_id=source_id,
                    from_task_id=producer.id,
                    to_task_id=repair.id,
                    from_role=role,
                    to_role=role,
                    reason=reason,
                )
                outcome = {
                    "plan_task_id": source_id,
                    "from_task_id": producer.id,
                    "to_task_id": repair.id,
                    "reason": reason,
                }
                if owns_transaction:
                    self.store._conn.execute("COMMIT")
            except BaseException:
                if owns_transaction:
                    self.store._conn.execute("ROLLBACK")
                raise
        self.control_store.refresh_goal_status(goal_id)
        return outcome

    def escalate_failed_tasks(self, goal_id: str) -> tuple[dict[str, Any], ...]:
        """Retry FAILED agent_team tasks by measured tier (legacy resolvers use roles).

        Only FAILED tasks escalate: BLOCKED (policy/blocker) and CANCELLED never do,
        and nothing escalates outside the Goal's still-active window. The failed task
        and its evidence stay in place; only the plan task's link moves on.
        """
        self._backoff_deadlines.pop(goal_id, None)
        earliest_delay: float | None = None
        if self.stop_if_source_closed(goal_id):
            return ()
        goal = self.control_store.get_goal(goal_id)
        research_base = self.research_source_base(goal)
        repairs = self._repair_rejected_reviews(goal_id)
        goal = self.control_store.get_goal(goal_id)
        if (goal.orchestration_mode != "agent_team" or not goal.window_id
                or (self.roster_resolver is None and self.task_resolver is None)):
            return repairs
        window = self.control_store.get_window(goal.window_id)
        if window.status != "ACTIVE" or not self.store._conn.execute(
                "SELECT 1 FROM platform_autonomous_windows WHERE id = ? AND julianday(starts_at) <= julianday('now') "
                "AND ((confirmation_mode='OWNER_WINDOW' AND expires_at='') OR julianday(expires_at)>julianday('now'))",
                (window.id,)).fetchone():
            return repairs
        history = self._escalations(goal_id)
        planned = {item.id: item for item in (self._normalize_task(raw, seq=seq) for seq, raw in enumerate(goal.tasks))}
        outcomes = list(repairs)
        self._prune_stall_routes(goal_id)
        if self.task_resolver is not None:
            outcomes.extend(self._reroute_quota_held(goal, planned))
            outcomes.extend(self._rebind_author_conflicted_reviews(goal, planned))
        for link in self.control_store.list_goal_tasks(goal_id):
            if link["status"] not in {"FAILED", "BLOCKED"} or int(link["goal_revision"]) != goal.revision:
                continue
            plan_task = planned.get(link["plan_task_id"])
            if plan_task is None or plan_task.validation_command_id:
                continue  # host validation is not model work; a stronger agent cannot fix it
            failed = self.store.get_task(link["task_id"])
            # Interrupted by the host (sleep, restart), not by the agent: retry in a new task.
            interrupted_dispatch = _gs()._interrupted_dispatch(self.store, failed)
            if interrupted_dispatch:
                self._settle_abandoned_local_executions(failed)
            interrupted_preparation = _gs()._interrupted_preparation(self.store, failed)
            # A reviewer call that ended with no reply retries like a host fault (#1618).
            no_reply = ((failed.status == "FAILED" and (failed.failure_classification or "")
                         == _gs().ABANDONED_NO_REPLY) or self._abandoned_review_recovery(failed))
            if failed.status == "BLOCKED" and not interrupted_preparation and not no_reply:
                continue  # other BLOCKED tasks are policy/blockers and never escalate
            if _gs()._explicit_cleanup_uncertainty(failed):
                continue
            if (failed.status == "FAILED" and failed.failure_classification == _gs().ORPHANED_PREPARATION
                    and not interrupted_preparation):
                # A restart-closed preparation that may still be live, called out, prepared a
                # worktree or accepted a checkpoint is never replaced automatically; it was
                # not the model's failure either, so it never routes as one.
                continue
            if self._stranded_operation_hold(failed):
                continue  # a redeploy-closed attempt's unresolved call is never retried under a new id
            if self._review_intent_hold(failed, plan_task):
                continue  # FAILED over an unresolved reviewer call never authorizes a second call
            from .contract_recovery import failed_snapshot, KINDS, FIXUP, record_attempt_disposition
            from .artifact_handoff import _load_evidence
            structured = _gs().functional_evidence(failed)
            all_results = [row for row in failed.evidence_refs if row.get("category") == "FunctionalValidation"]
            rows = [row for row in all_results if row.get("value") == failed.validation_output_digest]
            # A validation the host could not carry out itself (it prepared the wrong base, its
            # own observation failed) judged nothing. Its result can never verify, and skipping
            # it here parked the step forever with no event (#1525/#1551 goals, 2026-11-17/18).
            # It authorizes no fixup or tree reuse: the step retries fresh from its frozen base.
            cause = _gs()._attempt_failure_cause(failed) if failed.status == "FAILED" else ""
            host_side_failure = (failed.status == "FAILED"
                                 and failed.failure_classification == "deterministic_validation_failure"
                                 and bool(cause))
            if failed.status == "FAILED" and (
                    failed.failure_classification == "functional_check_not_run" or cause == "functional_check_not_run"):
                # #1505: runner missing / failed to start with 0 tests judged; park visibly without escalating.
                held = "automatic_retry_not_allowed:functional_check_not_run"
                if not any(e.type == "MODEL_SELECTION_FAILED" and e.metadata.get("reason") == held
                           for e in self.store.get_events(failed.id)):
                    self.store.add_event(
                        failed.id,
                        event_type="MODEL_SELECTION_FAILED",
                        title="Automatic retry not allowed",
                        description="Functional check could not run (missing or broken test runner). "
                                    "Fix the host environment and use Owner retry.",
                        metadata={"reason": held, "cause": "functional_check_not_run"},
                    )
                continue
            if (all_results and not host_side_failure
                    and (not rows or structured.get("result_digest") != failed.validation_output_digest)):
                continue
            miss = False
            if rows and not host_side_failure:
                try:
                    result = json.loads(rows[-1]["detail"])
                    miss = (structured.get("result_digest") == failed.validation_output_digest
                            and result.get("failure_kind") in KINDS)
                    if result.get("failure_kind") in KINDS and not miss:
                        continue
                    if result.get("failure_kind") == "check_timeout":
                        continue  # already re-run once on its explicit targets; never a capability signal
                except (ValueError, TypeError):
                    continue
            # The host stopped the agent (shutdown, closed console, stall with no output):
            # like provider overload it is neither the model's failure nor capability
            # evidence, so the same model resumes from the retained tree after a backoff.
            access = _gs().assistant_access_issue(failed.failure_classification, failed.failure_detail)
            host_failure = not access and not miss and cause in _gs().HOST_RETRY_CLASSES
            overloaded = not access and not miss and failed.status == "FAILED" and (host_failure or _gs().transient_overload(
                failed.failure_classification, failed.failure_detail))
            transient_reason = (f"{_gs().HOST_RETRY_REASON}:{cause}" if host_failure
                                else "transient_overload")
            from .quota_guard import LIVENESS_STALL_CLASSES
            # A broken upstream connection also moves to another binding at once.
            stalled = host_failure and (cause in LIVENESS_STALL_CLASSES or cause == _gs().UPSTREAM_CONNECTION)
            stall_route, stall_note = None, ""
            # One shared cap per plan step for every not-the-model's-fault retry (decision B).
            free_used = _gs()._free_retries_used(history, plan_task.id)
            # Continuous run: past the cap, provider/liveness failures wait and retry (#1553).
            patient = window.continuous and free_used >= _gs().MAX_TRANSIENT_RETRIES
            quota_failure = not access and not miss and cause == "quota_or_rate_limit"
            server_plumbing_failure = not miss and cause in _gs()._PLUMBING_RETAIN_CAUSES
            snapshot = None
            if (patient and not overloaded and not miss
                    and (((quota_failure or server_plumbing_failure) and failed.status == "FAILED")
                         or interrupted_dispatch or interrupted_preparation or no_reply)):
                # Quota answers and interrupted runs past the cap wait out the same doubling
                # backoff from the attempt's last update, so no failure that repeats in
                # seconds (e.g. a full disk at preparation) can retry on every tick.
                failed_at = _gs()._parse_utc(failed.updated_at)
                wait = _gs()._patient_backoff_seconds(free_used, quota_failure=quota_failure)
                now_wall = _gs().time.time()
                # The account reset after this refusal: its wait is over.
                released = (quota_failure and failed_at is not None and self.quota_reset_released is not None
                            and self.quota_reset_released(failed.binding_ref, failed_at,
                                                          _gs()._parse_utc(getattr(failed, "failure_reset_at", ""))))
                if not released and (failed_at is None or now_wall < failed_at + wait):
                    if failed_at is not None:
                        remaining = failed_at + wait - now_wall
                        earliest_delay = remaining if earliest_delay is None else min(earliest_delay, remaining)
                    continue  # wait, then route again; no budget spent
            if overloaded:
                transient = free_used
                if transient >= _gs().MAX_TRANSIENT_RETRIES and not patient:
                    overloaded = False  # persistent overload: ordinary routing may move on
                else:
                    failed_at = _gs()._parse_utc(failed.updated_at)
                    wait = _gs()._patient_backoff_seconds(transient, quota_failure=False)
                    now_wall = _gs().time.time()
                    in_backoff = failed_at is not None and now_wall < failed_at + wait
                    checked = self._stall_routes_checked
                    # Inside the free cap a stall may move to another binding at once (#1596).
                    # Past it (continuous run) every liveness class may move, but only once its
                    # backoff is over: a failure that repeats in seconds on each binding could
                    # otherwise bounce between bindings on every tick.
                    if ((stalled and not patient and (not in_backoff or failed.id not in checked))
                            or (patient and not in_backoff)):
                        # Another binding needs no backoff; look once on first sight and
                        # once more when the same-binding backoff is over. A found route
                        # is not remembered: if it is not taken now, the next tick looks again.
                        stall_route, stall_note = self._stall_reroute(plan_task, goal, planned, failed, history)
                        if stall_route is None:
                            checked[failed.id] = goal.id
                    if in_backoff and stall_route is None:
                        remaining = failed_at + wait - now_wall
                        earliest_delay = remaining if earliest_delay is None else min(earliest_delay, remaining)
                        continue  # backoff; a later tick retries without spending budget
                    if stalled or (patient and host_failure):
                        transient_reason = (f"{_gs().HOST_RETRY_REASON}:{cause}:"
                                            f"{_gs().STALL_REROUTED if stall_route is not None else _gs().STALL_NO_ALTERNATIVE}")
                    try:
                        from .contract_recovery import attempt_worktree, retain_interrupted_tree
                        worktree = attempt_worktree(self.store, failed)
                        if worktree is not None:
                            snapshot = retain_interrupted_tree(self.store, failed.id, worktree=worktree)
                    except (_gs().TaskStoreError, OSError, ValueError, RuntimeError, _gs().subprocess.SubprocessError):
                        snapshot = None  # retried from the approved base when the tree is unavailable
            if miss:
                if any(row["plan_task_id"] == plan_task.id and row.get("reason") == "contract_fixup" for row in history):
                    record_attempt_disposition(self.store, failed, reused=False, snapshot_digest="")
                    continue
                try:
                    root = _gs().resolve_repository_workspace(failed.repository).repo_dir
                    snapshot = failed_snapshot(failed, root=root)
                except (_gs().TaskStoreError, OSError, ValueError, RuntimeError, _gs().subprocess.SubprocessError):
                    continue
            model_review = _gs().model_review_input(failed)
            # Rejections belong to the verified repair loop above, including when
            # their evidence is invalid. An attempt without a verdict retries the
            # review itself and must never authorize a producer repair.
            if model_review and failed.failure_classification == "model_review_rejected":
                continue
            if model_review and failed.failure_classification == "review_not_independent":
                held = f"automatic_retry_not_allowed:{failed.failure_classification}"
                if not any(e.type == "MODEL_SELECTION_FAILED" and e.metadata.get("reason") == held
                           for e in self.store.get_events(failed.id)):
                    self.store.add_event(failed.id, event_type="MODEL_SELECTION_FAILED",
                                         title="Automatic retry not allowed",
                                         description="Review authorship could not be proved independent. "
                                                     "Correct its cause and use Owner retry.",
                                         metadata={"reason": held, "cause": cause})
                continue
            refusal = failed.failure_classification == "MODEL_REFUSED"
            # Durable executors store "MODEL_UNAVAILABLE:<marker>" (#1460).
            unavailable = (access == "model" or
                           (not access and (failed.failure_classification or "").split(":", 1)[0] == "MODEL_UNAVAILABLE"))
            interrupted = interrupted_dispatch or interrupted_preparation
            if (not miss and not overloaded and not model_review and not refusal and not unavailable
                    and not quota_failure and not interrupted and not host_failure
                    and failed.failure_classification != "server_session_error"
                    and (access or _gs()._NON_AGENT_FAILURE.search(failed.failure_classification or ""))):
                # Never retried automatically, but never silently either: the step says why it waits.
                held = f"automatic_retry_not_allowed:{failed.failure_classification}"
                if not any(e.type == "MODEL_SELECTION_FAILED" and e.metadata.get("reason") == held
                           for e in self.store.get_events(failed.id)):
                    self.store.add_event(failed.id, event_type="MODEL_SELECTION_FAILED",
                                         title="Automatic retry not allowed",
                                         description="This failure is not retried automatically. Correct its cause "
                                                     "and use Owner retry.",
                                         metadata={"reason": held, "cause": cause})
                continue
            reason = ("contract_fixup" if miss else transient_reason if overloaded
                      else f"{_gs().HOST_RETRY_REASON}:interrupted" if interrupted
                      else f"{_gs().HOST_RETRY_REASON}:{_gs().ABANDONED_NO_REPLY}" if no_reply
                      else f"failed:{failed.failure_classification or 'unknown'}")
            retry = {"plan_task_id": plan_task.id, "reason": reason, "cause": cause}
            kind = _gs()._retry_kind(retry)
            if kind == "plumbing" and cause == _gs().OWNER_WINDOW_POOL_MISROUTE and patient:
                # Preserve the original failure classification for profiles and historical
                # accounting. The settled step can retry after an Owner fixes the host or pool.
                reason = "host_retry_limit_reached"
                if not any(e.type == "MODEL_SELECTION_FAILED" and e.metadata.get("reason") == reason
                           for e in self.store.get_events(failed.id)):
                    self.store.add_event(failed.id, event_type="MODEL_SELECTION_FAILED", title="Host retry limit reached",
                                         description="Correct the host or binding pool and use Owner retry.",
                                         metadata={"reason": reason, "cause": cause, "free_retries_used": free_used})
                continue
            exempt = ((kind == "host" and window.continuous)
                      or (kind in {"host", "plumbing"} and free_used < _gs().MAX_TRANSIENT_RETRIES))
            if not exempt and _gs()._routing_retries_spent(history, patient=window.continuous) >= window.max_retries:
                record_attempt_disposition(self.store, failed, reused=False, snapshot_digest="")
                if refusal or unavailable:
                    self.store.block_model_selection(failed.id, decision={"reason": "routing_retry_budget_exhausted",
                        "attempt_classification": failed.failure_classification})
                    self.control_store.refresh_goal_status(goal_id)
                break  # routing retries also remain inside the Owner's window budget
            previous = [row for row in history if row["plan_task_id"] == plan_task.id]
            role = previous[-1]["to_role"] if previous else (plan_task.agent_role or _gs().DEFAULT_AGENT_ROLE)
            decision = None
            if overloaded and stall_route is not None:
                # A stall: the retained tree continues on the eligible binding the router chose (#1596).
                decision = stall_route
                target = (role, decision["executor_kind"], decision["binding_ref"])
            elif miss or overloaded or interrupted_preparation or (no_reply and self.task_resolver is None):
                # Contract misses, provider overload and a preparation the host broke are
                # not capability failures: the same model retries, never a weaker one.
                target = (role, failed.executor_kind, failed.binding_ref)
            elif self.task_resolver is not None:
                # Compare with the tier actually selected for this attempt, rather
                # than a tier that fresh failure evidence may already have lowered.
                selected = next((event.metadata for event in reversed(self.store.get_events(failed.id))
                                 if event.type == "MODEL_SELECTED"), {})
                failed_tier = selected.get("tier")
                if type(failed_tier) is not int or not 1 <= failed_tier <= 5:
                    failed_tier = None
                refused_models = []
                attempt_ids = [row["from_task_id"] for row in previous] + [failed.id]
                for attempt_id in attempt_ids:
                    attempt = self.store.get_task(attempt_id)
                    events = self.store.get_events(attempt_id)
                    if attempt.failure_classification != "MODEL_REFUSED" and not any(e.type == "MODEL_REFUSED" for e in events):
                        continue
                    for event in events:
                        if event.type == "MODEL_SELECTED":
                            model = event.metadata.get("model_id") or next((row.get("model_id")
                                for row in event.metadata.get("candidates", ())
                                if row.get("binding_id") == attempt.binding_ref), None)
                            if model:
                                refused_models.append(model)
                # A channel fault (rate limit, quota answer, broken route) is no capability
                # evidence (#1533): it routes like a fresh selection at the task's own floor,
                # avoiding the faulted binding and the step's stalled ones without excluding
                # them, never as a capability retry that must reach a higher or proven tier.
                from .artifact_handoff import _review_identity
                from .quota_guard import is_stall_outcome
                is_review_step = _review_identity(plan_task.kind, getattr(plan_task, "agent_role", ""))
                channel_fault = kind != "model" and not (refusal or refused_models or unavailable or no_reply)
                review_stall_retry = (
                    is_review_step
                    and (no_reply or is_stall_outcome(failed.failure_classification, kind="review"))
                )
                prior_failed_reviewers = self._prior_failed_review_bindings(plan_task, goal.revision, history)
                avoid = {}
                if channel_fault or review_stall_retry:
                    stalled_refs, earlier = self._stalled_step_bindings(plan_task.id, history)
                    no_change = self._no_change_step_bindings(plan_task.id, goal.revision, history, earlier)
                    avoid = {"avoid_bindings": tuple(dict.fromkeys([
                        failed.binding_ref, *stalled_refs, *prior_failed_reviewers, *no_change,
                    ])), "stall_tier": plan_task.difficulty}
                elif is_review_step:
                    stalled_refs, _ = self._stalled_step_bindings(plan_task.id, history)
                    avoid_refs = tuple(dict.fromkeys([
                        *([failed.binding_ref] if unavailable else ()),
                        *stalled_refs,
                        *prior_failed_reviewers,
                    ]))
                    if avoid_refs:
                        if unavailable or refusal or refused_models:
                            avoid = {"avoid_bindings": avoid_refs, "stall_tier": plan_task.difficulty}
                        else:
                            avoid = {"avoid_bindings": avoid_refs, "stall_floor_bindings": ()}
                try:
                    retry_args = {"refused_models": refused_models} if refused_models else {}
                    retry_args.update(self._review_authors(plan_task, goal, planned))
                    # Non-model and review-stall failures avoid earlier faulted reviewers at the
                    # task's own floor rather than bouncing back via higher-tier escalation (#1937).
                    decision = self._resolve_with_review(plan_task, goal=goal,
                                                  failed_binding="" if (refusal or refused_models or unavailable
                                                                        or no_reply or channel_fault or review_stall_retry)
                                                  else failed.binding_ref,
                                                  failed_tier=failed_tier if kind == "model" and not unavailable and not review_stall_retry else 0,
                                                  **avoid, **retry_args)
                except _gs().TaskStoreError as exc:
                    if str(exc) == "review_not_independent":
                        self.store.block_model_selection(failed.id, decision=getattr(exc, "decision", {"reason": str(exc)}))
                        self.control_store.refresh_goal_status(goal_id)
                        continue
                    if refusal and str(exc) in {"no_willing_model", "pinned_model_unavailable", "no_runnable_model"}:
                        self.store.block_refused_task(failed.id, refusals=refused_models, decision=getattr(exc, "decision", None))
                        self.control_store.refresh_goal_status(goal_id)
                        continue
                    if unavailable:
                        self.store.block_model_selection(failed.id, decision=getattr(exc, "decision", {"reason": str(exc)}))
                        self.control_store.refresh_goal_status(goal_id)
                        continue
                    events = self.store.get_events(failed.id)
                    last = next((e for e in reversed(events) if e.type == "MODEL_SELECTION_FAILED"), None)
                    if last is None or last.metadata.get("reason") != str(exc):
                        # Record once per failure reason so repeated sweeps do not spam events or
                        # bump tasks.updated_at and defeat _sweep_escalations' repeat interval.
                        self.store.add_event(failed.id, event_type="MODEL_SELECTION_FAILED",
                                             title="Escalation model selection failed",
                                             description=str(exc), metadata={"reason": str(exc)})
                    continue
                target = (role, decision["executor_kind"], decision["binding_ref"])
            elif refusal:
                continue  # legacy role-only routing has no refusal evidence
            elif quota_failure:
                # The account was out of quota, not the agent out of skill: the same role moves to the
                # stand-in the quota guard now picks, never up the ladder. No stand-in: stays BLOCKED.
                try:
                    executor_kind, binding_ref = self.roster_resolver(role)
                except _gs().TaskStoreError:
                    continue
                if binding_ref == failed.binding_ref:
                    continue
                target = (role, executor_kind, binding_ref)
            else:
                target = self._stronger_route(role, failed.binding_ref)
            if (target is None and failed.failure_classification == "deterministic_validation_failure"
                    and not any(str(row.get("reason", "")).startswith("failed:deterministic_validation_failure")
                                and row.get("from_role") == row.get("to_role") for row in previous)):
                # No stronger agent: the same one retries once, now seeing which checks failed
                # (functional_feedback reaches it through the context packet).
                target = (role, failed.executor_kind, failed.binding_ref)
            if target is None:
                continue  # no stronger distinct agent: the Goal stays BLOCKED for the Owner
            next_role, executor_kind, binding_ref = target
            # Router avoidance is a preference. Never spend a retry on a denied
            # binding, even after another route failed or the cache expired.
            if ((access and binding_ref == failed.binding_ref)
                    or (previous and self.control_store.denied_step_binding(failed.id, binding_ref))):
                if failed.status == "FAILED":
                    self.store.block_model_selection(failed.id, decision={
                        "reason": "assistant_binding_unavailable", "attempt_classification": failed.failure_classification})
                    self.control_store.refresh_goal_status(goal_id)
                continue
            step = len(previous) + 1
            native = executor_kind in {"codex", "claude_code"}
            try:
                base = self._approved_base(failed)
            except _gs().TaskStoreError:
                continue
            if not base and native:
                # The approved plan pinned no base (no checks, no handoff, no native
                # agent), so the failed attempt itself ran against the live HEAD.
                base = _gs().repository_base(goal.repository)
            retained = (
                self._retain_recoverable_snapshot(failed)
                if (not miss and not overloaded and not model_review
                    # A wall-clock cut is not the model's failure: the next attempt continues
                    # its tree instead of redoing the work (#1584: 49 calls discarded, 2026-11-28).
                    and (quota_failure or cause in _gs()._PLUMBING_RETAIN_CAUSES or cause == "wall_timeout"))
                else None
            )
            if not miss and not (overloaded and snapshot is not None) and retained is None:
                record_attempt_disposition(self.store, failed, reused=False, snapshot_digest="")
            task = self.store.create_task(
                title=self._execution_title(goal, plan_task), repository=goal.repository,
                executor_kind=executor_kind, binding_ref=binding_ref,
                branch=base if research_base or native or miss or overloaded or retained is not None else "",
                permission_profile="AUTONOMOUS_WINDOW", policy_ref=window.policy_id,
                idempotency_key=f"goal:{goal.id}:r{goal.revision}:{plan_task.id}:e{step}",
                orchestration_mode="single",
            )
            if decision is None and (miss or overloaded):
                # The same binding retries: carry its selection evidence (context window,
                # context need, reservation) so the model-specific context check still applies.
                decision = next((event.metadata for event in reversed(self.store.get_events(failed.id))
                                 if event.type == "MODEL_SELECTED"
                                 and event.metadata.get("binding_ref") == failed.binding_ref), None)
            if decision is not None:
                self._record_model_selection(task, decision)
            _gs().freeze_contract(self.store, task, goal=goal, plan_task=plan_task, base_commit=base)
            _gs().freeze_required_artifacts(self.store, task, goal=goal, plan_task=plan_task)
            _gs().freeze_handoff_contract(self.store, task, goal=goal, plan_task=plan_task, base_commit=base)
            from .artifact_handoff import _load_evidence
            repair = _load_evidence(failed, "ReviewRepair", failed.execution_id)
            if repair is not None:
                self.store._bind_artifact_evidence(task.id, category="ReviewRepair", label=task.execution_id,
                                                 document=repair)
            if retained is not None:
                from .functional_validation import digest
                rerouted = binding_ref != failed.binding_ref or executor_kind != failed.executor_kind
                self.store._bind_artifact_evidence(task.id, category=FIXUP, label=task.execution_id,
                    document={"task_id": task.id, "execution_id": task.execution_id,
                              "source_task_id": failed.id, "snapshot_digest": digest(retained),
                              "feedback": retained["feedback"], "rerouted": rerouted})
                record_attempt_disposition(self.store, failed, reused=True, snapshot_digest=digest(retained))
                self.store.add_event(task.id, event_type="VALIDATED", title="Retry with retained workspace changes",
                                     description=retained["feedback"],
                                     metadata={"source_task_id": failed.id, "rerouted": rerouted})
            if overloaded and snapshot is not None:
                from .functional_validation import digest
                self.store._bind_artifact_evidence(task.id, category=FIXUP, label=task.execution_id,
                    document={"task_id": task.id, "execution_id": task.execution_id,
                              "source_task_id": failed.id, "snapshot_digest": digest(snapshot),
                              "feedback": snapshot["feedback"],
                              # The router moved this cut-off tree to another binding on purpose;
                              # restore accepts the binding change only when this says so.
                              "rerouted": stall_route is not None})
                record_attempt_disposition(self.store, failed, reused=True, snapshot_digest=digest(snapshot))
            if overloaded:
                # Events reach the context packet; evidence detail does not.
                feedback = ("The machine stopped your previous attempt (shutdown or closed console)"
                         if cause == _gs().EXECUTOR_TERMINATED
                         else "The host was redeployed while your previous attempt ran"
                         if cause == _gs().HOST_VERSION_CHANGED
                         else "The connection to the model provider failed" if cause == _gs().UPSTREAM_CONNECTION
                         else "Your previous attempt stopped producing output" if host_failure
                         else "The provider was at capacity")
                if stalled:
                    # The status says where the stalled step went and why (#1596).
                    verb, noun = (("lost its upstream connection", "a connection failure")
                                  if cause == _gs().UPSTREAM_CONNECTION else ("stalled", "a stall"))
                    self.store.add_event(
                        task.id, event_type="VALIDATED",
                        title=(f"Retry on another binding after {noun}" if stall_route is not None
                               else f"Retry on the same binding after {noun}"),
                        description=(f"{failed.binding_ref} {verb}; retrying on {binding_ref}"
                                     if stall_route is not None else
                                     f"{failed.binding_ref} {verb} and no other binding is eligible "
                                     f"({stall_note}); retrying it after backoff"),
                        metadata={"source_task_id": failed.id, "from_binding": failed.binding_ref,
                                  "binding_ref": binding_ref, "liveness_detail": stall_note,
                                  "liveness_retry": _gs().STALL_REROUTED if stall_route is not None
                                  else _gs().STALL_NO_ALTERNATIVE})
                self.store.add_event(task.id, event_type="VALIDATED",
                                     title="Retry after an upstream connection failure" if cause == _gs().UPSTREAM_CONNECTION
                                     else "Retry after the agent was stopped" if host_failure
                                     else "Retry after provider overload",
                                     description=(snapshot["feedback"] if snapshot is not None else
                                                  feedback + "; your previous attempt was cut "
                                                  "off and is not available. Start from the approved base."),
                                     metadata={"source_task_id": failed.id})
            if miss:
                from .functional_validation import digest
                self.store._bind_artifact_evidence(task.id, category=FIXUP, label=task.execution_id,
                    document={"task_id": task.id, "execution_id": task.execution_id,
                              "source_task_id": failed.id, "snapshot_digest": digest(snapshot),
                              "feedback": snapshot["feedback"]})
                self.store.add_event(task.id, event_type="VALIDATED", title="Contract fix-up required",
                                     description=snapshot["feedback"], metadata={"source_task_id": failed.id})
                record_attempt_disposition(self.store, failed, reused=True, snapshot_digest=digest(snapshot))
            self.control_store.escalate_goal_task(
                goal.id, goal_revision=goal.revision, plan_task_id=plan_task.id, from_task_id=failed.id,
                to_task_id=task.id, from_role=role, to_role=next_role, reason=reason)
            history = (*history, {**retry, "from_task_id": failed.id, "from_role": role, "to_role": next_role})
            outcomes.append({"plan_task_id": plan_task.id, "from_task_id": failed.id, "to_task_id": task.id,
                             "from_role": role, "to_role": next_role, "step": step, "reason": reason})
        if earliest_delay is not None:
            deadlines = self._backoff_deadlines
            while len(deadlines) >= _gs().STALL_ROUTES_CHECKED_LIMIT and goal_id not in deadlines:
                del deadlines[next(iter(deadlines))]
            deadlines[goal_id] = max(0.0, earliest_delay)
        if outcomes:
            self.control_store.refresh_goal_status(goal_id)
        return tuple(outcomes)
