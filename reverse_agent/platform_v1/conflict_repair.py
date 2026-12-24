"""Bounded autonomous DIRTY-PR merge-conflict repair.

Reuses native Git merge, isolated linked worktrees, existing validation commands,
and an injected/routed agent resolver callback. Never rebases, never force-pushes,
never repairs R2 governance or R3 sensitive paths, and fails closed if conflict
markers remain or deterministic checks fail.
"""
from __future__ import annotations

import fnmatch
import hashlib
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from .control_store import CatalogQuotaAdmission
from .run_store import TaskStoreError
from .unattended_coordinator import DEFAULT_CLAIM_LEASE_MS, execute_with_claim_heartbeat

if TYPE_CHECKING:
    from .landing_loop import LandingLoopController

# One repair per PR. The merge-review provenance (conflict_review._candidate) binds
# a repaired head to the producer's AcceptedArtifact commit, so a second repair
# on an already repaired head could be pushed but never reviewed or landed.
MAX_CONFLICT_REPAIR_ROUNDS = 1
_CONFLICT_MARKER_RE = re.compile(r"^(?:<{7}\s|={7}$|>{7}\s)", re.MULTILINE)
_R2_PROTECTED_PATTERNS = (
    "AGENTS.md",
    "docs/agents/*",
    ".github/workflows/*",
    "reverse_agent/landing_review.py",
    "requirements*.txt",
    "pyproject.toml",
    "frontend/package.json",
    "frontend/package-lock.json",
)
_R3_SENSITIVE_PARTS = frozenset({".aws", ".ssh", "secrets", "credentials"})
_R3_SENSITIVE_SUFFIXES = (".pem", ".key")


def is_protected_conflict_path(path: str) -> bool:
    """Return True if a conflicted path is R2 governance or R3 sensitive."""
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    lower = normalized.lower()
    if any(part in _R3_SENSITIVE_PARTS for part in lower.split("/")):
        return True
    if lower.endswith(_R3_SENSITIVE_SUFFIXES):
        return True
    return any(fnmatch.fnmatchcase(normalized, pat) for pat in _R2_PROTECTED_PATTERNS)


def _stage0_index(wt_path: Path) -> dict[str, str]:
    """Merged (stage 0) index entries as path -> "mode blob"."""
    listed = _run_git(["ls-files", "-s", "-z"], cwd=wt_path)
    entries: dict[str, str] = {}
    for record in listed.stdout.split("\0"):
        if not record or "\t" not in record:
            continue
        meta, path = record.split("\t", 1)
        mode, blob, stage = meta.split()
        if stage == "0":
            entries[path] = f"{mode} {blob}"
    return entries


def _resolver_changed_paths(wt_path: Path, index_before: Mapping[str, str],
                            untracked: Sequence[str]) -> set[str]:
    """Paths the resolver changed: worktree edits, index changes and new files.

    Paths main brought in through the automatic merge are staged before the
    resolver runs and stay unchanged, so they are not attributed to it.
    """
    edited = _run_git(["diff", "--name-only", "-z"], cwd=wt_path)
    changed = {path for path in edited.stdout.split("\0") if path}
    index_after = _stage0_index(wt_path)
    changed.update(path for path in set(index_before) | set(index_after)
                   if index_before.get(path) != index_after.get(path))
    changed.update(untracked)
    return changed


@dataclass(frozen=True)
class ConflictRepairResult:
    status: str  # "REPAIRED", "AUTO_MERGED", "SKIPPED", "FAILED", "PENDING"
    reason: str
    old_head_sha: str
    new_head_sha: str = ""
    conflicted_files: tuple[str, ...] = ()
    new_landing_identity: str = ""


def _run_git(args: Sequence[str], *, cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _unmerged_files(worktree: Path) -> list[str]:
    res = _run_git(["diff", "--name-only", "--diff-filter=U"], cwd=worktree)
    if res.returncode != 0:
        return []
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def _has_conflict_markers(worktree: Path, paths: Sequence[str]) -> list[str]:
    bad: list[str] = []
    for rel in paths:
        target = worktree / rel
        if not target.exists() or not target.is_file():
            continue
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            bad.append(rel)
            continue
        if _CONFLICT_MARKER_RE.search(text):
            bad.append(rel)
    return bad


# Callback signature: (worktree_path, conflicted_files, context_dict) -> bool
ConflictResolver = Callable[[Path, tuple[str, ...], Mapping[str, Any]], bool]


class ConflictRepairPending(TaskStoreError):
    """An existing attempt must settle before another side effect is considered."""


class ConflictRepairHostFailure(TaskStoreError):
    """The repair attempt failed for a host/executor reason, not a model judgement (#1912).

    The landing parks with ``conflict_repair_host_failure:<class>`` so that a newer
    host authority can re-arm it once; a logical failure stays parked for good.
    """

    def __init__(self, failure_classification: str) -> None:
        super().__init__(failure_classification)
        self.failure_classification = failure_classification


# Failures that leave the prior execution unsettled: the executor could not confirm its
# process tree stopped, an external operation already exists and may still be running, or
# a budget abort was sent without confirmation, or the OpenCode server path raised an
# unexpected exception (which includes a failed server shutdown, so the process may still
# run). They are neutral for model evaluation but
# never safe to replace: a fresh attempt (with a new idempotency key) could run beside the
# unresolved first one, so the hold stays until it is reconciled, as goal retries do.
CLEANUP_UNCERTAIN_CLASS = "cleanup_unconfirmed"
UNSETTLED_EXECUTION_CLASSES = frozenset({
    CLEANUP_UNCERTAIN_CLASS, "ambiguous_external_operation", "stream_budget_abort_unknown",
    "server_transport_internal_failure"})


def is_host_failure_class(failure_classification: str) -> bool:
    """True when a task failure class says nothing about the repair itself (#1912)."""
    from .model_profiles import HOST_PLUMBING_CLASSES
    from .model_availability import HOST_RETRY_CLASSES
    name = str(failure_classification or "").strip().lower()
    return (bool(name) and name not in UNSETTLED_EXECUTION_CLASSES
            and (name in HOST_PLUMBING_CLASSES or name in HOST_RETRY_CLASSES))


class MergeConflictRepairer:
    """Bounded conflict-resolution helper for BLOCKED/pull_request_merge_conflict landings."""

    def __init__(
        self,
        *,
        control_store: Any,
        worktree_root: str | Path,
        resolver: ConflictResolver,
        repo_dir: str | Path | None = None,
        repo_dir_resolver: Callable[[str], Path | None] | None = None,
        validation_commands: Sequence[Sequence[str]] = (),
        validation_commands_resolver: Callable[[str, tuple[str, ...]], Sequence[Sequence[str]]] | None = None,
        push_remote: str = "origin",
        max_rounds: int = MAX_CONFLICT_REPAIR_ROUNDS,
        pr_branch_lookup: Callable[[Mapping[str, Any]], str | None] | None = None,
        landing_loop: LandingLoopController | None = None,
    ) -> None:
        if repo_dir is None and repo_dir_resolver is None:
            raise ValueError("repo_dir or repo_dir_resolver is required")
        self.control_store = control_store
        self.repo_dir = Path(repo_dir).resolve() if repo_dir is not None else None
        self.repo_dir_resolver = repo_dir_resolver
        self.worktree_root = Path(worktree_root).resolve()
        self.resolver = resolver
        self.validation_commands = tuple(tuple(cmd) for cmd in validation_commands)
        self.validation_commands_resolver = validation_commands_resolver
        self.push_remote = push_remote
        self.max_rounds = max(1, int(max_rounds))
        self.pr_branch_lookup = pr_branch_lookup
        self.landing_loop = landing_loop

    def _resolve_repo_dir(self, repository: str) -> Path | None:
        if self.repo_dir_resolver is not None and repository:
            try:
                resolved = self.repo_dir_resolver(repository)
                if resolved is not None:
                    return Path(resolved).resolve()
            except Exception:
                pass
        return self.repo_dir

    def _ensure_commits_fetched(
        self, repo_dir: Path, head_sha: str, main_sha: str, branch: str | None
    ) -> bool:
        for sha in (head_sha, main_sha):
            check = _run_git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo_dir)
            if check.returncode != 0:
                refspecs = ["main"] + ([branch] if branch else [])
                _run_git(["fetch", self.push_remote, *refspecs], cwd=repo_dir)
                recheck = _run_git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo_dir)
                if recheck.returncode != 0:
                    return False
        return True

    def repair_landing(
        self,
        landing: Mapping[str, Any],
        *,
        main_sha: str,
        pr_branch: str | None = None,
        push: bool = True,
        execution_authority_sha: str = "",
    ) -> ConflictRepairResult:
        """Attempt one bounded conflict repair for a BLOCKED/pull_request_merge_conflict landing.

        Fetches missing commits if needed, creates an isolated detached worktree at ``head_sha``,
        runs ``git merge --no-commit --no-ff <main_sha>``, invokes ``self.resolver`` if conflicts
        exist, enforces deterministic host verification (HEAD unchanged, MERGE_HEAD intact, no
        untracked files, no protected R2/R3 paths touched, zero unmerged files, zero conflict
        markers, ``git diff --cached --check``, validation commands, exact 2-parent merge commit),
        pushes without force, and atomically supersedes the blocked landing row while registering
        a fresh landing row for ``new_head_sha`` (requiring fresh CI & review).
        """
        if execution_authority_sha:
            landing = self.control_store.prepare_conflict_repair(
                str(landing["identity"]), execution_authority_sha)
        identity = str(landing.get("identity") or "")
        goal_id = str(landing.get("goal_id") or "")
        pr_number = int(landing.get("pr_number") or 0)
        head_sha = str(landing.get("head_sha") or "")
        repository = str(landing.get("repository") or "")
        if landing.get("phase") != "BLOCKED" or landing.get("parking_reason") != "pull_request_merge_conflict":
            return ConflictRepairResult("SKIPPED", "landing_not_conflict_blocked", head_sha)
        if not head_sha or not main_sha or not identity or not goal_id or pr_number <= 0:
            return ConflictRepairResult("SKIPPED", "incomplete_landing_state", head_sha)

        prior_repairs = self.control_store.count_conflict_repairs(goal_id, pr_number)
        if prior_repairs >= self.max_rounds:
            self._mark_failed(identity, "conflict_repair_round_limit")
            return ConflictRepairResult("SKIPPED", "conflict_repair_round_limit", head_sha)

        branch = pr_branch or (self.pr_branch_lookup(landing) if self.pr_branch_lookup else None)
        if push and not branch:
            self._mark_failed(identity, "conflict_repair_branch_unknown")
            return ConflictRepairResult("FAILED", "conflict_repair_branch_unknown", head_sha)

        target_repo_dir = self._resolve_repo_dir(repository)
        if target_repo_dir is None or not target_repo_dir.is_dir():
            self._mark_failed(identity, "conflict_repair_repo_unavailable")
            return ConflictRepairResult("FAILED", "conflict_repair_repo_unavailable", head_sha)

        if not self._ensure_commits_fetched(target_repo_dir, head_sha, main_sha, branch):
            self._mark_failed(identity, "conflict_repair_commits_unavailable")
            return ConflictRepairResult("FAILED", "conflict_repair_commits_unavailable", head_sha)

        self.worktree_root.mkdir(parents=True, exist_ok=True)
        wt_path = self.worktree_root / f"conflict-{pr_number}-{uuid.uuid4().hex[:8]}"
        add_res = _run_git(["worktree", "add", "--detach", str(wt_path), head_sha], cwd=target_repo_dir)
        if add_res.returncode != 0:
            self._mark_failed(identity, "conflict_repair_worktree_add_failed")
            return ConflictRepairResult("FAILED", "conflict_repair_worktree_add_failed", head_sha)

        retain_worktree = False
        try:
            merge_res = _run_git(["merge", "--no-commit", "--no-ff", main_sha], cwd=wt_path)
            conflicted = tuple(_unmerged_files(wt_path))
            auto_merged = merge_res.returncode == 0 and not conflicted
            if merge_res.returncode != 0 and not conflicted:
                self._mark_failed(identity, "conflict_repair_merge_failed_without_conflicts")
                return ConflictRepairResult("FAILED", "conflict_repair_merge_failed_without_conflicts", head_sha)

            if conflicted:
                protected = [p for p in conflicted if is_protected_conflict_path(p)]
                if protected:
                    self._mark_failed(identity, "conflict_repair_refused_protected_path")
                    return ConflictRepairResult(
                        "FAILED",
                        "conflict_repair_refused_protected_path",
                        head_sha,
                        conflicted_files=conflicted,
                    )
                # Main's auto-merged changes are already staged here; only what the
                # resolver changes after this point is its own work (#1869 dogfood).
                index_before = _stage0_index(wt_path)
                context = {
                    "repository": repository,
                    "landing_identity": identity,
                    "goal_id": goal_id,
                    "pr_number": pr_number,
                    "head_sha": head_sha,
                    "main_sha": main_sha,
                    "conflicted_files": conflicted,
                }
                try:
                    ok = bool(self.resolver(wt_path, conflicted, context))
                except ConflictRepairPending as exc:
                    return ConflictRepairResult("PENDING", str(exc), head_sha, conflicted_files=conflicted)
                except ConflictRepairHostFailure as exc:
                    reason = f"conflict_repair_host_failure:{exc.failure_classification}"
                    self._mark_failed(identity, reason)
                    return ConflictRepairResult("FAILED", reason, head_sha, conflicted_files=conflicted)
                except Exception:
                    self._mark_failed(identity, "conflict_repair_resolver_exception")
                    return ConflictRepairResult(
                        "FAILED",
                        "conflict_repair_resolver_exception",
                        head_sha,
                        conflicted_files=conflicted,
                    )
                if not ok:
                    self._mark_failed(identity, "conflict_repair_resolver_returned_false")
                    return ConflictRepairResult(
                        "FAILED",
                        "conflict_repair_resolver_returned_false",
                        head_sha,
                        conflicted_files=conflicted,
                    )
                # Ensure resolver did not commit or alter HEAD/MERGE_HEAD state
                cur_head = _run_git(["rev-parse", "HEAD"], cwd=wt_path)
                merge_head = _run_git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=wt_path)
                if (
                    cur_head.returncode != 0
                    or cur_head.stdout.strip() != head_sha
                    or merge_head.returncode != 0
                    or merge_head.stdout.strip() != main_sha
                ):
                    self._mark_failed(identity, "conflict_repair_merge_state_mutated")
                    return ConflictRepairResult(
                        "FAILED",
                        "conflict_repair_merge_state_mutated",
                        head_sha,
                        conflicted_files=conflicted,
                    )
                # Verify resolver did not leave untracked files or touch protected R2/R3 paths
                status_res = _run_git(["status", "--porcelain=v1"], cwd=wt_path)
                untracked_paths: list[str] = []
                for raw_line in status_res.stdout.splitlines():
                    if len(raw_line) >= 4:
                        code = raw_line[:2]
                        rel = raw_line[3:].strip().split(" -> ")[-1].strip('"')
                        if rel and code == "??":
                            untracked_paths.append(rel)
                if any(is_protected_conflict_path(p)
                       for p in _resolver_changed_paths(wt_path, index_before, untracked_paths)):
                    self._mark_failed(identity, "conflict_repair_refused_protected_path")
                    return ConflictRepairResult(
                        "FAILED",
                        "conflict_repair_refused_protected_path",
                        head_sha,
                        conflicted_files=conflicted,
                    )
                if untracked_paths:
                    self._mark_failed(identity, "conflict_repair_untracked_files_not_allowed")
                    return ConflictRepairResult(
                        "FAILED",
                        "conflict_repair_untracked_files_not_allowed",
                        head_sha,
                        conflicted_files=tuple(untracked_paths),
                    )
                # Stage resolved conflicted files + any tracked test/code updates made by resolver
                add_tracked = _run_git(["add", "-u"], cwd=wt_path)
                add_resolved = _run_git(["add", "--", *conflicted], cwd=wt_path)
                if add_tracked.returncode != 0 or add_resolved.returncode != 0:
                    self._mark_failed(identity, "conflict_repair_stage_failed")
                    return ConflictRepairResult(
                        "FAILED", "conflict_repair_stage_failed", head_sha, conflicted_files=conflicted
                    )

            still_unmerged = _unmerged_files(wt_path)
            if still_unmerged:
                self._mark_failed(identity, "conflict_repair_unmerged_files_remain")
                return ConflictRepairResult(
                    "FAILED", "conflict_repair_unmerged_files_remain", head_sha, conflicted_files=tuple(still_unmerged)
                )

            staged_names_res = _run_git(["diff", "--cached", "--name-only"], cwd=wt_path)
            staged_paths = tuple(
                dict.fromkeys(
                    list(conflicted)
                    + [line.strip() for line in staged_names_res.stdout.splitlines() if line.strip()]
                )
            )
            marker_files = _has_conflict_markers(wt_path, staged_paths)
            if marker_files:
                self._mark_failed(identity, "conflict_repair_markers_remain")
                return ConflictRepairResult(
                    "FAILED", "conflict_repair_markers_remain", head_sha, conflicted_files=tuple(marker_files)
                )

            diff_check = _run_git(["diff", "--cached", "--check"], cwd=wt_path)
            if diff_check.returncode != 0:
                self._mark_failed(identity, "conflict_repair_diff_check_failed")
                return ConflictRepairResult(
                    "FAILED", "conflict_repair_diff_check_failed", head_sha, conflicted_files=conflicted
                )

            resolved_cmds: list[tuple[str, ...]] = list(self.validation_commands)
            if self.validation_commands_resolver is not None:
                try:
                    for extra_cmd in self.validation_commands_resolver(repository, conflicted):
                        tup = tuple(str(t) for t in extra_cmd if str(t).strip())
                        if tup:
                            resolved_cmds.append(tup)
                except Exception:
                    self._mark_failed(identity, "conflict_repair_validation_resolver_failed")
                    return ConflictRepairResult(
                        "FAILED", "conflict_repair_validation_resolver_failed", head_sha, conflicted_files=conflicted
                    )

            for cmd in resolved_cmds:
                try:
                    val = subprocess.run(
                        list(cmd),
                        cwd=str(wt_path),
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=300,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    self._mark_failed(identity, "conflict_repair_validation_timeout")
                    return ConflictRepairResult(
                        "FAILED", "conflict_repair_validation_timeout", head_sha, conflicted_files=conflicted
                    )
                if val.returncode != 0:
                    self._mark_failed(identity, "conflict_repair_validation_failed")
                    return ConflictRepairResult(
                        "FAILED", "conflict_repair_validation_failed", head_sha, conflicted_files=conflicted
                    )

            msg = f"Merge {main_sha[:8]} into PR #{pr_number} (autonomous conflict repair)"
            commit_res = _run_git(["commit", "-m", msg], cwd=wt_path)
            if commit_res.returncode != 0:
                self._mark_failed(identity, "conflict_repair_commit_failed")
                return ConflictRepairResult(
                    "FAILED", "conflict_repair_commit_failed", head_sha, conflicted_files=conflicted
                )

            parents_res = _run_git(["rev-list", "--parents", "-n", "1", "HEAD"], cwd=wt_path)
            parts = parents_res.stdout.strip().split()
            if parents_res.returncode != 0 or len(parts) != 3 or parts[1] != head_sha or parts[2] != main_sha:
                self._mark_failed(identity, "conflict_repair_invalid_merge_parents")
                return ConflictRepairResult(
                    "FAILED", "conflict_repair_invalid_merge_parents", head_sha, conflicted_files=conflicted
                )
            new_head_sha = parts[0]

            if not push:
                return ConflictRepairResult("REPAIRED", "conflict_validated_locally", head_sha, new_head_sha, conflicted)
            if self.landing_loop is None or not branch:
                return ConflictRepairResult("FAILED", "conflict_repair_push_authority_required", head_sha,
                                            conflicted_files=conflicted)
            tree_res = _run_git(["rev-parse", f"{new_head_sha}^{{tree}}"], cwd=wt_path)
            if tree_res.returncode != 0:
                return ConflictRepairResult("FAILED", "conflict_repair_tree_unavailable", head_sha)
            window_id = self.control_store.get_goal(goal_id).window_id
            try:
                self.landing_loop.claim_conflict_push(identity, window_id=window_id, intent={
                    "head_sha": head_sha,
                    "main_sha": main_sha,
                    "new_head_sha": new_head_sha,
                    "tree_sha": tree_res.stdout.strip(),
                    "head_branch": branch,
                    "worktree": str(wt_path),
                })
            except TaskStoreError as exc:
                return ConflictRepairResult("FAILED", str(exc), head_sha, conflicted_files=conflicted)

            # Once the intent exists, keep its worktree for recovery and exact-head review.
            retain_worktree = True
            try:
                _run_git(["push", self.push_remote, f"{new_head_sha}:refs/heads/{branch}"], cwd=wt_path)
            except (OSError, subprocess.SubprocessError):
                pass  # A lost reply does not prove whether the update happened.
            new_state = self.landing_loop.reconcile_conflict_push(identity, window_id=window_id)
            if new_state is None:
                return ConflictRepairResult("PENDING", "conflict_repair_push_unconfirmed", head_sha,
                                            new_head_sha, conflicted)
            return ConflictRepairResult(
                status="AUTO_MERGED" if auto_merged else "REPAIRED",
                reason="conflict_repaired",
                old_head_sha=head_sha,
                new_head_sha=new_head_sha,
                conflicted_files=conflicted,
                new_landing_identity=str(new_state["identity"]),
            )
        finally:
            if not retain_worktree:
                _run_git(["worktree", "remove", "--force", str(wt_path)], cwd=target_repo_dir)
                if wt_path.exists():
                    shutil.rmtree(wt_path, ignore_errors=True)

    def _mark_failed(self, identity: str, reason: str) -> None:
        try:
            self.control_store.transition_conflict_landing(
                identity,
                phase="BLOCKED",
                parking_reason=reason,
            )
        except TaskStoreError:
            pass


class DurableConflictResolver:
    """Production ConflictResolver reusing TaskStore, model_router, quota, and DurableExecutionService.

    Avoids any parallel agent execution path: every conflicted PR resolution is routed via
    the official model resolver, admitted through quota_preparer, executed as a durable
    single-mode TaskStore task with lease/heartbeat/checkpoints inside a task-named linked
    worktree, settled/reconciled for usage, and only the resolved conflicted files (verified
    free of conflict markers) are copied back to MergeConflictRepairer's merge worktree.
    """

    def __init__(
        self,
        *,
        store: Any,
        control_store: Any,
        durable_service_factory: Callable[[], Any],
        model_resolver: Callable[..., Mapping[str, Any]],
        workspace_root: str | Path,
        repo_dir_resolver: Callable[[str], Path | None],
        quota_preparer: Callable[[Any], CatalogQuotaAdmission | Mapping[str, Any] | None] | None = None,
        dispatch_settler: Callable[[str, bool], None] | None = None,
        usage_reconciler: Callable[[Any], Any] | None = None,
        claim_lease_ms: int = DEFAULT_CLAIM_LEASE_MS,
        account_status_provider: Callable | None = None,
        binding_account_resolver: Callable | None = None,
    ) -> None:
        self.store = store
        self.control_store = control_store
        self.durable_service_factory = durable_service_factory
        self.model_resolver = model_resolver
        self.account_status_provider = account_status_provider
        self.binding_account_resolver = binding_account_resolver
        self.workspace_root = Path(workspace_root).resolve()
        self.repo_dir_resolver = repo_dir_resolver
        self.quota_preparer = quota_preparer
        self.dispatch_settler = dispatch_settler
        self.usage_reconciler = usage_reconciler
        self.claim_lease_ms = max(1, claim_lease_ms)

    def __call__(
        self,
        wt_path: Path,
        conflicted_files: tuple[str, ...],
        context: Mapping[str, Any],
    ) -> bool:
        try:
            return self._resolve_impl(wt_path, conflicted_files, context)
        except (ConflictRepairPending, ConflictRepairHostFailure):
            raise
        except Exception:
            return False

    def _resolve_impl(
        self,
        wt_path: Path,
        conflicted_files: tuple[str, ...],
        context: Mapping[str, Any],
    ) -> bool:
        repository = str(context.get("repository") or "")
        goal_id = str(context.get("goal_id") or "")
        pr_number = int(context.get("pr_number") or 0)
        head_sha = str(context.get("head_sha") or "")
        main_sha = str(context.get("main_sha") or "")
        if not repository or not head_sha or not main_sha or not conflicted_files:
            return False

        repo_dir = self.repo_dir_resolver(repository)
        if repo_dir is None or not Path(repo_dir).is_dir():
            return False
        repo_dir = Path(repo_dir).resolve()

        goal = self.control_store.get_goal(goal_id)
        window = self.control_store.get_window(goal.window_id)
        if (
            goal.repository != repository
            or window.status != "ACTIVE"
            or repository not in window.repositories
            or not {"execute_task", "land_reviewed_pr"} <= set(window.capabilities)
        ):
            return False

        identity = str(context.get("landing_identity") or "")
        if not re.fullmatch(r"[0-9a-f]{64}", identity):
            return False
        attempt_key = f"conflict-repair:{identity}"
        attempt = {
            "landing_identity": identity, "goal_id": goal.id, "window_id": window.id,
            "head_sha": head_sha, "main_sha": main_sha, "conflicted_files": list(conflicted_files),
        }
        from .artifact_handoff import _load_evidence
        from .goal_service import _explicit_cleanup_uncertainty
        task = self.store.find_by_idempotency_key(attempt_key)
        if task is not None and task.status in {"RUNNING", "PREPARING_WORKSPACE"}:
            raise ConflictRepairPending("conflict_repair_attempt_in_progress")
        if task is not None and _load_evidence(task, "ConflictRepairAttempt", task.execution_id) != attempt:
            attempt_key += ":" + hashlib.sha256(
                repr((head_sha, main_sha, conflicted_files)).encode()).hexdigest()
            task = self.store.find_by_idempotency_key(attempt_key)
        while task is not None and task.status not in {"RUNNING", "PREPARING_WORKSPACE"}:
            retained = self.workspace_root / task.id
            # A host-failed attempt is never re-run under its old key: once a newer host
            # authority re-arms the landing, a fresh attempt replaces it (#1912). Its
            # retained worktree is left in place as evidence.
            if (task.status == "FAILED" and is_host_failure_class(task.failure_classification)
                    and not _explicit_cleanup_uncertainty(task)) or (
                    not retained.exists() and task.status in {"READY_FOR_REVIEW", "INTERRUPTED"}) or (retained.exists() and (
                _run_git(["rev-parse", "HEAD"], cwd=retained).stdout.strip() != head_sha
                or _run_git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=retained).stdout.strip() != main_sha
            )):
                attempt_key += ":" + task.id
                task = self.store.find_by_idempotency_key(attempt_key)
            else:
                break
        if task is None:
            task = self._create_attempt(
                key=attempt_key, attempt=attempt, goal=goal, window=window,
                repository=repository, pr_number=pr_number, head_sha=head_sha,
            )
            if task is None:
                return False

        if _load_evidence(task, "ConflictRepairAttempt", task.execution_id) != attempt:
            return False
        binding_ref = task.binding_ref
        task_wt = (self.workspace_root / task.id).resolve()
        if task_wt.parent != self.workspace_root:
            return False
        if task.status == "READY_FOR_REVIEW":
            # Durable execution marks the attempt complete before this wrapper seals its
            # resolution and settles its claim; a restart may land between them (#1859).
            if not task_wt.is_dir() or (
                    _run_git(["rev-parse", "HEAD"], cwd=task_wt).stdout.strip() != head_sha
                    or _run_git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=task_wt).stdout.strip() != main_sha):
                return False
            files = self._resolution_bytes(task_wt, conflicted_files)
            if files is None:
                return False
            sealed = _load_evidence(task, "ConflictRepairResolution", task.execution_id)
            if sealed is None:
                # Completed but never sealed: seal the attempt's own retained worktree,
                # exactly as the uninterrupted path would have.
                sealed = self._resolution_hashes(files)
                self.store._bind_artifact_evidence(
                    task.id, category="ConflictRepairResolution", label=task.execution_id, document=sealed,
                )
            if sealed != self._resolution_hashes(files):
                return False
            self._settle_surviving_claim(task.id)
            self._write_resolutions(wt_path, files)
            return True
        if task.status in {"RUNNING", "PREPARING_WORKSPACE"}:
            raise ConflictRepairPending("conflict_repair_attempt_in_progress")
        if task.status not in {"QUEUED", "INTERRUPTED", "QUOTA_WAIT"}:
            return False
        # A quota-paused attempt resumes its checkpoint, as the coordinator does.
        resuming = task.status == "INTERRUPTED" or (task.status == "QUOTA_WAIT" and self._has_durable_run(task.id))
        if resuming and "resume_task" not in window.capabilities:
            return False

        # 3. Official quota admission + real budget reservation claim under the active window.
        prep = None
        if self.quota_preparer is not None:
            try:
                prep = self.quota_preparer(task)
            except Exception as exc:
                if self.dispatch_settler is not None:
                    self.dispatch_settler(task.id, False)
                if str(exc).startswith("QUOTA_WAIT"):
                    self._reroute_quota_held(task, goal, pr_number, head_sha)
                    # A pool or account hold is temporary: keep the landing schedulable.
                    raise ConflictRepairPending("conflict_repair_quota_wait") from exc
                return False
            if isinstance(prep, Mapping) and (
                prep.get("status") in {"QUOTA_WAIT", "BLOCKED"} or prep.get("hold")
            ):
                if self.dispatch_settler is not None:
                    self.dispatch_settler(task.id, False)
                if prep.get("status") == "BLOCKED":
                    return False
                self._reroute_quota_held(task, goal, pr_number, head_sha)
                raise ConflictRepairPending("conflict_repair_quota_wait")

        # Reuse the task workspace and claim after restart. Never reinitialize an
        # interrupted worktree or run a second model against an unresolved attempt.
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        if not task_wt.exists():
            if resuming or _run_git(["worktree", "add", "--detach", str(task_wt), head_sha], cwd=repo_dir).returncode:
                if self.dispatch_settler is not None:
                    self.dispatch_settler(task.id, False)
                return False
            merge_res = _run_git(["merge", "--no-commit", "--no-ff", main_sha], cwd=task_wt)
            if merge_res.returncode == 0 or tuple(_unmerged_files(task_wt)) != conflicted_files:
                if self.dispatch_settler is not None:
                    self.dispatch_settler(task.id, False)
                return False
        if (_run_git(["rev-parse", "HEAD"], cwd=task_wt).stdout.strip() != head_sha
                or _run_git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=task_wt).stdout.strip() != main_sha):
            if self.dispatch_settler is not None:
                self.dispatch_settler(task.id, False)
            return False

        claim_window_id = ""
        claim_epoch = 0
        succeeded = False
        try:
            try:
                claim_epoch, _ = self.control_store.claim_task(
                    window_id=window.id,
                    task_id=task.id,
                    owner="conflict-repair",
                    lease_ms=self.claim_lease_ms,
                    expected_binding=binding_ref,
                    **({"catalog_quota": prep} if isinstance(prep, CatalogQuotaAdmission) else {}),
                )
                claim_window_id = window.id
            except TaskStoreError as exc:
                if self.dispatch_settler is not None:
                    self.dispatch_settler(task.id, False)
                if str(exc) in {"task_already_claimed", "unknown_claim_task_held", "window_wip_limit_reached"}:
                    raise ConflictRepairPending(str(exc)) from exc
                if str(exc).startswith("QUOTA_WAIT") or str(exc) in {
                        "quota_resume_requires_fresh_reservation", "quota_resume_requires_fresh_evidence"}:
                    # Admission holds and a quota-paused checkpoint still waiting for a fresh
                    # reservation are temporary, exactly as for ordinary dispatch.
                    raise ConflictRepairPending("conflict_repair_quota_wait") from exc
                return False
            if self.dispatch_settler is not None:
                self.dispatch_settler(task.id, True)

            dur_svc = self.durable_service_factory()
            def execute():
                if resuming:
                    return dur_svc.resume_single(task_id=task.id, lease_owner="conflict-repair")
                return dur_svc.execute_durable_single(
                    task.id, workspace_root=str(self.workspace_root), lease_owner="conflict-repair",
                    preprepared_worktree=task_wt,
                )

            outcome = execute_with_claim_heartbeat(
                self.control_store, window_id=claim_window_id, task_id=task.id, owner="conflict-repair",
                epoch=claim_epoch, lease_ms=self.claim_lease_ms, execute=execute,
            )
            failure_classification = str(getattr(outcome, "failure_classification", "") or "")
            if not getattr(outcome, "success", False) and failure_classification == "quota_paused":
                raise ConflictRepairPending("conflict_repair_quota_wait")
            if not getattr(outcome, "success", False):
                if not failure_classification:
                    failure_classification = str(self.store.get_task(task.id).failure_classification or "")
                if is_host_failure_class(failure_classification):
                    raise ConflictRepairHostFailure(failure_classification.strip().lower())
                return False
            if (not self.control_store.renew_claim(
                        window_id=claim_window_id, task_id=task.id, owner="conflict-repair",
                        epoch=claim_epoch, lease_ms=self.claim_lease_ms,
                    )):
                return False

            files = self._resolution_bytes(task_wt, conflicted_files)
            if files is None:
                return False
            sealed = self._resolution_hashes(files)
            self.store._bind_artifact_evidence(
                task.id, category="ConflictRepairResolution", label=task.execution_id, document=sealed,
            )
            self._write_resolutions(wt_path, files)
            succeeded = True
            return True
        except (ConflictRepairPending, ConflictRepairHostFailure):
            raise
        except Exception:
            return False
        finally:
            if claim_window_id and self.usage_reconciler is not None:
                try:
                    self.usage_reconciler(self.store.get_task(task.id))
                except Exception:
                    pass
            if claim_window_id:
                try:
                    self.control_store.complete_task_claim(
                        window_id=claim_window_id,
                        task_id=task.id,
                        owner="conflict-repair",
                        epoch=claim_epoch,
                        result="SUCCEEDED" if succeeded else "FAILED",
                    )
                except Exception:
                    pass

    def _has_durable_run(self, task_id: str) -> bool:
        with self.store._lock:
            return self.store._conn.execute(
                "SELECT 1 FROM durable_runs WHERE task_id=? LIMIT 1", (task_id,)).fetchone() is not None

    def _settle_surviving_claim(self, task_id: str) -> None:
        """Reconcile usage and settle a claim a restart left ACTIVE on a completed attempt."""
        claim = self.control_store._conn.execute(
            "SELECT window_id, epoch FROM platform_coordinator_claims "
            "WHERE task_id = ? AND owner = 'conflict-repair' AND status = 'ACTIVE'", (task_id,)).fetchone()
        if claim is None:
            return
        if self.usage_reconciler is not None:
            try:
                self.usage_reconciler(self.store.get_task(task_id))
            except Exception:
                pass
        try:
            self.control_store.complete_task_claim(
                window_id=claim["window_id"], task_id=task_id, owner="conflict-repair",
                epoch=int(claim["epoch"]), result="SUCCEEDED",
            )
        except Exception:
            pass

    @staticmethod
    def _probe(pr_number):
        from .goal_service import PlannedTask

        return PlannedTask(
            id=f"conflict-probe-{pr_number}",
            title=f"Resolve merge conflict for PR #{pr_number}",
            instruction="Resolve the merge while preserving the behavior from both sides.",
            agent_role="coder",
        )

    def _reroute_quota_held(self, task, goal, pr_number, head_sha):
        from .goal_service import _reroute_guard_skip
        from .model_router import model_identity, store_groups

        if task.status != "QUEUED" or self._has_durable_run(task.id):
            return
        events = self.store.get_events(task.id)
        if any(e.type == "MODEL_SELECTED" and e.metadata.get("reroute_reason") == "quota_hold" for e in events):
            return
        selected = next((e.metadata for e in reversed(events) if e.type == "MODEL_SELECTED"
                         and e.metadata.get("binding_ref") == task.binding_ref), {})
        if not selected:
            return
        probe = self._probe(pr_number)
        held_tier = selected.get("tier")
        try:
            decision = self.model_resolver(
                probe, goal=goal, quota_held_binding=task.binding_ref,
                quota_preferred_tier=held_tier if type(held_tier) is int else 0,
                probe_availability=False,
            )
        except TaskStoreError:
            return
        groups = store_groups(self.store)
        same_model = bool(selected.get("model_id")) and model_identity(
            str(decision.get("model_id") or ""), groups) == model_identity(str(selected["model_id"]), groups)
        if (not decision.get("binding_ref") or decision["binding_ref"] == task.binding_ref or same_model
                or (decision.get("liveness") or {}).get("fallback")
                or type(decision.get("tier")) is not int or decision["tier"] < probe.difficulty):
            return
        if _reroute_guard_skip(self, decision)[0]:
            return
        native = decision["executor_kind"] in {"codex", "claude_code"}
        self.control_store.reroute_held_task(
            task.id, expected_binding=task.binding_ref, binding_ref=decision["binding_ref"],
            executor_kind=decision["executor_kind"], branch=head_sha if native else "",
            selection=dict(decision, reroute_reason="quota_hold", from_binding=task.binding_ref,
                           held_tier=held_tier, required_tier=probe.difficulty,
                           hold=self.control_store.quota_hold(task.id)),
        )

    def _create_attempt(self, *, key, attempt, goal, window, repository, pr_number, head_sha):
        probe = self._probe(pr_number)
        route = self.model_resolver(probe, goal=goal)
        if not isinstance(route, Mapping):
            return None
        executor_kind = str(route.get("executor_kind") or "").strip()
        binding_ref = str(route.get("binding_ref") or route.get("binding_id") or "").strip()
        if executor_kind not in {"opencode", "codex", "claude_code"} or not binding_ref:
            return None
        file_list = ", ".join(attempt["conflicted_files"])
        title = (
            f"Resolve merge conflict for PR #{pr_number} ({repository}) in [{file_list}]: "
            "remove all conflict markers, preserve both sides, never git commit/push/reset, "
            "and do not edit unrelated files."
        )
        with self.store._lock:
            conn = self.store._conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self.store.find_by_idempotency_key(key)
                if existing is not None:
                    conn.commit()
                    return existing
                task = self.store.create_task(
                    title=title[:500], repository=repository, executor_kind=executor_kind,
                    orchestration_mode="single", binding_ref=binding_ref, permission_profile="AUTONOMOUS_WINDOW",
                    policy_ref=window.policy_id, branch=head_sha, idempotency_key=key,
                )
                self.control_store.link_goal_task(
                    goal.id, goal_revision=goal.revision, plan_task_id=key, task_id=task.id,
                    dependencies=(), seq=9000 + pr_number,
                )
                self.store._bind_artifact_evidence(
                    task.id, category="ConflictRepairAttempt", label=task.execution_id, document=attempt,
                )
                self.store.add_event(
                    task.id, event_type="MODEL_SELECTED", title="Conflict repair model selected",
                    metadata={**route, "binding_ref": binding_ref},
                )
                conn.commit()
                return self.store.get_task(task.id)
            except BaseException:
                conn.rollback()
                raise

    @staticmethod
    def _resolution_bytes(task_wt: Path, conflicted_files: tuple[str, ...]) -> dict[str, bytes] | None:
        """Read only contained, marker-free conflict paths from the retained attempt."""
        if not task_wt.is_dir() or _has_conflict_markers(task_wt, conflicted_files):
            return None
        root = task_wt.resolve()
        files = {}
        for rel in conflicted_files:
            src = (root / rel).resolve()
            if root not in src.parents or not src.is_file():
                return None
            files[rel] = src.read_bytes()
        return files

    @staticmethod
    def _resolution_hashes(files: dict[str, bytes]) -> dict[str, str]:
        return {name: hashlib.sha256(content).hexdigest() for name, content in files.items()}

    @staticmethod
    def _write_resolutions(wt_path: Path, files: dict[str, bytes]) -> None:
        root = wt_path.resolve()
        for rel, content in files.items():
            dst = (root / rel).resolve()
            if root not in dst.parents:
                raise TaskStoreError("conflict_repair_target_outside_worktree")
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(content)
