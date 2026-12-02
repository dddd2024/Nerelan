"""GitHub-independent local validation evidence and deliverable export.

Reuses native Git worktrees and existing TaskStore evidence (no second task system).
Runs deterministic validation commands inside the task's isolated worktree, persists
ValidationCommand evidence, commits verified changes to a non-destructive local branch
(never main/master or the user's checked-out branch), exports a unified .patch and
delivery_manifest.json, and persists a LocalDelivery evidence record.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid
from typing import Any, Sequence

from .run_store import TaskStore, TaskStoreError

_PROTECTED_BRANCHES = frozenset({"main", "master"})
_BRANCH_SAFE = re.compile(r"[^A-Za-z0-9._/-]+")
_RUNTIME_IGNORE_PREFIXES = (".platform_v1_runtime/", "__pycache__/", ".pytest_cache/")


@dataclass(frozen=True)
class ValidationCommandOutcome:
    command: tuple[str, ...]
    returncode: int
    duration_ms: int
    stdout_excerpt: str
    stderr_excerpt: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": list(self.command),
            "returncode": self.returncode,
            "duration_ms": self.duration_ms,
            "stdout_excerpt": self.stdout_excerpt,
            "stderr_excerpt": self.stderr_excerpt,
        }


@dataclass(frozen=True)
class LocalDeliveryResult:
    status: str  # "DELIVERED" or "FAILED"
    reason: str
    goal_id: str
    task_id: str
    repository: str
    branch: str = ""
    commit_sha: str = ""
    patch_path: str = ""
    manifest_path: str = ""
    changed_files: tuple[str, ...] = ()
    validations: tuple[ValidationCommandOutcome, ...] = ()


def _run_git(args: Sequence[str], *, cwd: Path, timeout: int = 60) -> subprocess.CompletedProcess[str]:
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


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _default_delivery_branch(goal_id: str, task_id: str) -> str:
    raw = f"nerelan/{goal_id}-{task_id}"
    cleaned = _BRANCH_SAFE.sub("-", raw).strip("/-")
    return cleaned[:120]


def _status_paths(worktree: Path) -> list[str]:
    res = _run_git(["status", "--porcelain=v1", "--untracked-files=all"], cwd=worktree)
    if res.returncode != 0:
        return []
    paths: list[str] = []
    for line in res.stdout.splitlines():
        if len(line) < 4:
            continue
        rel = line[3:].strip().split(" -> ")[-1].strip('"').replace("\\", "/")
        if not rel or any(rel.startswith(prefix) or f"/{prefix}" in rel for prefix in _RUNTIME_IGNORE_PREFIXES):
            continue
        paths.append(rel)
    return paths


def deliver_local_workspace(
    store: TaskStore,
    *,
    task_id: str,
    goal_id: str,
    worktree_path: str | Path,
    repo_dir: str | Path,
    delivery_root: str | Path,
    validation_commands: Sequence[Sequence[str]] = (),
    target_branch: str = "",
    validation_timeout_seconds: int = 300,
) -> LocalDeliveryResult:
    """Validate an isolated task worktree and deliver it locally without GitHub."""
    task = store.get_task(task_id)
    wt = Path(worktree_path).resolve()
    repo = Path(repo_dir).resolve()
    out_root = Path(delivery_root).resolve()

    if not wt.exists() or not wt.is_dir():
        return LocalDeliveryResult("FAILED", "worktree_missing", goal_id, task_id, task.repository)

    branch = (target_branch or _default_delivery_branch(goal_id, task_id)).strip()
    if not branch or branch in _PROTECTED_BRANCHES or branch.startswith("refs/"):
        return LocalDeliveryResult("FAILED", "protected_or_invalid_delivery_branch", goal_id, task_id, task.repository)

    # Refuse overwriting whatever branch is currently checked out in repo_dir.
    checked_out = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo)
    if checked_out.returncode == 0 and checked_out.stdout.strip() == branch:
        return LocalDeliveryResult("FAILED", "delivery_branch_currently_checked_out", goal_id, task_id, task.repository)

    base_res = _run_git(["rev-parse", "HEAD"], cwd=wt)
    if base_res.returncode != 0 or not base_res.stdout.strip():
        return LocalDeliveryResult("FAILED", "worktree_head_unavailable", goal_id, task_id, task.repository)
    base_sha = base_res.stdout.strip()

    # 1. Run deterministic validation commands and persist ValidationCommand evidence.
    outcomes: list[ValidationCommandOutcome] = []
    for raw_cmd in validation_commands:
        cmd = tuple(str(tok) for tok in raw_cmd if str(tok).strip())
        if not cmd:
            continue
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                list(cmd),
                cwd=str(wt),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=validation_timeout_seconds,
                check=False,
            )
            rc = proc.returncode
            out_ex = (proc.stdout or "")[-1000:]
            err_ex = (proc.stderr or "")[-1000:]
        except subprocess.TimeoutExpired as exc:
            rc = -1
            out_ex = str(exc.stdout or "")[-500:]
            err_ex = f"timeout_after_{validation_timeout_seconds}s"
        dur_ms = int((time.monotonic() - t0) * 1000)
        outcome = ValidationCommandOutcome(cmd, rc, dur_ms, out_ex, err_ex)
        outcomes.append(outcome)
        store.add_evidence(
            task_id,
            category="ValidationCommand",
            label=" ".join(cmd)[:120],
            value=f"rc={rc} ({dur_ms}ms)",
            status="PASSED" if rc == 0 else "FAILED",
            detail=json.dumps(outcome.to_dict(), ensure_ascii=False),
        )
        if rc != 0:
            return LocalDeliveryResult(
                "FAILED",
                "validation_command_failed",
                goal_id,
                task_id,
                task.repository,
                validations=tuple(outcomes),
            )

    # 2. Verify actual non-runtime changes exist and pass git diff --cached --check.
    changed = tuple(_status_paths(wt))
    if not changed:
        return LocalDeliveryResult(
            "FAILED",
            "no_deliverable_changes",
            goal_id,
            task_id,
            task.repository,
            validations=tuple(outcomes),
        )

    add_res = _run_git(["add", "--", *changed], cwd=wt)
    if add_res.returncode != 0:
        return LocalDeliveryResult(
            "FAILED",
            "git_stage_failed",
            goal_id,
            task_id,
            task.repository,
            changed_files=changed,
            validations=tuple(outcomes),
        )

    diff_check = _run_git(["diff", "--cached", "--check"], cwd=wt)
    if diff_check.returncode != 0:
        return LocalDeliveryResult(
            "FAILED",
            "git_diff_check_failed",
            goal_id,
            task_id,
            task.repository,
            changed_files=changed,
            validations=tuple(outcomes),
        )

    commit_msg = f"nerelan({goal_id}): deliver task {task_id}"
    commit_res = _run_git(["commit", "-m", commit_msg], cwd=wt)
    if commit_res.returncode != 0:
        return LocalDeliveryResult(
            "FAILED",
            "git_commit_failed",
            goal_id,
            task_id,
            task.repository,
            changed_files=changed,
            validations=tuple(outcomes),
        )

    head_res = _run_git(["rev-parse", "HEAD"], cwd=wt)
    if head_res.returncode != 0 or not head_res.stdout.strip():
        return LocalDeliveryResult("FAILED", "commit_sha_unavailable", goal_id, task_id, task.repository)
    commit_sha = head_res.stdout.strip()

    # 3. Create/update non-destructive local delivery branch in repo_dir.
    branch_res = _run_git(["branch", "-f", branch, commit_sha], cwd=repo)
    if branch_res.returncode != 0:
        return LocalDeliveryResult(
            "FAILED",
            "local_branch_create_failed",
            goal_id,
            task_id,
            task.repository,
            commit_sha=commit_sha,
            changed_files=changed,
            validations=tuple(outcomes),
        )

    # 4. Export unified patch + delivery_manifest.json atomically.
    patch_res = _run_git(["format-patch", "-1", commit_sha, "--stdout"], cwd=wt)
    if patch_res.returncode != 0:
        return LocalDeliveryResult(
            "FAILED",
            "patch_export_failed",
            goal_id,
            task_id,
            task.repository,
            branch=branch,
            commit_sha=commit_sha,
            changed_files=changed,
            validations=tuple(outcomes),
        )

    delivery_dir = out_root / goal_id
    patch_path = delivery_dir / f"{task_id}.patch"
    manifest_path = delivery_dir / "delivery_manifest.json"
    _atomic_write_text(patch_path, patch_res.stdout)
    manifest = {
        "goal_id": goal_id,
        "task_id": task_id,
        "repository": task.repository,
        "base_sha": base_sha,
        "commit_sha": commit_sha,
        "branch": branch,
        "changed_files": list(changed),
        "patch_path": str(patch_path),
        "validations": [o.to_dict() for o in outcomes],
    }
    _atomic_write_text(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")

    # 5. Persist durable LocalDelivery evidence on TaskStore.
    try:
        store.add_evidence(
            task_id,
            category="LocalDelivery",
            label=branch,
            value=commit_sha,
            status="DELIVERED",
            detail=json.dumps(manifest, ensure_ascii=False),
        )
    except TaskStoreError:
        pass

    return LocalDeliveryResult(
        status="DELIVERED",
        reason="local_delivery_succeeded",
        goal_id=goal_id,
        task_id=task_id,
        repository=task.repository,
        branch=branch,
        commit_sha=commit_sha,
        patch_path=str(patch_path),
        manifest_path=str(manifest_path),
        changed_files=changed,
        validations=tuple(outcomes),
    )
