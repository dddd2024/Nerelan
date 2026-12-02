"""Bounded autonomous DIRTY-PR merge-conflict repair.

Reuses native Git merge, isolated linked worktrees, existing validation commands,
and an injected/routed agent resolver callback. Never rebases, never force-pushes,
never repairs R2 governance or R3 sensitive paths, and fails closed if conflict
markers remain or deterministic checks fail.
"""
from __future__ import annotations

import fnmatch
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .run_store import TaskStoreError

MAX_CONFLICT_REPAIR_ROUNDS = 2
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


@dataclass(frozen=True)
class ConflictRepairResult:
    status: str  # "REPAIRED", "AUTO_MERGED", "SKIPPED", "FAILED"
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
                context = {
                    "repository": repository,
                    "goal_id": goal_id,
                    "pr_number": pr_number,
                    "head_sha": head_sha,
                    "main_sha": main_sha,
                    "conflicted_files": conflicted,
                }
                try:
                    ok = bool(self.resolver(wt_path, conflicted, context))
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
                touched_paths: list[str] = []
                untracked_paths: list[str] = []
                for raw_line in status_res.stdout.splitlines():
                    if len(raw_line) >= 4:
                        code = raw_line[:2]
                        rel = raw_line[3:].strip().split(" -> ")[-1].strip('"')
                        if rel:
                            touched_paths.append(rel)
                            if code == "??":
                                untracked_paths.append(rel)
                if any(is_protected_conflict_path(p) for p in touched_paths):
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

            if push:
                # Non-force push: naturally fails if remote branch moved past head_sha.
                push_res = _run_git(
                    ["push", self.push_remote, f"HEAD:refs/heads/{branch}"],
                    cwd=wt_path,
                )
                if push_res.returncode != 0:
                    self._mark_failed(identity, "conflict_repair_push_failed")
                    return ConflictRepairResult(
                        "FAILED", "conflict_repair_push_failed", head_sha, conflicted_files=conflicted
                    )

            next_round = int(landing.get("review_round") or 1) + 1
            new_state = self.control_store.complete_conflict_repair_landing(
                old_identity=identity,
                repository=repository,
                goal_id=goal_id,
                pr_number=pr_number,
                new_head_sha=new_head_sha,
                review_round=next_round,
            )
            return ConflictRepairResult(
                status="AUTO_MERGED" if auto_merged else "REPAIRED",
                reason="conflict_repaired",
                old_head_sha=head_sha,
                new_head_sha=new_head_sha,
                conflicted_files=conflicted,
                new_landing_identity=str(new_state.get("identity") or ""),
            )
        finally:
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
        quota_preparer: Callable[[Any], Mapping[str, Any] | None] | None = None,
        dispatch_settler: Callable[[str, bool], None] | None = None,
        usage_reconciler: Callable[[Any], Any] | None = None,
    ) -> None:
        self.store = store
        self.control_store = control_store
        self.durable_service_factory = durable_service_factory
        self.model_resolver = model_resolver
        self.workspace_root = Path(workspace_root).resolve()
        self.repo_dir_resolver = repo_dir_resolver
        self.quota_preparer = quota_preparer
        self.dispatch_settler = dispatch_settler
        self.usage_reconciler = usage_reconciler

    def __call__(
        self,
        wt_path: Path,
        conflicted_files: tuple[str, ...],
        context: Mapping[str, Any],
    ) -> bool:
        try:
            return self._resolve_impl(wt_path, conflicted_files, context)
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

        goal = None
        if goal_id:
            try:
                goal = self.control_store.get_goal(goal_id)
            except Exception:
                goal = None

        # 1. Route via official model_router using a lightweight read-only probe.
        from types import SimpleNamespace
        probe = SimpleNamespace(
            id=f"conflict-probe-{pr_number}",
            kind="implementation",
            agent_role="coder",
            artifact_input=None,
            repository=repository,
            title=f"Resolve merge conflict for PR #{pr_number}",
            description="",
            model_binding_id="",
            binding_ref="",
            executor_kind="",
            policy_ref="",
        )
        try:
            route = self.model_resolver(probe, goal=goal)
        except Exception:
            return False
        if not isinstance(route, Mapping):
            return False
        executor_kind = str(route.get("executor_kind") or "").strip()
        binding_ref = str(route.get("binding_ref") or route.get("binding_id") or "").strip()
        model_profile_ref = (
            ""
            if executor_kind in {"codex", "claude_code"} or binding_ref
            else str(route.get("model_profile_ref") or route.get("model_id") or "").strip()
        )
        policy_ref = str(route.get("policy_ref") or "").strip()
        if not executor_kind:
            return False

        # 2. Persist a real TaskStore task so execution, lease, usage, and evidence are durable.
        file_list = ", ".join(conflicted_files)
        title = (
            f"Resolve merge conflict for PR #{pr_number} ({repository}) in [{file_list}]: "
            "remove all conflict markers, preserve both sides, never git commit/push/reset, "
            "and do not edit unrelated files."
        )
        task = self.store.create_task(
            title=title[:500],
            repository=repository,
            executor_kind=executor_kind,
            orchestration_mode="single",
            binding_ref=binding_ref,
            model_profile_ref=model_profile_ref,
            policy_ref=policy_ref,
        )

        # 3. Official quota admission + real budget reservation claim under the active window.
        if self.quota_preparer is not None:
            try:
                prep = self.quota_preparer(task)
            except Exception:
                if self.dispatch_settler is not None:
                    self.dispatch_settler(task.id, False)
                return False
            if isinstance(prep, Mapping) and (
                prep.get("status") in {"QUOTA_WAIT", "BLOCKED"} or prep.get("hold")
            ):
                if self.dispatch_settler is not None:
                    self.dispatch_settler(task.id, False)
                return False

        # 4. Prepare a task-named linked worktree (<workspace_root>/<task.id>) so native
        #    executors' worktree.name == task_id and HEAD == base_sha invariants stay intact.
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        task_wt = (self.workspace_root / task.id).resolve()
        add_res = _run_git(["worktree", "add", "--detach", str(task_wt), head_sha], cwd=repo_dir)
        if add_res.returncode != 0:
            if self.dispatch_settler is not None:
                self.dispatch_settler(task.id, False)
            return False

        claim_window_id = ""
        claim_epoch = 0
        linked_goal = False
        succeeded = False
        try:
            merge_res = _run_git(["merge", "--no-commit", "--no-ff", main_sha], cwd=task_wt)
            if merge_res.returncode == 0 and not _unmerged_files(task_wt):
                if self.dispatch_settler is not None:
                    self.dispatch_settler(task.id, False)
                return False

            window = self.control_store.active_window() if hasattr(self.control_store, "active_window") else None
            if hasattr(self.control_store, "claim_task"):
                if window is None:
                    if self.dispatch_settler is not None:
                        self.dispatch_settler(task.id, False)
                    return False
                if goal is not None and hasattr(self.control_store, "link_goal_task"):
                    self.control_store.link_goal_task(
                        goal.id,
                        goal_revision=goal.revision,
                        plan_task_id=f"conflict-repair-pr-{pr_number}-{task.id}",
                        task_id=task.id,
                        dependencies=(),
                        seq=9000 + pr_number,
                    )
                    linked_goal = True
                try:
                    claim_epoch, _ = self.control_store.claim_task(
                        window_id=window.id,
                        task_id=task.id,
                        owner="conflict-repair",
                        lease_ms=600_000,
                    )
                    claim_window_id = window.id
                except Exception:
                    if self.dispatch_settler is not None:
                        self.dispatch_settler(task.id, False)
                    return False
            if self.dispatch_settler is not None:
                self.dispatch_settler(task.id, True)

            dur_svc = self.durable_service_factory()
            outcome = dur_svc.execute_durable_single(
                task.id,
                workspace_root=str(self.workspace_root),
                lease_owner="conflict-repair",
                preprepared_worktree=task_wt,
            )
            if not getattr(outcome, "success", False):
                return False

            # 5. Copy ONLY the exact conflicted_files (verified marker-free & contained) back to wt_path.
            if _has_conflict_markers(task_wt, conflicted_files):
                return False
            wt_resolved = wt_path.resolve()
            task_wt_resolved = task_wt.resolve()
            for rel in conflicted_files:
                src = (task_wt_resolved / rel).resolve()
                dst = (wt_resolved / rel).resolve()
                if task_wt_resolved not in src.parents or wt_resolved not in dst.parents:
                    return False
                if not src.exists() or not src.is_file():
                    return False
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            succeeded = True
            return True
        except Exception:
            return False
        finally:
            if claim_window_id and hasattr(self.control_store, "complete_task_claim"):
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
            if linked_goal:
                # Always unlink the ephemeral conflict-repair task so it can never be
                # re-scheduled by runnable_tasks() or block normal goal completion.
                try:
                    with self.store._lock:
                        self.store._conn.execute(
                            "DELETE FROM platform_goal_task_links WHERE task_id = ?",
                            (task.id,),
                        )
                except Exception:
                    pass
            if self.usage_reconciler is not None:
                try:
                    self.usage_reconciler(self.store.get_task(task.id))
                except Exception:
                    pass
            _run_git(["worktree", "remove", "--force", str(task_wt)], cwd=repo_dir)
            if task_wt.exists():
                shutil.rmtree(task_wt, ignore_errors=True)
