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
_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_RUNTIME_IGNORE_DIRS = frozenset({".platform_v1_runtime", "__pycache__", ".pytest_cache"})


def _is_runtime_ignored_path(rel: str) -> bool:
    parts = [p for p in rel.split("/") if p]
    if not parts:
        return True
    if any(p in _RUNTIME_IGNORE_DIRS for p in parts):
        return True
    leaf = parts[-1]
    return leaf == ".coverage" or leaf.startswith(".coverage.")


@dataclass(frozen=True)
class ValidationCommandOutcome:
    command: tuple[str, ...]
    returncode: int
    duration_ms: int
    stdout_excerpt: str
    stderr_excerpt: str
    trials: tuple[dict, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": list(self.command),
            "returncode": self.returncode,
            "duration_ms": self.duration_ms,
            "stdout_excerpt": self.stdout_excerpt,
            "stderr_excerpt": self.stderr_excerpt,
            **({"trials": list(self.trials)} if self.trials else {}),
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
    first_version: bool = False


def _run_git(
    args: Sequence[str], *, cwd: Path, timeout: int = 60, text: bool = True,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=text,
        encoding="utf-8" if text else None,
        errors="replace" if text else None,
        timeout=timeout,
        check=False,
    )


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        tmp.write_bytes(content)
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
    res = _run_git(["status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all"], cwd=worktree)
    if res.returncode != 0:
        return []
    paths: list[str] = []
    for entry in res.stdout.split("\x00"):
        if len(entry) < 4:
            continue
        rel = entry[3:].replace("\\", "/")
        if not rel or _is_runtime_ignored_path(rel):
            continue
        paths.append(rel)
    return paths


def _git_common_dir(path: Path) -> Path | None:
    res = _run_git(["rev-parse", "--git-common-dir"], cwd=path)
    if res.returncode != 0 or not res.stdout.strip():
        return None
    common = Path(res.stdout.strip())
    if not common.is_absolute():
        common = path / common
    try:
        return common.resolve(strict=True)
    except (OSError, RuntimeError):
        return None


def _decode_excerpt(value: Any, limit: int = 1000) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")[-limit:]
    return str(value or "")[-limit:]


def deliver_local_workspace(
    store: TaskStore,
    *,
    task_id: str,
    goal_id: str,
    worktree_path: str | Path,
    repo_dir: str | Path,
    delivery_root: str | Path,
    validation_commands: Sequence[Sequence[str]] = (),
    validation_profile: str = "",
    app_request: str = "",
    target_branch: str = "",
    validation_timeout_seconds: int = 300,
    allow_unvalidated: bool = False,
) -> LocalDeliveryResult:
    """Validate an isolated detached task worktree and deliver it locally without GitHub.

    Idempotent & crash-recoverable: if a prior attempt already committed this exact
    (goal_id, task_id) delivery commit inside the detached worktree and crashed before
    branch/patch/manifest/evidence completed, re-running resumes from that commit without
    failing on a clean worktree or duplicating LocalDelivery evidence.
    """
    task = store.get_task(task_id)
    wt = Path(worktree_path).resolve()
    repo = Path(repo_dir).resolve()
    out_root = Path(delivery_root).resolve()

    if not _SAFE_SEGMENT.fullmatch(goal_id) or not _SAFE_SEGMENT.fullmatch(task_id):
        return LocalDeliveryResult("FAILED", "invalid_delivery_identifier", goal_id, task_id, task.repository)

    delivery_dir = (out_root / goal_id).resolve()
    if out_root not in delivery_dir.parents:
        return LocalDeliveryResult("FAILED", "invalid_delivery_identifier", goal_id, task_id, task.repository)

    patch_path = delivery_dir / f"{task_id}.patch"
    manifest_path = delivery_dir / f"{task_id}.manifest.json"

    if not wt.exists() or not wt.is_dir():
        return LocalDeliveryResult("FAILED", "worktree_missing", goal_id, task_id, task.repository)

    # Confine worktree_path: must be a detached linked worktree of repo_dir, never main checkout (or subdir) or unrelated repo.
    wt_top_res = _run_git(["rev-parse", "--show-toplevel"], cwd=wt)
    repo_top_res = _run_git(["rev-parse", "--show-toplevel"], cwd=repo)
    if wt_top_res.returncode != 0 or repo_top_res.returncode != 0:
        return LocalDeliveryResult("FAILED", "worktree_repository_mismatch", goal_id, task_id, task.repository)
    if Path(wt_top_res.stdout.strip()).resolve() == Path(repo_top_res.stdout.strip()).resolve():
        return LocalDeliveryResult("FAILED", "worktree_cannot_be_main_checkout", goal_id, task_id, task.repository)
    wt_common = _git_common_dir(wt)
    repo_common = _git_common_dir(repo)
    if wt_common is None or repo_common is None or wt_common != repo_common:
        return LocalDeliveryResult("FAILED", "worktree_repository_mismatch", goal_id, task_id, task.repository)
    wt_branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=wt)
    if wt_branch.returncode != 0 or wt_branch.stdout.strip() != "HEAD":
        return LocalDeliveryResult("FAILED", "worktree_must_be_detached", goal_id, task_id, task.repository)

    # Restrict delivery branches strictly to the nerelan/ namespace and validate ref format.
    branch = (target_branch or _default_delivery_branch(goal_id, task_id)).strip()
    if (
        not branch
        or branch in _PROTECTED_BRANCHES
        or branch.startswith("-")
        or branch.startswith("refs/")
        or not branch.startswith("nerelan/")
        or ".." in branch
    ):
        return LocalDeliveryResult("FAILED", "protected_or_invalid_delivery_branch", goal_id, task_id, task.repository)
    ref_ok = _run_git(["check-ref-format", "--branch", branch], cwd=repo)
    if ref_ok.returncode != 0:
        return LocalDeliveryResult("FAILED", "protected_or_invalid_delivery_branch", goal_id, task_id, task.repository)

    # Refuse overwriting whatever branch is currently checked out in repo_dir.
    checked_out = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo)
    if checked_out.returncode == 0 and checked_out.stdout.strip() == branch:
        return LocalDeliveryResult("FAILED", "delivery_branch_currently_checked_out", goal_id, task_id, task.repository)

    normalized_cmds = [
        tuple(str(tok) for tok in raw_cmd if str(tok).strip())
        for raw_cmd in validation_commands
    ]
    normalized_cmds = [cmd for cmd in normalized_cmds if cmd]
    if validation_profile:
        from .repository_workspace import PROJECT_CHECKS
        if normalized_cmds or validation_profile not in PROJECT_CHECKS:
            return LocalDeliveryResult("FAILED", "project_validation_unavailable", goal_id, task_id, task.repository)
        normalized_cmds = [(PROJECT_CHECKS[validation_profile],)]
    if not normalized_cmds and not allow_unvalidated:
        return LocalDeliveryResult("FAILED", "validation_commands_required", goal_id, task_id, task.repository)

    base_res = _run_git(["rev-parse", "HEAD"], cwd=wt)
    if base_res.returncode != 0 or not base_res.stdout.strip():
        return LocalDeliveryResult("FAILED", "worktree_head_unavailable", goal_id, task_id, task.repository)
    head_sha = base_res.stdout.strip()
    commit_msg = f"nerelan({goal_id}): deliver task {task_id}"

    recorded = next((ev for ev in task.evidence_refs if ev.get("category") == "LocalDelivery"), None)
    prior_manifest = None
    outcomes: list[ValidationCommandOutcome] = []
    if recorded is not None or manifest_path.exists():
        try:
            raw = recorded["detail"] if recorded is not None else manifest_path.read_text(encoding="utf-8")
            prior_manifest = json.loads(raw)
            if any(prior_manifest.get(key) != expected for key, expected in {
                "task_id": task_id, "goal_id": goal_id, "repository": task.repository,
                "commit_sha": head_sha, "branch": branch, "patch_path": str(patch_path),
                "manifest_path": str(manifest_path),
            }.items()):
                return LocalDeliveryResult("FAILED", "delivery_identity_changed", goal_id, task_id, task.repository)
            if recorded is not None:
                outcomes = [ValidationCommandOutcome(**item) for item in prior_manifest["validations"]]
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            return LocalDeliveryResult("FAILED", "delivery_manifest_invalid", goal_id, task_id, task.repository)

    # The commit binds the target branch before any refs or exported files are written.
    subject = _run_git(["log", "-1", "--format=%s", "HEAD"], cwd=wt)
    if subject.returncode != 0:
        return LocalDeliveryResult("FAILED", "worktree_head_unavailable", goal_id, task_id, task.repository)
    resuming_commit = subject.stdout.rstrip("\n") == commit_msg
    if resuming_commit:
        trailer = _run_git(["log", "-1", "--format=%(trailers:key=Nerelan-Delivery-Branch,valueonly)", "HEAD"], cwd=wt)
        original_branch = trailer.stdout.strip()
        if trailer.returncode != 0 or (not original_branch and prior_manifest is None):
            return LocalDeliveryResult("FAILED", "delivery_branch_unconfirmed", goal_id, task_id, task.repository)
        if original_branch and original_branch != branch:
            return LocalDeliveryResult("FAILED", "delivery_identity_changed", goal_id, task_id, task.repository)
    changed = () if resuming_commit else tuple(_status_paths(wt))
    if not resuming_commit and not changed:
        return LocalDeliveryResult("FAILED", "no_deliverable_changes", goal_id, task_id, task.repository)

    # 1. Run deterministic validation commands and persist ValidationCommand evidence.
    checked_tree = ""
    for cmd in normalized_cmds if recorded is None else ():
        t0 = time.monotonic()
        trials = ()
        if validation_profile == "offline_html":
            from .local_apps import check_app, trial_app
            rc, out_ex, err_ex, checked_tree = check_app(wt, head_sha)
            if rc == 0:
                trials = trial_app(wt, checked_tree, app_request)
                if trials[0]["state"] != "passed" or any(t["state"] == "failed" for t in trials):
                    rc, err_ex = 1, "自动试用发现问题或未能打开网页。"
                out_ex = "页面结构和脚本语法检查通过。"
        elif validation_profile:
            from .functional_validation import check_local_delivery
            rc, out_ex, err_ex, checked_tree = check_local_delivery(validation_profile, wt, head_sha)
        else:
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
                out_ex = _decode_excerpt(proc.stdout)
                err_ex = _decode_excerpt(proc.stderr)
            except subprocess.TimeoutExpired as exc:
                rc = -1
                out_ex = _decode_excerpt(exc.stdout, 500)
                err_ex = f"timeout_after_{validation_timeout_seconds}s"
            except OSError as exc:
                rc = -1
                out_ex = ""
                err_ex = f"os_error:{type(exc).__name__}"
        dur_ms = int((time.monotonic() - t0) * 1000)
        outcome = ValidationCommandOutcome(cmd, rc, dur_ms, out_ex, err_ex, trials)
        outcomes.append(outcome)
        try:
            store.add_evidence(
                task_id,
                category="ValidationCommand",
                label=" ".join(cmd)[:120],
                value=f"rc={rc} ({dur_ms}ms)",
                status="PASSED" if rc == 0 else "FAILED",
                detail=json.dumps(outcome.to_dict(), ensure_ascii=False),
            )
        except TaskStoreError:
            return LocalDeliveryResult(
                "FAILED",
                "validation_evidence_persist_failed",
                goal_id,
                task_id,
                task.repository,
                validations=tuple(outcomes),
            )
        if rc != 0:
            return LocalDeliveryResult(
                "FAILED",
                "app_trial_incomplete" if trials else "validation_command_failed",
                goal_id,
                task_id,
                task.repository,
                validations=tuple(outcomes),
            )

    # 2. Commit new changes (or reuse the already-committed delivery commit on crash recovery).
    if resuming_commit:
        commit_sha = head_sha
        parent_res = _run_git(["rev-parse", "HEAD~1"], cwd=wt)
        base_sha = parent_res.stdout.strip() if parent_res.returncode == 0 else ""
    else:
        base_sha = head_sha
        add_res = _run_git(["--literal-pathspecs", "add", "-A", "--", *changed], cwd=wt)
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

        diff_check = _run_git(["--literal-pathspecs", "diff", "--cached", "--check", "--", *changed], cwd=wt)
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

        commit_args: list[str] = []
        if _run_git(["config", "--get", "user.name"], cwd=wt).returncode != 0:
            commit_args += ["-c", "user.name=Nerelan"]
        if _run_git(["config", "--get", "user.email"], cwd=wt).returncode != 0:
            commit_args += ["-c", "user.email=nerelan@local"]
        commit_res = _run_git(
            ["--literal-pathspecs", *commit_args, "commit", "--only", "-m", commit_msg,
             "-m", f"Nerelan-Delivery-Branch: {branch}", "--", *changed],
            cwd=wt,
        )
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

        new_head = _run_git(["rev-parse", "HEAD"], cwd=wt)
        if new_head.returncode != 0 or not new_head.stdout.strip():
            return LocalDeliveryResult("FAILED", "commit_sha_unavailable", goal_id, task_id, task.repository)
        commit_sha = new_head.stdout.strip()

    # A hook may have changed staged bytes, or a retry tested uncommitted edits on
    # top of the saved delivery commit. Never publish either as the tested version.
    if validation_profile and recorded is None:
        actual = _run_git(["rev-parse", f"{commit_sha}^{{tree}}"], cwd=wt)
        if not checked_tree or actual.returncode or actual.stdout.strip() != checked_tree:
            return LocalDeliveryResult(
                "FAILED", "delivery_identity_changed", goal_id, task_id, task.repository,
                commit_sha=commit_sha, validations=tuple(outcomes),
            )

    names_res = _run_git(
        ["diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "-z", commit_sha], cwd=wt,
    )
    committed_paths = tuple(path for path in names_res.stdout.split("\x00") if path)
    if (
        names_res.returncode != 0
        or not base_sha
        or not committed_paths
        or any(_is_runtime_ignored_path(path) for path in committed_paths)
        or (not resuming_commit and not set(committed_paths).issubset(changed))
        or (recorded is not None and (
            prior_manifest.get("base_sha") != base_sha
            or set(prior_manifest.get("changed_files", ())) != set(committed_paths)
        ))
    ):
        return LocalDeliveryResult(
            "FAILED", "invalid_delivery_commit_paths", goal_id, task_id, task.repository,
            commit_sha=commit_sha, validations=tuple(outcomes),
        )
    changed = committed_paths

    # 3. Create non-destructive local delivery branch in repo_dir (never clobber an existing branch).
    existing_ref = _run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo)
    if existing_ref.returncode == 0 and existing_ref.stdout.strip():
        if existing_ref.stdout.strip() != commit_sha:
            return LocalDeliveryResult(
                "FAILED",
                "delivery_branch_already_exists",
                goal_id,
                task_id,
                task.repository,
                commit_sha=commit_sha,
                changed_files=changed,
                validations=tuple(outcomes),
            )
    else:
        branch_res = _run_git(["branch", branch, commit_sha], cwd=repo)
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

    # 4. Export unified patch + per-task manifest atomically (never overwrites sibling tasks).
    patch_res = _run_git(["format-patch", "-1", commit_sha, "--stdout"], cwd=wt, text=False)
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

    manifest = prior_manifest if recorded is not None else {
        "goal_id": goal_id,
        "task_id": task_id,
        "repository": task.repository,
        "base_sha": base_sha,
        **({"first_version": not _run_git(["ls-tree", base_sha, "--", "index.html"], cwd=repo).stdout}
           if validation_profile == "offline_html" else {}),
        "commit_sha": commit_sha,
        "branch": branch,
        "changed_files": list(changed),
        "patch_path": str(patch_path),
        "manifest_path": str(manifest_path),
        "validations": [o.to_dict() for o in outcomes],
    }
    manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        _atomic_write_bytes(patch_path, patch_res.stdout)
        _atomic_write_bytes(manifest_path, manifest_bytes)
    except OSError:
        return LocalDeliveryResult(
            "FAILED", "delivery_artifact_write_failed", goal_id, task_id, task.repository,
            branch=branch, commit_sha=commit_sha, changed_files=changed, validations=tuple(outcomes),
        )

    # 5. Persist durable LocalDelivery evidence on TaskStore (idempotent, NEVER swallowed on error).
    if recorded is None:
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
            return LocalDeliveryResult(
                "FAILED",
                "delivery_evidence_persist_failed",
                goal_id,
                task_id,
                task.repository,
                branch=branch,
                commit_sha=commit_sha,
                patch_path=str(patch_path),
                manifest_path=str(manifest_path),
                changed_files=changed,
                validations=tuple(outcomes),
            )

    return LocalDeliveryResult(
        status="DELIVERED",
        reason="local_delivery_succeeded",
        first_version=manifest.get("first_version") is True,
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
