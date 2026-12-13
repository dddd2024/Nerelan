"""Durable publication and independent review orchestration.

Claims record intent. Bounded ticks enforce review, current checks, Ready
and pre-merge verdict transitions against current external observations.
"""
from __future__ import annotations

import json
from typing import Any, Callable

from .autonomy import AutonomyService
from .control_store import OWNER_LANDING_CAPABILITY, PlatformControlStore, ReviewRecovery
from .github_adapter import LandingGitHubAdapter
from .run_store import TaskStoreError
from . import artifact_handoff as artifacts, model_review


RED_MAIN_RECHECK_MS = 5 * 60_000


def matching_review_draft(state, observed, heads):
    """Recovery may only write to the known same-repository goal Draft."""
    from .publication_controller import PublicationController
    repository = state.get("repository")
    goal_id = state.get("goal_id")
    return bool(repository and goal_id and observed.get("state") == "OPEN"
                and observed.get("draft") is True and observed.get("merged") is False
                and observed.get("repository") == observed.get("head_repository") == repository
                and observed.get("base_branch") == "main"
                and observed.get("head_branch") == "nerelan/" + PublicationController._safe_slug(goal_id)
                and observed.get("head_sha") in heads)


R2_PATH_PATTERNS = (
    "AGENTS.md", "docs/agents/*", ".github/workflows/*", "reverse_agent/landing_review.py",
    "requirements*.txt", "pyproject.toml", "frontend/package.json", "frontend/package-lock.json",
)

RESOLVE_MARKER = "Nerelan-Operation: "


def _plain(text: str) -> str:
    """One line of plain text the gate accepts: no backtick, tilde fence, angle bracket
    or quote line, so model-written findings can never void the resolution."""
    flat = " ".join(str(text).split())
    return flat.replace("`", "'").replace("~~~", "-").replace("<", "(").replace(">", ")")


def merge_confirmed(pr):
    """The PR's merge commit is on main (main may have moved past it since)."""
    return bool(pr.get("merged") and pr.get("merge_commit")
                and pr.get("merge_on_main", pr["main_sha"] == pr["merge_commit"]))


class PlannedReviewLinkError(TaskStoreError):
    """The producer cannot enter the automatic review flow at this revision."""


def planned_review_binding(control_store: PlatformControlStore, goal: Any, task_id: str) -> tuple[str, str]:
    """Return the producer slot and its one linked, explicitly planned reviewer."""
    links = {row["plan_task_id"]: row for row in control_store.list_goal_tasks(goal.id)
             if row["goal_revision"] == goal.revision}
    source = next((key for key, row in links.items() if row["task_id"] == task_id), None)
    reviews = [raw for raw in goal.tasks if raw.get("kind") == "review"
               and raw.get("artifact_input") == {"plan_task_id": source}]
    if source is None or len(reviews) != 1:
        raise PlannedReviewLinkError("landing_requires_one_planned_review")
    review_link = links.get(reviews[0]["id"])
    if not review_link:
        raise PlannedReviewLinkError("landing_review_task_unlinked")
    return source, review_link["task_id"]


class LandingLoopController:
    def __init__(self, *, control_store: PlatformControlStore,
                 autonomy: AutonomyService, github: LandingGitHubAdapter, owner_decisions=None,
                 goals=None,
                 source_issue_closed: Callable[..., bool] | None = None,
                 require_conflict_source_open: Callable[[str], None] | None = None) -> None:
        self.control_store = control_store
        self.autonomy = autonomy
        self.github = github
        self.goals = goals
        self.owner_decisions = owner_decisions or (lambda state: ())
        self.source_issue_closed = source_issue_closed
        self.require_conflict_source_open = require_conflict_source_open

    def _source_closed(self, goal_id: str, *, fresh: bool = False) -> bool:
        return (self.control_store.get_goal(goal_id).status == "SUPERSEDED"
                or (self.source_issue_closed is not None and self.source_issue_closed(goal_id, fresh=fresh)))

    def _require_source_before_write(self, state: dict[str, Any], operation: str,
                                     claim: str, *, fresh: bool = False) -> None:
        # The caller owns the claim and has not invoked its write yet.
        goal_id = state["goal_id"]
        closed = (self._source_closed(goal_id, fresh=True) if fresh
                  else self.control_store.get_goal(goal_id).status == "SUPERSEDED")
        if closed:
            self.control_store.record_landing_outcome(
                state["identity"], operation, claim, outcome="ABSENT",
                evidence={"reason": "goal_source_issue_closed_before_write", "head": state["head_sha"]},
            )
            raise TaskStoreError("goal_source_issue_closed")

    def publish_and_review(self, task_id: str, *, window_id: str,
                           publication, goals, execution, workspace_root: str, recovery=None, repair_of=None):
        """Advance one linked validate-only review using its routed executor.

        Task execution and repair admission remain owned by GoalService and the
        durable execution service, including their existing window budgets.
        """
        store = self.control_store.task_store
        goal_id = self.control_store.goal_id_for_task(task_id)
        self.control_store.require_github_goal(goal_id)
        goal = self.control_store.get_goal(goal_id)
        if goal.window_id != window_id:
            raise TaskStoreError("publication_window_mismatch")
        # Reject steps that cannot enter automatic review before they advance the
        # shared PR branch. Repairs may relink the reviewer after publication.
        source, review_task_id = planned_review_binding(self.control_store, goal, task_id)
        if recovery is not None:
            self.control_store.require_unposted_review(recovery)
        if repair_of is not None and self.control_store.landing_progress(goal_id) != repair_of:
            raise TaskStoreError("landing_recovery_state_changed")
        record = publication.publish_artifact(task_id, window_id=window_id, goal_id=goal_id,
                                              recovery=recovery, repair_of=repair_of)
        producer = store.get_task(task_id)
        if (recovery is None and repair_of is None
                and artifacts._load_evidence(producer, "ReviewRepair", producer.execution_id) is not None):
            goals._repair_rejected_reviews(goal_id)
            source, review_task_id = planned_review_binding(self.control_store, goal, task_id)
        review = store.get_task(review_task_id)
        if not artifacts.model_review_input(review):
            raise TaskStoreError("landing_requires_validate_only_review")
        accepted = artifacts._load_evidence(store.get_task(task_id), artifacts.ACCEPTED_CATEGORY,
            store.get_task(task_id).execution_id)
        if not accepted or accepted["commit"] != record.commit_sha:
            raise TaskStoreError("landing_review_head_mismatch")
        history = self.control_store.list_task_escalations(goal_id)
        review_round = 1 + sum(row["goal_revision"] == goal.revision
            and row["plan_task_id"] == source and row["reason"].startswith("model_review_repair:")
            for row in history)
        if recovery is not None:
            if (recovery["goal_id"] != goal_id or recovery["pr_number"] != record.pr_number
                    or recovery["head_sha"] != record.commit_sha or recovery["review_round"] != review_round
                    or (review.status != "READY_FOR_REVIEW" and not (
                        review.status == "FAILED" and review.failure_classification == "model_review_rejected"))):
                raise TaskStoreError("landing_recovery_state_changed")
            state = recovery
        else:
            if repair_of is not None and (self.control_store.landing_progress(goal_id) != repair_of
                    or repair_of["pr_number"] != record.pr_number or review.status != "READY_FOR_REVIEW"):
                raise TaskStoreError("landing_recovery_state_changed")
            state = self.control_store.ensure_landing(repository=goal.repository, goal_id=goal_id,
                pr_number=record.pr_number, head_sha=record.commit_sha, review_round=review_round)
            if state["phase"] != "PENDING":
                raise TaskStoreError("landing_recovery_state_changed")
        if review_round > goals.max_review_rounds:
            if recovery is None:
                self.control_store.schedule_landing(state["identity"], expected_phase=state["phase"], phase="BLOCKED")
            raise TaskStoreError("model_review_round_limit")
        # The task's binding is the router's selected executor. Never construct a
        # preferred executor here; durable execution includes the host relay path.
        if recovery is None:
            state = self.control_store.schedule_landing(state["identity"], expected_phase=state["phase"], phase="WAITING")
        if not any(row.get("category") == model_review.CATEGORY and row.get("label") == review.execution_id
                   for row in review.evidence_refs):
            if recovery is not None or repair_of is not None:
                raise TaskStoreError("model_review_evidence_required")
            from .unattended_coordinator import UnattendedCoordinator
            coordinator = UnattendedCoordinator(store=store, control_store=self.control_store,
                autonomy=self.autonomy, router=getattr(execution, "router", None),
                workspace_root=workspace_root, owner="landing-review-" + state["identity"],
                task_executor=lambda task_id: execution.execute_durable_single(
                    task_id=task_id, workspace_root=workspace_root))
            try:
                if not self.autonomy.authorize(window_id=window_id, operation="validate_task",
                        repository=goal.repository, subject_id=review.id, input_payload=state):
                    raise TaskStoreError("review_denied_by_window")
                epoch, _ = self.control_store.claim_task(window_id=window_id,
                    task_id=review.id, owner=coordinator.owner, lease_ms=coordinator.claim_lease_ms)
            except TaskStoreError as exc:
                store.add_event(review.id, event_type="EXECUTOR_PROGRESS", title="Landing review parked",
                    metadata={"reason": str(exc), "landing_identity": state["identity"]})
                return self.control_store.schedule_landing(state["identity"], expected_phase="WAITING", phase="BLOCKED")
            outcome = coordinator._execute_with_claim_renewal(window_id, review.id, epoch)
            self.control_store.complete_task_claim(window_id=window_id, task_id=review.id,
                owner=coordinator.owner, epoch=epoch,
                result=getattr(outcome, "failure_classification", "") or "review_execution_finished")
            self.control_store.refresh_goal_status(goal_id)
            completed = store.get_task(review.id)
            if not any(row.get("category") == model_review.CATEGORY and row.get("label") == completed.execution_id
                       for row in completed.evidence_refs):
                reason = getattr(outcome, "failure_classification", "") or "model_review_evidence_required"
                store.add_event(review.id, event_type="EXECUTOR_PROGRESS", title="Landing review parked",
                    metadata={"reason": reason, "landing_identity": state["identity"]})
                return self.control_store.schedule_landing(state["identity"], expected_phase="WAITING", phase="BLOCKED")
        retained = ReviewRecovery(state, record, review) if recovery is not None or repair_of is not None else None
        comment = self.post_review(state["identity"], review.id, window_id=window_id, recovery=retained)
        if not comment or comment["status"] != "SUCCEEDED":
            return self.control_store.get_landing(state["identity"])
        current = store.get_task(review.id)
        evidence_row = next(row for row in current.evidence_refs if row.get("category") == model_review.CATEGORY)
        if model_review.gate_decision(json.loads(evidence_row["detail"])["result"]) == "REJECT":
            goals._repair_rejected_reviews(goal_id)
            if store.get_task(review.id).status == "BLOCKED":
                if hasattr(publication, "sync_round_limit_body"):
                    publication.sync_round_limit_body(task_id, goal_id=goal_id)
                self.control_store.schedule_landing(state["identity"], expected_phase="WAITING", phase="BLOCKED")
        return self.control_store.get_landing(state["identity"])

    def post_review(self, identity: str, review_task_id: str, *, window_id: str,
                    recovery: ReviewRecovery | None = None):
        """Only host-verified retained evidence may produce a trusted marker.

        Model text stays in local evidence, never in a trusted GitHub comment.
        Reconcile the durable claim before any retry, including after a crash
        between remote creation and local receipt completion.
        """
        state = self.control_store.get_landing(identity)
        self._authorize(state, window_id, "review_comment")
        store = self.control_store.task_store
        task = store.get_task(review_task_id)
        binding = artifacts.bind_consumer_input(store, task.id, allow_create=False)
        if (binding["goal_id"] != state["goal_id"]
                or binding["producer"]["commit"] != state["head_sha"]):
            raise TaskStoreError("landing_review_head_mismatch")
        rows = [row for row in task.evidence_refs if row.get("category") == model_review.CATEGORY
                and row.get("label") == task.execution_id]
        if len(rows) != 1:
            raise TaskStoreError("model_review_evidence_required")
        run = store._get_durable_run(json.loads(rows[0]["detail"])["run_id"])
        evidence = model_review.verified_evidence(store, task, run, require_accept=False)
        if ("conflict_merge" in binding and model_review.gate_decision(evidence["result"]) == "ACCEPT"
                and task.status != "READY_FOR_REVIEW"):
            raise TaskStoreError("conflict_merge_review_checks_pending")
        pending = store._conn.execute("SELECT * FROM platform_coordinator_claims WHERE task_id=? AND window_id=? AND status='ACTIVE'",
            (task.id, window_id)).fetchone()
        if (pending is not None and pending["owner"] == "landing-review-" + identity
                and (task.status == "READY_FOR_REVIEW" or task.status == "FAILED"
                     and task.failure_classification == "model_review_rejected")):
            self.control_store.complete_task_claim(window_id=window_id, task_id=task.id,
                owner=pending["owner"], epoch=pending["epoch"], result="retained_review_reconciled")
        if evidence["head"] != state["head_sha"]:
            raise TaskStoreError("landing_review_head_mismatch")
        observed = self.github.observe_pr(state)
        if observed.get("head_sha") != state["head_sha"]:
            raise TaskStoreError("landing_review_stale_head")
        if recovery is not None:
            self.control_store.require_unposted_review(recovery.landing)
            if not matching_review_draft(state, observed, (state["head_sha"],)):
                raise TaskStoreError("publication_pr_head_or_draft_mismatch")
        claim = self.control_store.landing_operation(identity, "review_comment")
        if claim is not None:
            resolved = self.reconcile(identity, "review_comment", window_id=window_id)
            if resolved["status"] != "ABSENT":
                return resolved
        if self._source_closed(state["goal_id"], fresh=True):
            raise TaskStoreError("goal_source_issue_closed")
        claim_id = self.claim(identity, "review_comment", window_id=window_id, review_recovery=recovery)
        if not claim_id:
            return self.control_store.landing_operation(identity, "review_comment")
        result = evidence["result"]
        decision = model_review.gate_decision(result)
        blocking_count = len(model_review.blocking_findings(result))
        advisory_count = len(model_review.advisory_findings(result))
        # Every byte is host-generated, so credentials and trusted markers in
        # model findings cannot be laundered through the host's GitHub identity.
        body = (f"Independent review: raw_verdict={result['verdict']}, gate_decision={decision} "
                f"({blocking_count} blocking, {advisory_count} advisory findings).\n"
                f"<!-- nerelan-operation:{claim_id} -->\n"
                f"Nerelan-Review: {decision} {state['head_sha']}")
        if recovery is not None:
            self._guard_review_write(recovery, claim_id, window_id)
        else:
            self._require_source_before_write(state, "review_comment", claim_id)
        self.github.post_review_comment(state, claim_id, body)
        receipt = self.reconcile(identity, "review_comment", window_id=window_id)
        if receipt["status"] == "SUCCEEDED" and decision == "ACCEPT":
            # The ACCEPT is already durable; a failed resolution must never turn
            # this call into a failure a caller might retry. The tick retries it.
            self._resolve_quietly(identity, window_id=window_id)
        return receipt

    def _guard_review_write(self, recovery: ReviewRecovery, claim: str, window_id: str) -> None:
        state = recovery.landing
        try:
            self._require_source_before_write(state, "review_comment", claim, fresh=True)
            if not matching_review_draft(state, self.github.observe_pr(state), (state["head_sha"],)):
                raise TaskStoreError("publication_pr_head_or_draft_mismatch")
            self._authorize(state, window_id, "review_comment", record_receipt=False)
            self.control_store.require_review_write(recovery, claim, window_id)
        except Exception:
            # This guard owns a claim, but the remote write has not been invoked.
            op = self.control_store.landing_operation(state["identity"], "review_comment")
            if op and op["claim_id"] == claim and op["status"] == "CLAIMED":
                self.control_store.record_landing_outcome(state["identity"], "review_comment", claim,
                    outcome="ABSENT", evidence={"reason": "review_preflight_failed", "head": state["head_sha"]})
            raise

    def _resolve_quietly(self, identity: str, *, window_id: str) -> dict[str, Any] | None:
        from .github_adapter import GitHubAdapterError
        try:
            return self.resolve_prior_rejects(identity, window_id=window_id)
        except (TaskStoreError, GitHubAdapterError, OSError, ValueError, TimeoutError, KeyError):
            return None

    def _verified_repair(self, state: dict[str, Any]) -> dict[str, Any] | None:
        """The producer whose accepted, functionally verified artifact is this PR's head.

        ``superseded`` holds the accepted commits of the tasks it repaired, reached
        only through ``model_review_repair`` escalations of the same goal: the
        earlier heads of this repair chain, and nothing else.
        """
        from . import functional_validation as functional
        store = self.control_store
        escalations = store.list_task_escalations(state["goal_id"])
        task_ids = [row["task_id"] for row in store.list_goal_tasks(state["goal_id"])]
        task_ids += [row["from_task_id"] for row in escalations
                     if row.get("from_task_id") and row["from_task_id"] not in task_ids]
        repaired_from = {row["to_task_id"]: row["from_task_id"] for row in escalations
                         if str(row.get("reason", "")).startswith("model_review_repair:")}

        def accepted_commit(task):
            accepted = artifacts._load_evidence(task, artifacts.ACCEPTED_CATEGORY, task.execution_id)
            return (accepted or {}).get("commit")

        for task_id in task_ids:
            try:
                task = store.task_store.get_task(task_id)
            except TaskStoreError:
                continue
            record = store.get_publication(task.id)
            if not record or record.pr_number != state["pr_number"] or record.commit_sha != state["head_sha"]:
                continue
            proof = functional.functional_evidence(task)
            if (accepted_commit(task) != state["head_sha"]
                    or proof.get("verified") is not True or proof.get("status") != "VERIFIED"):
                continue
            superseded, seen, current = set(), {task.id}, task.id
            while current in repaired_from and repaired_from[current] not in seen:
                current = repaired_from[current]
                seen.add(current)
                try:
                    commit = accepted_commit(store.task_store.get_task(current))
                except TaskStoreError:
                    continue
                if commit and commit != state["head_sha"]:
                    superseded.add(commit)
            # The findings the fresh review of this head was given, keyed by the commit they
            # were raised on: only the immediately repaired head (#1924 review). Findings of
            # older rounds never reached that reviewer, so they cannot be shown resolved here.
            repair_doc = artifacts._load_evidence(task, "ReviewRepair", task.execution_id)
            reviewed: dict[str, list[dict[str, Any]]] = {}
            if isinstance(repair_doc, dict) and isinstance(repair_doc.get("producer"), dict):
                prior = str(repair_doc["producer"].get("commit") or "").lower()
                findings = [f for f in repair_doc.get("findings") or () if isinstance(f, dict)]
                if prior and prior != state["head_sha"] and findings:
                    reviewed[prior] = findings
            return {"task_id": task.id, "checks": len(proof.get("checks") or ()),
                    "result_digest": proof.get("result_digest", ""), "superseded": superseded,
                    "reviewed_findings": reviewed}
        return None

    def _host_verdicts(self, state: dict[str, Any], comments: list[dict[str, Any]]) -> list[tuple[int, str, str, str]]:
        """(index, created_at, decision, sha) of verdicts this host posted for this PR's landing heads.

        A comment counts only when the adapter attributes it to the host's own
        authenticated account, it carries the marker of exactly one review_comment
        claim this store reconciled as SUCCEEDED for a landing of the same goal and
        PR, and its verdict line names that landing's head.
        """
        from reverse_agent.landing_review import TRUSTED_ASSOCIATIONS, VERDICT_RE, _lines
        rows = self.control_store._conn.execute(
            "SELECT l.head_sha, r.claim_id FROM platform_landing_state l JOIN platform_landing_receipts r "
            "ON r.identity = l.identity WHERE l.repository=? AND l.goal_id=? AND l.pr_number=? "
            "AND r.operation='review_comment' AND r.outcome='SUCCEEDED'",
            (state["repository"], state["goal_id"], state["pr_number"])).fetchall()
        heads = {row["claim_id"]: row["head_sha"] for row in rows}
        found = []
        # Each host claim posts exactly one comment. A marker seen in more than
        # one entry (in any field of any author) means a copy exists, and a copy
        # cannot be told from the original: no entry with that claim is the host's.
        copied = {claim for claim in heads
                  if sum(f"<!-- nerelan-operation:{claim} -->" in (c.get("body") or "") for c in comments) > 1}
        for index, comment in enumerate(comments):
            body = comment.get("body") or ""
            if any(f"<!-- nerelan-operation:{claim} -->" in body for claim in copied):
                continue
            if (comment.get("host") is not True or comment.get("dismissed")
                    or comment.get("association") not in TRUSTED_ASSOCIATIONS or not comment.get("created_at")):
                continue
            claims = [claim for claim in heads if f"<!-- nerelan-operation:{claim} -->" in body]
            verdicts = VERDICT_RE.findall(_lines(body))
            if len(claims) != 1 or len(verdicts) != 1 or verdicts[0][1].lower() != heads[claims[0]]:
                continue
            found.append((index, comment["created_at"], verdicts[0][0], verdicts[0][1].lower()))
        return found

    def resolve_prior_rejects(self, identity: str, *, window_id: str) -> dict[str, Any] | None:
        """Post ``Nerelan-Resolved`` for this host's own REJECTs superseded by a verified repair.

        Returns the new receipt with ``posted=True`` only when this call wrote a
        comment. Every condition must hold, or nothing is written:
        - the head is the goal's own published producer commit with an accepted
          artifact and VERIFIED functional checks;
        - the latest trusted verdict on the exact head is ACCEPT, and this host
          posted an ACCEPT for that exact head;
        - no trusted REJECT of any commit was posted at or after that ACCEPT;
        - each resolved sha is the accepted commit of a task this producer repaired
          (model_review_repair escalations), was REJECTed by this host before that
          ACCEPT, is still unresolved, and no other entry ever REJECTed it;
        - its blocking findings were the ones handed to the fresh review of this head,
          and the comment lists each finding with the evidence that resolves it.
        Human REJECTs, and every sha a human also REJECTed, stay open.
        """
        # Every REJECT scan normalizes line endings exactly as the gate does (_lines).
        from reverse_agent.landing_review import (TRUSTED_ASSOCIATIONS, VERDICT_RE, ReviewEntry, _lines,
                                                  evaluate_review, unresolved_rejects)
        state = self.control_store.get_landing(identity)
        head = state["head_sha"]
        if self.control_store.landing_operation(identity, "resolve_comment") is not None:
            existing = self.reconcile(identity, "resolve_comment", window_id=window_id)
            if existing["status"] != "ABSENT":
                return existing
        repair = self._verified_repair(state)
        if repair is None or not repair["superseded"]:
            return None
        comments = list(self.github.observe_review_comments(state))
        entries = [ReviewEntry(body=c.get("body") or "", author=c.get("author", ""),
                               association=c.get("association", ""), created_at=c.get("created_at") or "",
                               dismissed=bool(c.get("dismissed")))
                   for c in comments]
        if not evaluate_review(head, entries).accepted:
            return None
        verdicts = self._host_verdicts(state, comments)
        accepts = [at for _, at, decision, sha in verdicts if decision == "ACCEPT" and sha == head]
        if not accepts:
            return None
        accepted_at = max(accepts)
        # REJECT lines count from every trusted raw body, dismissed reviews included.
        if any(e.association in TRUSTED_ASSOCIATIONS and e.created_at and e.created_at >= accepted_at
               and any(d == "REJECT" for d, _ in VERDICT_RE.findall(_lines(e.body))) for e in entries):
            return None
        host_indexes = {index for index, *_ in verdicts}
        foreign = {sha.lower() for index, e in enumerate(entries) if index not in host_indexes
                   for d, sha in VERDICT_RE.findall(_lines(e.body)) if d == "REJECT"}
        open_shas = set(unresolved_rejects(entries))
        shas = sorted({sha for _, at, decision, sha in verdicts
                       if decision == "REJECT" and sha != head and at < accepted_at and sha in open_shas
                       and sha in repair["superseded"] and sha not in foreign
                       and repair.get("reviewed_findings", {}).get(sha)})
        if not shas or self._source_closed(state["goal_id"], fresh=True):
            return None
        claim_id = self.claim(identity, "resolve_comment", window_id=window_id)
        if not claim_id:
            return None
        # Plain text only: the gate ignores resolutions in any entry with a
        # backtick, tilde fence, angle bracket or quote line.
        lines = [f"Host-verified repair on PR {state['pr_number']}: producer task {repair['task_id']} "
                 f"published head {head}, and its {repair['checks']} approved functional checks passed "
                 f"(result digest {repair['result_digest']}).",
                 f"A fresh independent review accepted exact head {head}. Each REJECT below was this "
                 "host's verdict on an earlier head that this producer repaired; the verified repair and "
                 "the fresh review supersede its blocking findings."]
        for sha in shas:
            lines += ["", f"Findings of the REJECT of {sha}, each with its resolving evidence:"]
            for number, finding in enumerate(repair["reviewed_findings"][sha], 1):
                where = _plain(f"{finding.get('path', '')}:{finding.get('line', '')}")
                lines.append(
                    f"{number}. {_plain(str(finding.get('severity', '')))} at {where}: "
                    f"{_plain(str(finding.get('message', '')))[:400]} Evidence: repaired in commit {head} "
                    f"by task {repair['task_id']}; the fresh independent review received this finding "
                    f"with the repair diff from {sha} and accepted {head}; functional checks passed "
                    f"(result digest {repair['result_digest']}).")
            lines += ["", f"Nerelan-Resolved: REJECT {sha}"]
        lines += ["", RESOLVE_MARKER + claim_id]
        self._require_source_before_write(state, "resolve_comment", claim_id)
        self.github.post_review_comment(state, claim_id, "\n".join(lines))
        return dict(self.reconcile(identity, "resolve_comment", window_id=window_id), posted=True)

    def _authorize(
        self,
        state: dict[str, Any],
        window_id: str,
        operation: str = "",
        *,
        record_receipt: bool = True,
    ) -> None:
        self.control_store.require_github_goal(state["goal_id"])
        window = self.control_store.get_window(window_id)
        capability = ("open_draft_pr" if operation in {"review_comment", "resolve_comment"}
                      and "open_draft_pr" in window.capabilities
                      else OWNER_LANDING_CAPABILITY)
        if capability == OWNER_LANDING_CAPABILITY and capability in window.capabilities:
            self.control_store.check_owner_landing_scope(window, state["goal_id"], identity=state["identity"])
        if not self.autonomy.authorize(
                window_id=window_id, operation=capability,
                repository=state["repository"], subject_id=state["goal_id"],
                input_payload=state, record_receipt=record_receipt):
            raise TaskStoreError("landing_denied_by_window")

    def claim(self, identity: str, operation: str, *, window_id: str, review_recovery=None) -> str | None:
        state = self.control_store.get_landing(identity)
        self._authorize(state, window_id, operation)
        return self.control_store.claim_landing_operation(identity, operation, window_id=window_id,
                                                          review_recovery=review_recovery)

    def claim_conflict_push(self, identity: str, *, window_id: str, intent: dict[str, str]) -> str:
        """Persist the exact Git target, then re-read live authority at the push boundary."""
        state = self.control_store.get_landing(identity)
        self._authorize(state, window_id, "conflict_push")
        claim = self.control_store.claim_landing_operation(
            identity, "conflict_push", window_id=window_id, conflict_intent=intent,
        )
        if claim is None:
            raise TaskStoreError("conflict_push_already_claimed")
        try:
            if self.require_conflict_source_open is not None:
                self.require_conflict_source_open(state["goal_id"])
            else:
                self._require_source_before_write(state, "conflict_push", claim, fresh=True)
            pr = self.github.observe_pr(state)
            if (pr.get("state") != "OPEN" or pr.get("conflicting") is not True
                    or pr.get("repository") != state["repository"]
                    or pr.get("head_repository") != state["repository"]
                    or pr.get("base_branch") != "main"
                    or pr.get("head_branch") != intent["head_branch"]
                    or pr.get("head_sha") != intent["head_sha"]
                    or pr.get("main_sha") != intent["main_sha"]
                    or self.control_store.get_landing(identity) != state):
                raise TaskStoreError("conflict_push_scope_changed")
            self._authorize(state, window_id, "conflict_push", record_receipt=False)
        except Exception:
            if self.control_store.landing_operation(identity, "conflict_push")["status"] == "CLAIMED":
                self.control_store.record_landing_outcome(
                    identity, "conflict_push", claim, outcome="ABSENT",
                    evidence={"reason": "conflict_push_preflight_failed"},
                )
            raise
        return claim

    def reconcile_conflict_push(self, identity: str, *, window_id: str) -> dict[str, Any] | None:
        """Confirm the exact intended Git object before advancing the blocked landing."""
        store = self.control_store
        state = store.get_landing(identity)
        operation = store.landing_operation(identity, "conflict_push")
        if operation is None or operation["status"] == "ABSENT":
            return None
        self._authorize(state, window_id, "conflict_push", record_receipt=False)
        claim = operation["claim_id"]
        intent = store.conflict_push_intent(identity, claim)
        pr = self.github.observe_pr(state)
        target = (pr.get("repository") == state["repository"]
                  and pr.get("head_repository") == state["repository"]
                  and pr.get("base_branch") == "main"
                  and pr.get("head_branch") == intent["head_branch"]
                  and pr.get("head_sha") == intent["new_head_sha"])
        if operation["status"] in {"CLAIMED", "UNKNOWN"}:
            proof = self.github.observe_conflict_commit(state, intent["new_head_sha"]) if target else {}
            confirmed = (proof.get("sha") == intent["new_head_sha"]
                         and proof.get("tree") == intent["tree_sha"]
                         and proof.get("parents") == [intent["head_sha"], intent["main_sha"]])
            if confirmed or operation["status"] == "CLAIMED":
                store.record_landing_outcome(
                    identity, "conflict_push", claim,
                    outcome="SUCCEEDED" if confirmed else "UNKNOWN",
                    evidence={"observed_head": pr.get("head_sha"), "commit": proof},
                )
            if not confirmed:
                return None
        elif operation["status"] != "SUCCEEDED" or not target:
            return None
        if pr.get("state") != "OPEN" or self._source_closed(state["goal_id"], fresh=True):
            return None
        return store.complete_conflict_repair_landing(
            old_identity=identity, repository=state["repository"], goal_id=state["goal_id"],
            pr_number=state["pr_number"], new_head_sha=intent["new_head_sha"], review_round=state["review_round"] + 1,
        )

    def reconcile(self, identity: str, operation: str, *, window_id: str,
                  next_attempt_ms: int = 0) -> dict[str, Any]:
        state = self.control_store.get_landing(identity)
        self._authorize(state, window_id, operation)
        claim = self.control_store.landing_operation(identity, operation)
        if claim is None:
            raise TaskStoreError("landing_operation_not_found")
        if claim["status"] not in {"CLAIMED", "UNKNOWN"}:
            return claim
        if operation == "review_comment":
            observed = self.github.reconcile_review_comment(state, claim["claim_id"])
        elif operation == "resolve_comment":
            observed = self.github.reconcile_resolve_comment(state, claim["claim_id"])
        else:
            observed = self.github.reconcile_operation(state, operation, claim["claim_id"])
        if (observed.get("identity") != identity
                or observed.get("claim_id") != claim["claim_id"]
                or observed.get("operation") != operation):
            raise TaskStoreError("landing_observation_mismatch")
        self.control_store.record_landing_outcome(
            identity, operation, claim["claim_id"], outcome=observed.get("outcome", "UNKNOWN"),
            evidence=observed, next_attempt_ms=next_attempt_ms)
        return self.control_store.landing_operation(identity, operation)

    def tick(self, identity: str, *, window_id: str):
        """One bounded transition; retry time and write intent survive restart."""
        from .control_store import _utc_now_ms
        from .github_adapter import GitHubAdapterError
        import fnmatch
        now = _utc_now_ms()
        store = self.control_store
        if not store.lease_landing_tick(identity, now):
            return store.get_landing(identity)
        state = store.get_landing(identity)
        lease = now + 300000
        def guard(*, record_receipt: bool = False):
            if store.get_landing(identity)["tick_lease_ms"] != lease or _utc_now_ms() >= lease:
                raise TaskStoreError("landing_tick_lease_lost")
            self._authorize(state, window_id, record_receipt=record_receipt)
        def finish(phase, reason="", delay=30000):
            row = store.finish_landing_tick(identity, phase, reason, _utc_now_ms() + delay, lease=lease)
            if phase == "COMPLETE":
                store.complete_merged_goal(state["goal_id"])
            return row
        def park_closed():
            # A previous process may have sent a claimed request. Read it back
            # under the existing grant, without reserving or sending a new write.
            for operation in store.pending_landing_operations(identity):
                try:
                    self.reconcile(identity, operation, window_id=window_id)
                except (TaskStoreError, GitHubAdapterError, OSError, ValueError, TimeoutError):
                    pass  # The original pending receipt remains available for reconciliation.
            if store.pending_landing_operations(identity):
                return finish("BLOCKED", "goal_source_issue_closed_pending_receipt", delay=0)
            merge = store.landing_operation(identity, "merge")
            if merge and merge["status"] == "SUCCEEDED":
                try:
                    pr = observe()
                except (TaskStoreError, GitHubAdapterError, OSError, ValueError, TimeoutError):
                    return finish("BLOCKED", "goal_source_issue_closed_merge_readback_required", delay=0)
                if merge_confirmed(pr):
                    return finish("COMPLETE", delay=0)
                return finish("BLOCKED", "goal_source_issue_closed_merge_readback_required", delay=0)
            return finish("SUPERSEDED", "goal_source_issue_closed", delay=0)
        def observe():
            guard()
            pr = self.github.observe_pr(state)
            if pr.get("repository") != state["repository"] or pr.get("base_branch") != "main":
                raise TaskStoreError("landing_scope_changed")
            if pr.get("head_sha") != state["head_sha"]:
                raise TaskStoreError("landing_head_race")
            if not pr.get("main_sha"):
                raise TaskStoreError("landing_main_unknown")
            return pr
        try:
            if store.get_goal(state["goal_id"]).status == "SUPERSEDED":
                return park_closed()
            guard()
            recovery = store.landing_recovery_identity(store.get_window(window_id)) == identity
            if recovery:
                for pending in store.pending_landing_operations(identity):
                    self.reconcile(identity, pending, window_id=window_id)
                if store.pending_landing_operations(identity):
                    return finish("RECONCILING", "landing_recovery_prior_receipt_unresolved")
            pending_update = None if recovery else store.landing_operation(identity, "update_branch")
            if pending_update:
                resolved = self.reconcile(identity, "update_branch", window_id=window_id)
                updated = self.github.observe_pr(state)
                if resolved["status"] == "SUCCEEDED" and updated.get("head_sha") != state["head_sha"]:
                    if self._source_closed(state["goal_id"]):
                        return park_closed()
                    store.ensure_landing(repository=state["repository"], goal_id=state["goal_id"],
                        pr_number=state["pr_number"], head_sha=updated["head_sha"], review_round=state["review_round"] + 1)
                    return finish("SUPERSEDED", delay=0)
            pr = observe()
            if pr.get("merged"):
                claim = store.landing_operation(identity, "merge")
                if not claim or not pr.get("merge_commit"):
                    return finish("BLOCKED", "unrecorded_merge")
                result = self.reconcile(identity, "merge", window_id=window_id)
                if result["status"] == "SUCCEEDED" and merge_confirmed(pr):
                    return finish("COMPLETE", delay=0)
                return finish("RECONCILING", "main_merge_not_confirmed")
            if self._source_closed(state["goal_id"]):
                return park_closed()
            if pr.get("state") != "OPEN":
                return finish("BLOCKED", "pull_request_closed")
            if recovery and pr.get("behind"):
                return finish("BLOCKED", "landing_recovery_branch_behind")
            paths = pr.get("changed_paths")
            if not isinstance(paths, list) or not paths:
                return finish("BLOCKED", "changed_paths_required")
            # Sensitive operations are never authorized by repository delegation.
            if any(any(part in {".aws", ".ssh", "secrets", "credentials"} for part in p.lower().split("/"))
                   or p.lower().endswith((".pem", ".key")) for p in paths):
                return finish("BLOCKED", "r3_action_specific_owner_authorization_required")
            r2 = any(any(fnmatch.fnmatchcase(p, pattern) for pattern in R2_PATH_PATTERNS) for p in paths)
            decisions = tuple(d for d in self.owner_decisions(state) if d and d in pr.get("body", ""))
            if r2 and not decisions:
                return finish("BLOCKED", "r2_trusted_owner_decision_required")
            if pr.get("conflicting"):
                return finish("BLOCKED", "pull_request_merge_conflict")
            checks = self.github.observe_checks(state).get("checks", {})
            required = ["baseline", "state-gate"] + ([] if pr.get("draft") else ["landing-state-gate"])
            failed = next((name for name in required
                           if checks.get(name, {}).get("head_sha") == state["head_sha"]
                           and checks[name].get("status") == "completed"
                           and checks[name].get("conclusion") not in {"success", "SUCCESS"}), None)
            if failed is not None:
                if self.goals is not None and pr.get("draft") is True and failed in {"baseline", "state-gate"}:
                    summary_reader = getattr(self.github, "observe_failed_check_summary", None)
                    try:
                        summary = tuple(summary_reader(state, failed)) if callable(summary_reader) else ()
                    except (GitHubAdapterError, OSError, ValueError):
                        summary = ()
                    try:
                        self.goals.request_failed_check_repair(
                            state["goal_id"],
                            check_name=failed,
                            head_sha=state["head_sha"],
                            failed_lines=summary,
                            identity=state["identity"],
                        )
                    except TaskStoreError as exc:
                        return finish("BLOCKED", str(exc))
                return finish("BLOCKED", "required_check_failed:" + failed)

            if not all(checks.get(name, {}).get("head_sha") == state["head_sha"]
                       and checks[name].get("status") == "completed"
                       and checks[name].get("conclusion") == "success"
                       and checks[name].get("fresh") is True for name in required):
                return finish("WAITING", "fresh_current_head_checks_required")
            operation = "update_branch" if pr.get("behind") else ("mark_ready" if pr.get("draft") else "merge")
            verdict = self.github.invoke_verdict(state, "assessment")
            if not verdict.get("passed"):
                reason = verdict.get("reason", "review_required")
                if reason == "unresolved_prior_reject":
                    # GitHub/transport errors propagate to the backoff below (WAITING),
                    # so a transient failure before or after posting is retried rather
                    # than parked; only a resolution that is not eligible blocks.
                    try:
                        posted = self.resolve_prior_rejects(identity, window_id=window_id)
                    except (TaskStoreError, KeyError):
                        posted = None
                    if posted is not None and posted.get("status") != "SUCCEEDED":
                        return finish("WAITING", "prior_reject_resolution_pending", delay=60000)
                    if posted is not None and posted.get("posted"):
                        # Re-run the checker on the next tick; it stays authoritative.
                        return finish("WAITING", "prior_reject_resolution_posted", delay=0)
                if "reject" in reason:
                    return finish("BLOCKED", reason)
                if not pr.get("behind"):
                    return finish("WAITING", reason)
            if not pr.get("behind") and r2 and not set(decisions).intersection(verdict.get("confirmed_decisions", ())):
                return finish("WAITING", "r2_independent_gate_confirmation_required")
            if self.github.observe_checks(state).get("checks", {}) != checks:
                return finish("WAITING", "checks_changed_during_assessment")
            if operation == "merge":
                main = self.github.observe_main(state, pr["main_sha"])
                if main["held"]:
                    for run_id in main["rerun"]:
                        try:
                            self.github.rerun_failed_jobs(state, run_id)
                        except (GitHubAdapterError, OSError, ValueError):
                            pass  # refused, or another host asked first: the hold itself stands
                    return finish("WAITING", "main_checks_failed", delay=RED_MAIN_RECHECK_MS)
            prior = store.landing_operation(identity, operation)
            if prior:
                resolved = self.reconcile(identity, operation, window_id=window_id)
                if resolved["status"] != "ABSENT":
                    return finish("RECONCILING", "operation_" + resolved["status"].lower())
            claim = self.claim(identity, operation, window_id=window_id)
            if not claim:
                return finish("WAITING", "operation_claimed")
            try:
                self._require_source_before_write(state, operation, claim, fresh=True)
                fresh = observe()
                ready_target_changed = (operation == "mark_ready" and fresh == pr
                                        and not self.github.ready_target_current(state))
                guard(record_receipt=True)
            except (TaskStoreError, GitHubAdapterError, OSError, ValueError, TimeoutError):
                if store.landing_operation(identity, operation)["status"] == "CLAIMED":
                    store.record_landing_outcome(identity, operation, claim, outcome="ABSENT",
                        evidence={"reason": "landing_preflight_failed_before_write", "head": state["head_sha"]})
                raise
            if fresh.get("main_sha") != pr.get("main_sha"):
                # This claim has not reached a remote write. Its absence is
                # known, so a later tick can reassess and merge-update main.
                store.record_landing_outcome(identity, operation, claim, outcome="ABSENT",
                    evidence={"reason": "main_moved_before_write", "head": state["head_sha"]})
                return finish("WAITING", "main_moved_reassess")
            if fresh != pr or ready_target_changed:
                reason = "landing_ready_target_changed" if ready_target_changed else "landing_observation_changed"
                store.record_landing_outcome(identity, operation, claim, outcome="ABSENT",
                    evidence={"reason": reason, "head": state["head_sha"]})
                return finish("BLOCKED", reason)
            if operation == "merge":
                # No API/subprocess operation may intervene between these calls.
                verdict = self.github.invoke_verdict(state, claim)
                guard(record_receipt=True)
                if not verdict.get("passed"):
                    self._require_source_before_write(state, operation, claim)
                    return finish("BLOCKED", verdict.get("reason", "premerge_verdict_rejected"))
                write = self.github.merge_head_matched
            elif operation == "mark_ready":
                write = self.github.mark_ready
            else:
                write = self.github.update_branch
            self._require_source_before_write(state, operation, claim)
            write(state, claim)
            result = self.reconcile(identity, operation, window_id=window_id)
            if operation == "update_branch" and result["status"] == "SUCCEEDED":
                updated = self.github.observe_pr(state)
                if updated.get("head_sha") != state["head_sha"]:
                    store.ensure_landing(repository=state["repository"], goal_id=state["goal_id"],
                        pr_number=state["pr_number"], head_sha=updated["head_sha"], review_round=state["review_round"] + 1)
                    return finish("SUPERSEDED", delay=0)
            return finish("RECONCILING", "external_result_" + result["status"].lower())
        except TaskStoreError as exc:
            if str(exc) == "goal_source_issue_closed":
                return park_closed()
            return finish("BLOCKED", str(exc))
        except (GitHubAdapterError, OSError, ValueError, TimeoutError):
            return finish("WAITING", "github_api_backoff", delay=60000)
