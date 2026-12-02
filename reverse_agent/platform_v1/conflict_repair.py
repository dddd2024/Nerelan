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
        repo_dir: str | Path,
        worktree_root: str | Path,
        resolver: ConflictResolver,
        validation_commands: Sequence[Sequence[str]] = (),
        push_remote: str = "origin",
        max_rounds: int = MAX_CONFLICT_REPAIR_ROUNDS,
        pr_branch_lookup: Callable[[Mapping[str, Any]], str | None] | None = None,
    ) -> None:
        self.control_store = control_store
        self.repo_dir = Path(repo_dir).resolve()
        self.worktree_root = Path(worktree_root).resolve()
        self.resolver = resolver
        self.validation_commands = tuple(tuple(cmd) for cmd in validation_commands)
        self.push_remote = push_remote
        self.max_rounds = max(1, int(max_rounds))
        self.pr_branch_lookup = pr_branch_lookup

    def _ensure_commits_fetched(self, head_sha: str, main_sha: str, branch: str | None) -> bool:
        for sha in (head_sha, main_sha):
            check = _run_git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=self.repo_dir)
            if check.returncode != 0:
                refspecs = ["main"] + ([branch] if branch else [])
                _run_git(["fetch", self.push_remote, *refspecs], cwd=self.repo_dir)
                recheck = _run_git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=self.repo_dir)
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

        if not self._ensure_commits_fetched(head_sha, main_sha, branch):
            self._mark_failed(identity, "conflict_repair_commits_unavailable")
            return ConflictRepairResult("FAILED", "conflict_repair_commits_unavailable", head_sha)

        self.worktree_root.mkdir(parents=True, exist_ok=True)
        wt_path = self.worktree_root / f"conflict-{pr_number}-{uuid.uuid4().hex[:8]}"
        add_res = _run_git(["worktree", "add", "--detach", str(wt_path), head_sha], cwd=self.repo_dir)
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
                ok = bool(self.resolver(wt_path, conflicted, context))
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

            for cmd in self.validation_commands:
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
            _run_git(["worktree", "remove", "--force", str(wt_path)], cwd=self.repo_dir)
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
