"""Idempotent trusted Draft-PR publication for validated task worktrees.

Publication is intentionally narrow: exact allowlisted files, a generated
non-main branch, one normal push and Draft PR reconciliation.  It never marks
ready, merges, force-pushes, rebases, tags or releases.

The receipt reconciliation is narrower still: it reads one remote goal branch
and moves one archived publication receipt.  It never pushes, never opens or
alters a Draft PR and never changes a Goal or Task outcome.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from typing import Any, Callable, Mapping, Sequence

from .autonomy import AutonomyService
from .control_store import (
    ARCHIVED_PUBLICATION_GOAL_STATES, PlatformControlStore, PublicationRecord, sha256_json,
)
from .repository_workspace import (
    RepositoryWorkspaceError,
    load_project_workspaces,
    normalize_repository_identity,
    resolve_repository_workspace,
)
from .run_store import TaskStore, TaskStoreError


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


CommandRunner = Callable[[Sequence[str], str], CommandResult]


_ROUND_LIMIT_HEADING = "\n\n### Open Review Findings (Round Limit Reached)"


def _round_limit_findings_markdown(store: Any, control_store: Any, goal_id: str) -> str:
    """Format open review findings recorded at model_review_round_limit for Draft PR handoff."""
    lines: list[str] = []
    for link in control_store.list_goal_tasks(goal_id):
        task_id = link.get("task_id")
        if not task_id:
            continue
        task = store.get_task(task_id)
        if task.status != "BLOCKED" or task.failure_classification != "model_review_round_limit":
            continue
        try:
            detail = json.loads(task.failure_detail or "{}")
        except (TypeError, ValueError):
            continue
        if detail.get("handoff_action") != "open_draft_pr":
            continue
        findings = detail.get("open_findings") or ()
        omitted = int(detail.get("omitted_open_findings") or 0)
        if not isinstance(findings, list) or (not findings and omitted <= 0):
            continue
        lines.append(_ROUND_LIMIT_HEADING)
        for item in findings:
            if isinstance(item, Mapping):
                sev = str(item.get("severity") or "unknown").upper()
                path = str(item.get("path") or "")
                line = item.get("line")
                loc = f"{path}:{line}" if path and line else path
                msg = str(item.get("message") or "").strip()
                lines.append(f"- [{sev}] {loc}: {msg}" if loc else f"- [{sev}] {msg}")
        if omitted > 0:
            lines.append(f"- ... (+{omitted} additional open findings omitted)")
        break
    return "\n".join(lines)


class PublicationController:
    def __init__(
        self,
        *,
        store: TaskStore,
        control_store: PlatformControlStore,
        autonomy: AutonomyService,
        runner: CommandRunner | None = None,
        landing_decisions=None,
        source_issue_closed: Callable[..., bool] | None = None,
    ) -> None:
        self.store = store
        self.control_store = control_store
        self.autonomy = autonomy
        self.runner = runner or self._run
        self.landing_decisions = landing_decisions
        self.source_issue_closed = source_issue_closed

    @staticmethod
    def allows_github_landing(repository: str) -> bool:
        """Restrict GitHub landing to GitHub projects and legacy unregistered projects."""
        registry = os.environ.get("REVERSE_AGENT_PROJECT_REGISTRY", "").strip()
        if not registry:
            return True
        try:
            entry = load_project_workspaces(registry).get(normalize_repository_identity(repository))
        except (RepositoryWorkspaceError, ValueError) as exc:
            raise TaskStoreError("publication_project_registry_invalid") from exc
        return entry is None or entry.mode == "github"

    @staticmethod
    def _require_github_project(repository: str) -> None:
        if not PublicationController.allows_github_landing(repository):
            raise TaskStoreError("github_landing_requires_github_repository")

    def _require_open_source(self, goal_id: str, *, fresh: bool = False) -> None:
        self.control_store.require_github_goal(goal_id)
        if (self.control_store.get_goal(goal_id).status == "SUPERSEDED"
                or (self.source_issue_closed is not None
                    and self.source_issue_closed(goal_id, fresh=fresh))):
            raise TaskStoreError("goal_source_issue_closed")

    def _require_open_task_source(self, task_id: str, *, fresh: bool = False) -> None:
        try:
            goal_id = self.control_store.goal_id_for_task(task_id)
        except TaskStoreError as exc:
            if str(exc) == f"goal_link_not_found:{task_id}":
                return
            raise
        self._require_open_source(goal_id, fresh=fresh)

    def publish(
        self,
        task_id: str,
        *,
        window_id: str,
        base_branch: str,
        allowed_paths: Sequence[str],
        title: str = "",
        body: str = "",
    ) -> PublicationRecord:
        task = self.store.get_task(task_id)
        self._require_github_project(task.repository)
        if task.status not in {"READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE"}:
            raise TaskStoreError(f"publication_requires_validated_task:{task.status}")
        if base_branch in {"", "HEAD"} or not re.fullmatch(r"[A-Za-z0-9._/-]{1,200}", base_branch):
            raise TaskStoreError("invalid_publication_base_branch")
        if not isinstance(allowed_paths, (list, tuple)):
            raise TaskStoreError("publication_allowed_paths_array_required")
        normalized_paths = tuple(sorted({self._safe_path(path) for path in allowed_paths}))
        if not normalized_paths:
            raise TaskStoreError("publication_allowed_paths_required")
        request = {
            "task_id": task_id,
            "repository": task.repository,
            "base_branch": base_branch,
            "allowed_paths": normalized_paths,
            "title": title.strip(),
            "body": body.strip(),
        }
        digest = sha256_json(request)
        branch = f"agent/task-{self._safe_slug(task_id)}"
        existing = self.control_store.get_publication(task_id)
        if existing is not None:
            if existing.request_digest != digest:
                raise TaskStoreError("publication_request_digest_mismatch")
            if existing.status == "COMPLETE":
                return existing
        self._require_open_task_source(task_id)

        if not self.autonomy.authorize(
            window_id=window_id,
            operation="open_draft_pr",
            repository=task.repository,
            subject_id=task_id,
            input_payload={"task_id": task_id, "base_branch": base_branch, "allowed_paths": normalized_paths},
        ):
            raise TaskStoreError("publication_denied_by_window")

        workspace_meta = self.control_store.durable_workspace(task_id)
        workspace = Path(str(workspace_meta.get("worktree_path", ""))).resolve()
        if not workspace.is_dir() or workspace == Path(workspace.anchor):
            raise TaskStoreError("publication_workspace_invalid")
        if existing is not None and existing.commit_sha:
            head = self._git(workspace, "rev-parse", "HEAD").stdout.strip()
            if head != existing.commit_sha:
                raise TaskStoreError("publication_committed_head_drift")
            self._require_open_task_source(task_id, fresh=True)
            self._git(workspace, "push", "origin", existing.branch)
            pr = self._find_or_create_draft_pr(
                workspace=workspace,
                repository=task.repository,
                branch=existing.branch,
                base_branch=base_branch,
                title=title.strip() or f"{task.title.splitlines()[0]}",
                body=body.strip() or self._default_body(task_id, digest, normalized_paths),
                before_create=lambda: self._require_open_task_source(task_id, fresh=True),
            )
            if not bool(pr.get("isDraft", False)):
                raise TaskStoreError("publication_pr_not_draft")
            return self.control_store.upsert_publication(
                task_id=task_id, repository=task.repository, base_branch=base_branch,
                branch=existing.branch, status="COMPLETE", request_digest=digest,
                commit_sha=existing.commit_sha, pr_number=int(pr.get("number", 0)),
                pr_url=str(pr.get("url", "")),
            )
        self._assert_git_workspace(workspace, workspace_meta)
        actual_paths = self._changed_paths(workspace)
        if not actual_paths:
            raise TaskStoreError("publication_has_no_changes")
        outside = [path for path in actual_paths if not self._path_allowed(path, normalized_paths)]
        if outside:
            raise TaskStoreError(f"publication_path_outside_allowlist:{','.join(outside)}")
        evidence_paths = {
            self._safe_path(str(item.get("path", "")))
            for item in task.changed_files
            if str(item.get("path", "")).strip()
        }
        if evidence_paths and evidence_paths != set(actual_paths):
            raise TaskStoreError("publication_task_evidence_scope_mismatch")

        record = self.control_store.upsert_publication(
            task_id=task_id,
            repository=task.repository,
            base_branch=base_branch,
            branch=branch,
            status="PENDING",
            request_digest=digest,
        )
        try:
            current_branch = self._git(workspace, "branch", "--show-current").stdout.strip()
            if current_branch != branch:
                if current_branch and current_branch not in {base_branch, "main", "planning"}:
                    raise TaskStoreError(f"publication_unexpected_branch:{current_branch}")
                self._git(workspace, "switch", "-c", branch)
            self._git(workspace, "add", "--", *actual_paths)
            staged = tuple(
                line.strip().replace("\\", "/")
                for line in self._git(workspace, "diff", "--cached", "--name-only").stdout.splitlines()
                if line.strip()
            )
            if set(staged) != set(actual_paths):
                raise TaskStoreError("publication_staged_scope_mismatch")
            commit_message = f"feat: complete {task_id}"
            commit = self._git(workspace, "commit", "-m", commit_message)
            commit_sha = self._git(workspace, "rev-parse", "HEAD").stdout.strip()
            record = self.control_store.upsert_publication(
                task_id=task_id, repository=task.repository, base_branch=base_branch, branch=branch,
                status="COMMIT_CREATED", request_digest=digest, commit_sha=commit_sha,
            )
            self._require_open_task_source(task_id, fresh=True)
            self._git(workspace, "push", "origin", branch)
            record = self.control_store.upsert_publication(
                task_id=task_id, repository=task.repository, base_branch=base_branch, branch=branch,
                status="PUSHED", request_digest=digest, commit_sha=commit_sha,
            )
            pr = self._find_or_create_draft_pr(
                workspace=workspace,
                repository=task.repository,
                branch=branch,
                base_branch=base_branch,
                title=title.strip() or f"{task.title.splitlines()[0]}",
                body=body.strip() or self._default_body(task_id, digest, actual_paths),
                before_create=lambda: self._require_open_task_source(task_id, fresh=True),
            )
            if not bool(pr.get("isDraft", False)):
                raise TaskStoreError("publication_pr_not_draft")
            head_oid = str(pr.get("headRefOid", ""))
            if head_oid and head_oid != commit_sha:
                raise TaskStoreError("publication_pr_head_mismatch")
            return self.control_store.upsert_publication(
                task_id=task_id, repository=task.repository, base_branch=base_branch, branch=branch,
                status="COMPLETE", request_digest=digest, commit_sha=commit_sha,
                pr_number=int(pr.get("number", 0)), pr_url=str(pr.get("url", "")),
            )
        except Exception as exc:
            if isinstance(exc, TaskStoreError) and str(exc) == "goal_source_issue_closed":
                raise
            self.control_store.upsert_publication(
                task_id=task_id, repository=task.repository, base_branch=base_branch, branch=branch,
                status="FAILED", request_digest=digest, commit_sha=record.commit_sha,
                pr_number=record.pr_number, pr_url=record.pr_url,
                failure_classification=type(exc).__name__,
            )
            raise

    def publish_artifact(self, task_id: str, *, window_id: str,
                         goal_id: str, base_branch: str = "main",
                         recovery: Mapping[str, Any] | None = None,
                         repair_of: Mapping[str, Any] | None = None) -> PublicationRecord:
        """Publish the retained validated commit, preserving its review identity.

        Legacy worktree publication remains available through publish(). Normal
        pushes enforce fast-forward ancestry across repairs; never force push.
        """
        from . import artifact_handoff as artifacts, functional_validation as functional
        task = self.store.get_task(task_id)
        goal = self.control_store.get_goal(goal_id)
        if task.repository != goal.repository:
            raise TaskStoreError("publication_goal_repository_mismatch")
        self._require_github_project(goal.repository)
        self._require_open_source(goal_id)
        if not self.autonomy.authorize(window_id=window_id, operation="open_draft_pr",
                repository=goal.repository, subject_id=goal_id,
                input_payload={"task_id": task_id, "goal_id": goal_id}):
            raise TaskStoreError("publication_denied_by_window")
        if task.status != "READY_FOR_REVIEW":
            raise TaskStoreError("publication_requires_functional_validation")
        proof = functional.functional_evidence(task)
        artifact = artifacts._load_evidence(task, artifacts.ACCEPTED_CATEGORY, task.execution_id)
        contract = artifacts.load_handoff_contract(task)
        if (not proof.get("verified") or not artifact or not contract
                or artifact["goal_id"] != goal_id or artifact["goal_revision"] != goal.revision
                or artifact["goal_artifact_digest"] != goal.artifact_digest
                or artifact["result_digest"] != task.validation_output_digest
                or artifact["tree"] != proof["tree"]):
            raise TaskStoreError("publication_artifact_unverified")
        artifacts._current_goal(self.store, task, contract)
        workspace = artifacts._producer_worktree(self.store, task, proof)
        artifacts._verify_proof_workspace(task, proof, workspace)
        if any(artifact.get(key) != value for key, value in {
                "task_id": task.id, "execution_id": task.execution_id,
                "repository": task.repository, "plan_task_id": contract["plan_task_id"],
                "base_commit": proof["base_commit"],
                "contract_digest": proof["contract_digest"], "source_head": proof["head"],
                "run_id": proof["run_id"], "lease_epoch": proof["lease_epoch"],
                "ref": artifacts._retention_ref(task)}.items()):
            raise TaskStoreError("publication_artifact_unverified")
        if not re.fullmatch(r"[0-9a-f]{40}", artifact.get("commit", "")):
            raise TaskStoreError("publication_artifact_unverified")
        branch = f"nerelan/{self._safe_slug(goal_id)}"
        if not re.fullmatch(r"[A-Za-z0-9._/-]{1,200}", base_branch) or base_branch == "HEAD":
            raise TaskStoreError("invalid_publication_base_branch")
        if self._git(workspace, "rev-parse", artifact["ref"]).stdout.strip() != artifact["commit"]:
            raise TaskStoreError("publication_retained_head_drift")
        if self._git(workspace, "rev-parse", artifact["commit"] + "^{tree}").stdout.strip() != artifact["tree"]:
            raise TaskStoreError("publication_retained_tree_drift")
        if self._git(workspace, "rev-list", "--parents", "-n", "1", artifact["commit"]).stdout.split() != [artifact["commit"], artifact["source_head"]]:
            raise TaskStoreError("publication_retained_parent_drift")
        request = sha256_json([goal_id, goal.revision, artifact, branch, base_branch])
        existing = self.control_store.get_publication(task_id)
        if existing and existing.request_digest != request:
            raise TaskStoreError("publication_request_digest_mismatch")
        def save(status, pr=None):
            return self.control_store.upsert_publication(task_id=task_id,
                repository=goal.repository, base_branch=base_branch, branch=branch,
                status=status, request_digest=request, commit_sha=artifact["commit"],
                pr_number=int((pr or {}).get("number", 0)), pr_url=str((pr or {}).get("url", "")))
        body = "Retained functionally validated artifact. Independent review pending."
        findings_md = _round_limit_findings_markdown(self.store, self.control_store, goal_id)
        from .goal_source_issue import source_issue
        from .quick_start import MAX_ISSUE_BODY_CHARS
        number = source_issue(goal)
        if number is not None and len(goal.objective) < MAX_ISSUE_BODY_CHARS and len(artifacts.published_plan_tasks(goal.tasks)) == 1:
            # The whole, uncut issue is this goal's objective and its review's subject; GitHub
            # closes it when, and only when, the reviewed head reaches main.
            body += f"\n\nCloses #{number}"
        if self.landing_decisions is not None:
            import fnmatch
            paths = self._git(workspace, "diff", "--no-renames", "--name-only", artifact["base_commit"], artifact["commit"]).stdout.splitlines()
            if not paths:
                raise TaskStoreError("publication_changed_paths_required")
            if any(any(part in {".aws", ".ssh", "secrets", "credentials"} for part in p.lower().split("/"))
                   or p.lower().endswith((".pem", ".key")) for p in paths):
                raise TaskStoreError("r3_action_specific_owner_authorization_required")
            r2 = any(any(fnmatch.fnmatchcase(p, pattern) for pattern in (
                "AGENTS.md", "docs/agents/*", ".github/workflows/*", "reverse_agent/landing_review.py",
                "requirements*.txt", "pyproject.toml", "frontend/package.json", "frontend/package-lock.json")) for p in paths)
            decisions = tuple(self.landing_decisions(dict(repository=goal.repository, goal_id=goal_id)))
            if r2 and not decisions:
                raise TaskStoreError("r2_trusted_owner_decision_required")
            body += "\n" + "\n".join(decisions)
        body += findings_md
        self._require_open_source(goal_id, fresh=True)
        landing = self.control_store.landing_progress(goal_id)
        if repair_of is not None:
            if (recovery is not None or landing != repair_of or landing["head_sha"] == artifact["commit"]
                    or landing["repository"] != goal.repository or landing["goal_id"] != goal_id
                    or landing["phase"] not in {"WAITING", "BLOCKED"}
                    or existing and existing.pr_number not in {0, landing["pr_number"]}):
                raise TaskStoreError("publication_recovery_identity_mismatch")
            # The coordinator observed a repair, never an intent to create a
            # replacement PR. A prior push may already have reached this Draft.
            from .landing_loop import planned_review_binding
            _, review_id = planned_review_binding(self.control_store, goal, task_id)
            review_input = artifacts.bind_consumer_input(self.store, review_id, allow_create=False)
            if review_input["producer"]["commit"] != artifact["commit"]:
                raise TaskStoreError("landing_review_head_mismatch")

            def check_repair():
                self._require_open_source(goal_id, fresh=True)
                current = self.control_store.get_goal(goal_id)
                if (not self.autonomy.authorize(window_id=window_id, operation="open_draft_pr",
                        repository=goal.repository, subject_id=goal_id,
                        input_payload={"task_id": task_id, "goal_id": goal_id}, record_receipt=False)
                        or current.window_id != window_id or current.revision != goal.revision
                        or planned_review_binding(self.control_store, current, task_id)[1] != review_id
                        or self.store.get_task(review_id, event_limit=0).status != "READY_FOR_REVIEW"
                        or self.control_store.landing_progress(goal_id) != repair_of
                        or self.control_store.pending_landing_operations(landing["identity"])
                        or landing["tick_lease_ms"]):
                    raise TaskStoreError("landing_recovery_state_changed")

            pr = self._recorded_draft(workspace, landing, branch, base_branch,
                                      (landing["head_sha"], artifact["commit"]))
            if pr["headRefOid"] != artifact["commit"]:
                if (self._remote_branch_head(workspace, branch) != landing["head_sha"]
                        or self._ancestry_verdict(workspace, landing["head_sha"], artifact["commit"]) != "yes"):
                    raise TaskStoreError("publication_pr_head_or_draft_mismatch")
                check_repair()
                save("PENDING")
                self._recorded_draft(workspace, landing, branch, base_branch, (landing["head_sha"],))
                check_repair()
                self._git(workspace, "push", "origin", artifact["commit"] + ":refs/heads/" + branch)
                save("PUSHED")
                pr = self._recorded_draft(workspace, landing, branch, base_branch, (artifact["commit"],))
            check_repair()
            return save("COMPLETE", pr)
        if recovery is not None:
            if landing != recovery or recovery["head_sha"] != artifact["commit"]:
                raise TaskStoreError("publication_recovery_identity_mismatch")
            self.control_store.require_unposted_review(recovery)
        if landing is not None and landing["head_sha"] == artifact["commit"]:
            # A recovered reviewer is working on an already published artifact.
            # Never push it again or search for a replacement PR by branch.
            if (not existing or existing.status not in {"COMPLETE", "PUSHED"}
                    or existing.commit_sha != artifact["commit"] or existing.branch != branch
                    or existing.repository != goal.repository or existing.base_branch != base_branch
                    or landing["repository"] != goal.repository
                    or existing.pr_number not in {0, landing["pr_number"]}
                    or (existing.status == "COMPLETE" and existing.pr_number != landing["pr_number"])):
                raise TaskStoreError("publication_recovery_identity_mismatch")
            pr = self._recorded_draft(workspace, landing, branch, base_branch, (artifact["commit"],))
            if (self.control_store.get_publication(task_id) != existing
                    or self.control_store.landing_progress(goal_id) != landing):
                raise TaskStoreError("publication_recovery_identity_mismatch")
            # A missing link can only be rebound in the fenced comment claim.
            return replace(existing, pr_number=pr["number"], pr_url=pr["url"])
        if self._remote_branch_contains(workspace, branch, artifact["commit"]):
            # The goal branch already carries this artifact; a later step of the
            # same goal may have advanced it (#1955). Pushing it again is a
            # non-fast-forward that git rejects on every coordinator tick.
            save("PUSHED")
        else:
            save("PENDING")
            try:
                self._git(workspace, "push", "origin",
                          artifact["commit"] + ":refs/heads/" + branch)
            except TaskStoreError:
                # The branch may have advanced between the probe and the push.
                if not self._remote_branch_contains(workspace, branch, artifact["commit"]):
                    raise
            save("PUSHED")
        pr = self._find_or_create_draft_pr(workspace=workspace, repository=goal.repository,
            branch=branch, base_branch=base_branch, title="Nerelan validated artifact",
            body=body, before_create=lambda: self._require_open_source(goal_id, fresh=True),
            sync_body=bool(findings_md))
        if not pr.get("isDraft") or pr.get("headRefOid") != artifact["commit"]:
            raise TaskStoreError("publication_pr_head_or_draft_mismatch")
        return save("COMPLETE", pr)

    def _recorded_draft(self, workspace, landing, branch, base_branch, heads):
        pr = self._json(self._gh(workspace, "pr", "view", str(landing["pr_number"]),
            "--repo", landing["repository"], "--json",
            "number,url,state,isDraft,baseRefName,headRefName,headRefOid,isCrossRepository").stdout)
        if (not isinstance(pr, dict) or type(pr.get("number")) is not int or pr["number"] != landing["pr_number"]
                or not isinstance(pr.get("url"), str) or not pr["url"]
                or pr.get("state") not in ("OPEN", "MERGED", "CLOSED")
                or type(pr.get("isDraft")) is not bool or type(pr.get("isCrossRepository")) is not bool
                or not all(isinstance(pr.get(k), str) and pr[k] for k in ("headRefName", "baseRefName", "headRefOid"))
                or not re.fullmatch(r"[0-9a-f]{40}", pr["headRefOid"])):
            raise TaskStoreError("publication_json_readback_invalid")
        if (pr["state"] != "OPEN" or not pr["isDraft"] or pr["isCrossRepository"]
                or pr["headRefName"] != branch or pr["baseRefName"] != base_branch
                or pr["headRefOid"] not in heads):
            self.control_store.park_changed_review_draft(landing)
            raise TaskStoreError("publication_pr_head_or_draft_mismatch")
        return pr

    def reconcile_pending_publication(
        self,
        task_id: str,
        *,
        goal_id: str = "",
        window_id: str = "",
        requested_by: str = "",
        reason: str = "",
    ) -> dict[str, Any]:
        """Settle one archived PENDING receipt whose artifact already landed.

        A publication receipt can stay PENDING after its push reached the
        remote: a crash between the remote write and the local receipt leaves
        a row that the landing scan never revisits, because the Goal behind it
        is terminal or superseded.  This reconciliation observes the remote
        goal branch and moves the receipt to PUSHED when the stored commit is
        already on that branch.

        Receipt-only: it never pushes, never opens or alters a Draft PR, never
        changes a Goal or Task outcome and never rewrites recorded evidence.
        An unknown or divergent remote, a receipt that changed under it or an
        ambiguous artifact keeps the row exactly as it is and says why.
        """
        task = self.store.get_task(task_id)
        if goal_id:
            try:
                linked = self.control_store.goal_id_for_task(task_id)
            except TaskStoreError:
                linked = ""
            if linked and linked != goal_id:
                raise TaskStoreError("publication_reconcile_goal_mismatch")
        goal = self.control_store.get_goal(
            goal_id or self.control_store.goal_id_for_task(task_id))
        self.control_store.require_github_goal(goal.id)
        if task.repository != goal.repository:
            raise TaskStoreError("publication_reconcile_repository_mismatch")
        self._require_github_project(goal.repository)
        record = self.control_store.get_publication(task_id)
        if record is None:
            raise TaskStoreError("publication_reconcile_receipt_missing")
        branch = "nerelan/" + self._safe_slug(goal.id)
        report = {
            "task_id": task_id, "goal_id": goal.id, "repository": goal.repository,
            "branch": record.branch, "commit_sha": record.commit_sha,
            "status": record.status, "requested_by": requested_by, "reason": reason,
        }
        if record.repository != goal.repository:
            return {**report, "outcome": "retained", "detail": "repository_mismatch"}
        if record.branch != branch:
            return {**report, "outcome": "retained", "detail": "branch_mismatch"}
        if record.status != "PENDING":
            # Only PENDING claims an unfinished push; every other state already
            # says what happened, or that it failed.
            if record.status in {"PUSHED", "COMPLETE"}:
                return {**report, "outcome": "already_settled",
                        "detail": "receipt_already_settled"}
            return {**report, "outcome": "retained", "detail": "receipt_not_pending"}
        if goal.status not in ARCHIVED_PUBLICATION_GOAL_STATES:
            return {**report, "outcome": "retained", "detail": "goal_not_archived"}
        artifact = self._retained_artifact(task, goal)
        if artifact is None:
            return {**report, "outcome": "retained", "detail": "artifact_ambiguous"}
        if artifact.get("commit") != record.commit_sha:
            return {**report, "outcome": "retained", "detail": "artifact_mismatch"}
        authorized_window = self._require_publication_authority(
            goal, task_id, window_id=window_id, requested_by=requested_by, reason=reason)
        workspace = self._repository_workspace(goal.repository)
        verdict, head = self._remote_branch_ancestry(workspace, branch, record.commit_sha)
        report = {**report, "remote_head": head}
        if verdict == "unknown":
            return {**report, "outcome": "retained", "detail": "remote_unknown"}
        if verdict == "no":
            return {**report, "outcome": "retained", "detail": "remote_divergent"}
        if not self.control_store.compare_and_set_publication(
                task_id=task_id, goal_id=goal.id, expected_goal_revision=goal.revision,
                window_id=authorized_window,
                expected_status="PENDING",
                expected_commit_sha=record.commit_sha,
                expected_request_digest=record.request_digest, status="PUSHED"):
            # A real publication moved the receipt while this observation was
            # made: that outcome wins, this one is stale.
            return {**report, "outcome": "retained", "detail": "receipt_changed"}
        return {**report, "outcome": "reconciled", "status": "PUSHED",
                "detail": "artifact_already_on_goal_branch"}

    @staticmethod
    def _retained_artifact(task: Any, goal: Any) -> dict[str, Any] | None:
        """The retained validated artifact of ``task``, or None when it is ambiguous."""
        from . import artifact_handoff as artifacts
        try:
            artifact = artifacts._load_evidence(task, artifacts.ACCEPTED_CATEGORY,
                                               task.execution_id)
        except TaskStoreError:
            return None
        if not isinstance(artifact, dict) or artifact.get("goal_id") != goal.id:
            return None
        if not re.fullmatch(r"[0-9a-f]{40}", str(artifact.get("commit", ""))):
            return None
        return artifact

    def _require_publication_authority(self, goal: Any, task_id: str, *, window_id: str,
                                       requested_by: str, reason: str) -> str:
        """The same window authority the receipt's own publication needed."""
        selected = str(window_id or goal.window_id or "").strip()
        if not selected:
            raise TaskStoreError("publication_reconcile_window_missing")
        try:
            window = self.control_store.get_window(selected)
        except TaskStoreError as exc:
            raise TaskStoreError("publication_reconcile_window_missing") from exc
        if window.status != "ACTIVE":
            raise TaskStoreError("publication_reconcile_no_active_window")
        if not self.autonomy.authorize(
                window_id=window.id, operation="open_draft_pr", repository=goal.repository,
                subject_id=goal.id,
                input_payload={"task_id": task_id, "goal_id": goal.id,
                               "reconciliation": "pending_publication_receipt",
                               "requested_by": requested_by, "reason": reason}):
            raise TaskStoreError("publication_reconcile_denied_by_window")
        return window.id

    @staticmethod
    def _repository_workspace(repository: str) -> Path:
        """The host's checkout of ``repository``: the workspace of the remote read."""
        try:
            binding = resolve_repository_workspace(repository)
        except (RepositoryWorkspaceError, OSError, RuntimeError, ValueError) as exc:
            raise TaskStoreError("publication_reconcile_workspace_unavailable") from exc
        return Path(binding.repo_dir)

    def sync_round_limit_body(self, task_id: str, *, goal_id: str) -> bool:
        """Append or refresh round-limit findings on an already-published Draft PR."""
        self.control_store.require_github_goal(goal_id)
        findings_md = _round_limit_findings_markdown(self.store, self.control_store, goal_id)
        if not findings_md:
            return False
        record = self.control_store.get_publication(task_id)
        if record is None or int(record.pr_number or 0) <= 0:
            return False
        goal = self.control_store.get_goal(goal_id)
        self._require_github_project(goal.repository)
        try:
            workspace_meta = self.control_store.durable_workspace(task_id) or {}
        except TaskStoreError:
            workspace_meta = {}
        raw_ws = str(workspace_meta.get("worktree_path") or "").strip()
        workspace = Path(raw_ws).resolve() if raw_ws else Path.cwd()
        if not workspace.is_dir():
            workspace = Path.cwd()
        view = self._json(
            self._gh(
                workspace, "pr", "view", str(record.pr_number),
                "--repo", goal.repository, "--json", "body,isDraft",
            ).stdout
        )
        if not isinstance(view, Mapping) or not view.get("isDraft"):
            return False
        existing_body = str(view.get("body") or "")
        base_body = existing_body.split(_ROUND_LIMIT_HEADING, 1)[0].rstrip()
        updated_body = base_body + findings_md if base_body else findings_md.lstrip("\n")
        if updated_body == existing_body:
            return False
        self._gh(
            workspace, "pr", "edit", str(record.pr_number),
            "--repo", goal.repository, "--body", updated_body,
        )
        return True

    def _find_or_create_draft_pr(
        self,
        *,
        workspace: Path,
        repository: str,
        branch: str,
        base_branch: str,
        title: str,
        body: str,
        before_create: Callable[[], None] | None = None,
        sync_body: bool = False,
    ) -> Mapping[str, Any]:
        view_args = (
            "pr", "list", "--repo", repository, "--head", branch, "--state", "open",
            "--json", "number,url,isDraft,headRefOid,baseRefName", "--limit", "1",
        )
        existing = self._json(self._gh(workspace, *view_args).stdout)
        if isinstance(existing, list) and existing:
            pr = existing[0]
            if sync_body and bool(pr.get("isDraft", False)) and int(pr.get("number") or 0) > 0:
                self._gh(
                    workspace, "pr", "edit", str(pr["number"]),
                    "--repo", repository, "--body", body,
                )
        else:
            if before_create is not None:
                before_create()
            self._gh(
                workspace, "pr", "create", "--repo", repository, "--draft", "--head", branch,
                "--base", base_branch, "--title", title[:240], "--body", body,
            )
            created = self._json(self._gh(workspace, *view_args).stdout)
            if not isinstance(created, list) or not created:
                raise TaskStoreError("publication_pr_readback_missing")
            pr = created[0]
        if str(pr.get("baseRefName", "")) != base_branch:
            raise TaskStoreError("publication_pr_base_mismatch")
        return pr

    def _assert_git_workspace(self, workspace: Path, meta: Mapping[str, Any]) -> None:
        root = Path(self._git(workspace, "rev-parse", "--show-toplevel").stdout.strip()).resolve()
        if root != workspace:
            raise TaskStoreError("publication_workspace_root_mismatch")
        head = self._git(workspace, "rev-parse", "HEAD").stdout.strip()
        expected = str(meta.get("worktree_head_sha", ""))
        if expected and head != expected:
            raise TaskStoreError("publication_workspace_head_drift")

    def _changed_paths(self, workspace: Path) -> tuple[str, ...]:
        output = self._git(workspace, "status", "--porcelain=v1", "--untracked-files=all").stdout
        paths: list[str] = []
        for line in output.splitlines():
            if len(line) < 4:
                continue
            raw = line[3:]
            if " -> " in raw:
                raw = raw.split(" -> ", 1)[1]
            raw = raw.strip().strip('"').replace("\\", "/")
            paths.append(self._safe_path(raw))
        return tuple(sorted(set(paths)))

    @staticmethod
    def _path_allowed(path: str, allowed: Sequence[str]) -> bool:
        return any(path == root or path.startswith(root.rstrip("/") + "/") for root in allowed)

    @staticmethod
    def _safe_path(value: str) -> str:
        normalized = value.strip().replace("\\", "/")
        path = PurePosixPath(normalized)
        if not normalized or path.is_absolute() or ".." in path.parts or normalized.startswith(".git/"):
            raise TaskStoreError(f"unsafe_publication_path:{value}")
        return path.as_posix()

    @staticmethod
    def _safe_slug(value: str) -> str:
        return re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")[:80]

    def _git(self, workspace: Path, *args: str) -> CommandResult:
        result = self.runner(("git", *args), str(workspace))
        if result.returncode != 0:
            lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
            rejected = next((line for line in reversed(lines)
                if line.startswith(("! [rejected]", "! [remote rejected]", "! [remote failure]"))), None)
            error = next((line for line in reversed(lines)
                if line.startswith(("fatal:", "error:"))), None)
            detail = rejected or error or (lines[-1] if lines else "")
            raise TaskStoreError(f"git_command_failed:{args[0]}:{detail[:200]}")
        return result

    def _remote_branch_head(self, workspace: Path, branch: str) -> str:
        """Read the remote goal branch head without changing any local ref."""
        result = self.runner(("git", "ls-remote", "origin", "refs/heads/" + branch),
                             str(workspace))
        if result.returncode != 0:
            return ""
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "refs/heads/" + branch:
                return parts[0]
        return ""

    def _ancestry_verdict(self, workspace: Path, ancestor: str, descendant: str) -> str:
        """Whether ``ancestor`` is contained in ``descendant``: yes, no or unknown."""
        result = self.runner(("git", "merge-base", "--is-ancestor", ancestor, descendant),
                             str(workspace))
        if result.returncode == 0:
            return "yes"
        if result.returncode == 1:
            return "no"
        return "unknown"

    def _remote_branch_contains(self, workspace: Path, branch: str, commit: str) -> bool:
        """Whether the remote goal branch already carries ``commit``.

        A later step of the same goal advances the shared goal branch, so an
        earlier artifact is already an ancestor of the remote head (#1955).
        Pushing it again is a non-fast-forward that git rejects on every
        coordinator tick.
        """
        return self._remote_branch_ancestry(workspace, branch, commit)[0] == "yes"

    def _remote_branch_ancestry(self, workspace: Path, branch: str, commit: str) -> tuple[str, str]:
        """Whether the remote goal branch carries ``commit``: yes, no or unknown.

        The same observation the publish path uses, kept three-valued so a
        reconciliation can tell a divergent branch from an unobservable one.
        The second value is the observed remote head ("" when it could not be
        read at all).
        """
        head = self._remote_branch_head(workspace, branch)
        if not head:
            return "unknown", ""
        if head == commit:
            return "yes", head
        verdict = self._ancestry_verdict(workspace, commit, head)
        if verdict != "unknown":
            return verdict, head
        # The remote head may not exist in this clone yet.
        fetched = self.runner(("git", "fetch", "--no-tags", "origin", branch),
                              str(workspace))
        if fetched.returncode != 0:
            return "unknown", head
        return self._ancestry_verdict(workspace, commit, head), head

    def _gh(self, workspace: Path, *args: str) -> CommandResult:
        result = self.runner(("gh", *args), str(workspace))
        if result.returncode != 0:
            raise TaskStoreError(f"github_command_failed:{args[0]}:{result.stderr.strip()[:200]}")
        return result

    @staticmethod
    def _run(argv: Sequence[str], cwd: str) -> CommandResult:
        completed = subprocess.run(
            list(argv), cwd=cwd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120, check=False, shell=False,
        )
        return CommandResult(completed.returncode, completed.stdout, completed.stderr)

    @staticmethod
    def _json(value: str) -> Any:
        try:
            return json.loads(value or "null")
        except json.JSONDecodeError as exc:
            raise TaskStoreError("publication_json_readback_invalid") from exc

    @staticmethod
    def _default_body(task_id: str, digest: str, paths: Sequence[str]) -> str:
        path_lines = "\n".join(f"- `{path}`" for path in paths)
        return (
            f"Automated Draft PR for validated task `{task_id}`.\n\n"
            f"Request digest: `{digest}`\n\nChanged paths:\n{path_lines}\n\n"
            "This automation cannot mark ready or merge."
        )
