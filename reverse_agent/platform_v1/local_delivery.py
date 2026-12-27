"""GitHub-independent local validation evidence and deliverable export.

Reuses native Git worktrees and existing TaskStore evidence (no second task system).
Runs deterministic validation commands inside the task's isolated worktree, persists
ValidationCommand evidence, commits verified changes to a non-destructive local branch
(never main/master or the user's checked-out branch), exports a unified .patch and
delivery_manifest.json, and persists a LocalDelivery evidence record.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid
from typing import Any, Callable, Sequence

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
    not_updated_digest: str = ""


def _run_git(
    args: Sequence[str], *, cwd: Path, timeout: int = 60, text: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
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


def _detached_at(wt: Path, head: str) -> bool:
    current = _run_git(["rev-parse", "HEAD"], cwd=wt)
    return (current.returncode == 0 and current.stdout.strip() == head
            and _run_git(["symbolic-ref", "-q", "HEAD"], cwd=wt).returncode == 1)


def _automatic_commit_supported(wt: Path) -> bool:
    """Do not silently bypass the project's Git workflow with plumbing."""
    hooks = ("pre-commit", "prepare-commit-msg", "commit-msg", "post-commit", "post-index-change")
    try:
        version = _run_git(["--version"], cwd=wt)
        match = re.match(r"git version (\d+)\.(\d+)", version.stdout)
        if version.returncode or not match:
            return False
        release = tuple(map(int, match.groups()))
        if release < (2, 27):
            return False
        signing = _run_git(["config", "--bool", "--get", "commit.gpgsign"], cwd=wt)
        if signing.returncode != 1 and (signing.returncode or signing.stdout.strip() != "false"):
            return False
        paths = ["hooks/" + name for name in hooks] + [
            "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer", "index.lock",
        ]
        resolved = _run_git(["rev-parse", *(arg for path in paths for arg in ("--git-path", path))],
                            cwd=wt, text=False)
        lines = resolved.stdout.splitlines()
        if resolved.returncode or len(lines) != len(paths):
            return False
        for i, raw in enumerate(lines):
            path = wt / os.fsdecode(raw)
            try:
                path.stat()
            except FileNotFoundError:
                continue
            if i >= len(hooks) or os.name == "nt" or os.access(path, os.X_OK):
                return False
        if release >= (2, 54):
            # Git reports an empty list as status 1 with an event-specific warning.
            env = {**os.environ, "LC_ALL": "C", "LANGUAGE": "C"}
            for name in hooks:
                configured = _run_git(["hook", "list", name], cwd=wt, env=env)
                if (configured.returncode != 1 or configured.stdout != ""
                        or configured.stderr != f"warning: no hooks found for event '{name}'\n"):
                    return False
        return True
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _publish_detached(wt: Path, old: str, new: str) -> str:
    """Prepare locks HEAD; check its type under that lock, then decide once."""
    # A file permits bounded polling on Windows without select() on pipes.
    # Do not wait for a hook's inherited output pipe to close.
    import tempfile

    requested = False
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "acks"
            with path.open("wb") as output, path.open("rb") as ack:
                proc = subprocess.Popen(["git", "update-ref", "--stdin"], cwd=wt,
                                        stdin=subprocess.PIPE, stdout=output, stderr=subprocess.DEVNULL)
                assert proc.stdin is not None
                try:
                    proc.stdin.write(f"start\noption no-deref\nupdate HEAD {new} {old}\nprepare\n".encode("ascii"))
                    proc.stdin.flush()
                    deadline = time.monotonic() + 10
                    expected = b"start: ok\nprepare: ok\n"
                    received = b""
                    while received != expected:
                        received += ack.read(128)
                        if not expected.startswith(received) or time.monotonic() >= deadline or proc.poll() is not None:
                            return "delivery_ref_not_updated"
                        if received != expected:
                            time.sleep(0.02)
                    requested = _detached_at(wt, old)
                    proc.stdin.write(b"commit\n" if requested else b"abort\n")
                    proc.stdin.close()
                    rc = proc.wait(timeout=10)
                    if not requested:
                        return "delivery_ref_not_updated"
                    if rc or ack.read() != b"commit: ok\n" or not _detached_at(wt, new):
                        return "delivery_ref_uncertain"
                    return ""
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                    proc.stdin.close()
    except (OSError, subprocess.SubprocessError):
        return "delivery_ref_uncertain" if requested else "delivery_ref_not_updated"


def _delivery_tree(wt: Path, head: str, changed: Sequence[str]) -> str:
    """Project literal paths without touching the task index or adding new reports."""
    import tempfile

    try:
        with tempfile.TemporaryDirectory() as scratch:
            env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index")}

            def git(*args: str) -> bytes:
                return subprocess.run(
                    ["git", *args], cwd=wt, env=env, stdin=subprocess.DEVNULL,
                    capture_output=True, timeout=60, check=True,
                ).stdout

            if not _detached_at(wt, head):
                return ""
            git("read-tree", head)
            if changed:
                # update-index takes literal file names, including ignored
                # additions, symlinks and gitlinks. It never adds a subtree.
                git("update-index", "--add", "--remove", "--", *changed)
            # Also reject edits outside the original path list: a later check
            # could otherwise pass against tracked inputs absent from the commit.
            other = git("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z")
            if other:  # Even a runtime file already in HEAD is part of the checked tree.
                return ""
            return git("write-tree").decode("ascii").strip()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return ""


def _record_check(store: TaskStore, task_id: str, outcome: ValidationCommandOutcome) -> None:
    store.add_evidence(
        task_id,
        category="ValidationCommand",
        label=" ".join(outcome.command)[:120],
        value=f"rc={outcome.returncode} ({outcome.duration_ms}ms)",
        status="PASSED" if outcome.returncode == 0 else "FAILED",
        detail=json.dumps(outcome.to_dict(), ensure_ascii=False),
    )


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


def _committed_paths(wt: Path, commit_sha: str) -> tuple[str, ...]:
    result = _run_git([
        "--no-replace-objects", "diff-tree", "--no-commit-id", "--name-only",
        "--no-renames", "-r", "-z", commit_sha,
    ], cwd=wt)
    if result.returncode or not result.stdout.endswith("\x00"):
        return ()
    return tuple(result.stdout[:-1].split("\x00"))


def _resume_index_matches(wt: Path, commit_sha: str, paths: Sequence[str]) -> bool:
    try:
        return bool(paths) and _detached_at(wt, commit_sha) and _run_git([
            "--no-replace-objects", "--literal-pathspecs", "diff", "--cached", "--quiet",
            "--no-ext-diff", "--no-textconv", "--no-renames", "--ignore-submodules=none",
            commit_sha, "--", *paths,
        ], cwd=wt).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _location_digest(repo, wt, registered):
    """Private host identity. Refuse aliases to a subdirectory or another checkout."""
    from .delivery_intent import _digest

    from .repository_workspace import _run_git as read_identity

    def directories(root):
        output = read_identity(root, ("rev-parse", "--show-toplevel", "--absolute-git-dir", "--git-common-dir"))
        lines = output.splitlines()
        if len(lines) != 3 or "\ufffd" in output:
            raise ValueError("invalid_git_directory")
        return tuple((root / line).resolve(strict=True) for line in lines)

    def identity(path):
        info = path.stat()
        if not info.st_ino or not path.is_dir():
            raise ValueError("missing_directory_identity")
        return str(path), info.st_dev, info.st_ino

    registration = registered()
    if not registration or repo == wt:
        raise ValueError("invalid_registered_workspace")
    repo_root, repo_gitdir, common = directories(repo)
    wt_root, gitdir, wt_common = directories(wt)
    if repo_root != repo or wt_root != wt or common != wt_common or gitdir in (common, repo_gitdir):
        raise ValueError("invalid_worktree_binding")
    # Relative worktree backlinks are relative to their own metadata directory.
    for root, metadata in ((wt, gitdir), (repo, repo_gitdir)):
        if metadata != common:
            link = (metadata / "gitdir").read_text(encoding="utf8").rstrip("\r\n")
            if (metadata / link).resolve(strict=True) != (root / ".git").resolve(strict=True):
                raise ValueError("invalid_worktree_binding")
    # Main checkouts already bind their metadata via common. A registered
    # linked checkout also needs its distinct private metadata identity.
    paths = (repo, wt, common, gitdir)
    if repo_gitdir != common:
        paths += (repo_gitdir,)
    return _digest([registration, *(identity(path) for path in paths)])


def _valid_delivery_branch(branch: str) -> bool:
    return (
        bool(branch)
        and branch not in _PROTECTED_BRANCHES
        and not branch.startswith(("-", "refs/"))
        and branch.startswith("nerelan/")
        and ".." not in branch
    )


def _patch_matches_digest(path: Path, expected: str) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as patch_file:
            return hashlib.file_digest(patch_file, "sha256").hexdigest() == expected
    except OSError:
        return False


def _normalized_delivery_commands(
    validation_commands: Sequence[Sequence[str]], validation_profile: str,
) -> list[tuple[str, ...]] | None:
    normalized_cmds = [
        tuple(str(tok) for tok in raw_cmd if str(tok).strip())
        for raw_cmd in validation_commands
    ]
    normalized_cmds = [cmd for cmd in normalized_cmds if cmd]
    if validation_profile:
        from .repository_workspace import PROJECT_CHECKS
        if normalized_cmds or validation_profile not in PROJECT_CHECKS:
            return None
        normalized_cmds = [(PROJECT_CHECKS[validation_profile],)]
    return normalized_cmds


def _replay_reclaimed_delivery(
    store: TaskStore,
    task, writer: str, attempt_id: str, previous: str, timeout: int,
    *,
    goal_id: str,
    worktree: Path,
    repo: Path,
    patch_path: Path,
    manifest_path: Path,
    branch: str,
    validation_commands: Sequence[Sequence[str]],
    validation_profile: str,
    app_request: str,
    registration_identity: Callable[[], tuple[str, ...]],
) -> LocalDeliveryResult | None:
    """Read back a completed delivery only when its exact artifacts still exist."""
    from .workspace_reclaim import PRESERVE_PREFIX
    from . import delivery_intent
    from .local_delivery_status import _git

    stage, intent = delivery_intent.inspect_publication(store, task)
    if (stage != "RECORDED" or not intent or intent.get("writer") != writer
            or intent.get("attempt_id") != attempt_id or intent.get("previous") != previous
            or intent["goal_id"] != goal_id or intent["ref"] != "refs/heads/" + branch):
        return None

    if task.status not in {"READY_FOR_REVIEW", "COMPLETED"} or worktree.name != task.id:
        return None
    if not _valid_delivery_branch(branch):
        return None
    receipts = [e for e in task.evidence_refs if e.get("category") == "LocalDelivery"]
    if len(receipts) != 1:
        return None
    receipt = receipts[0]
    commit = receipt.get("value")
    if (receipt.get("status") != "DELIVERED" or receipt.get("label") != branch
            or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit)):
        return None

    try:
        if receipt["raw_json_digest"] != _saved_location(repo, worktree, registration_identity()):
            return None
        document = json.loads(receipt["detail"])
        if not isinstance(document, dict) or any(document.get(key) != expected for key, expected in {
            "task_id": task.id, "goal_id": goal_id, "repository": task.repository,
            "branch": branch, "commit_sha": commit, "patch_path": str(patch_path),
            "manifest_path": str(manifest_path),
        }.items()):
            return None
        # Legacy receipts cannot attest to the original export. Do not infer the
        # digest from the file or a fresh Git export after the checkout is gone.
        patch_sha256 = document.pop("patch_sha256", None)
        recorded_profile = document.pop("validation_profile", None)
        if not isinstance(recorded_profile, str) or recorded_profile != validation_profile:
            return None
        if not isinstance(patch_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", patch_sha256):
            return None
        if manifest_path.is_symlink() or not manifest_path.is_file():
            return None
        if manifest_path.read_bytes() != (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode():
            return None
        required = _normalized_delivery_commands(validation_commands, validation_profile)
        if intent["policy"] != delivery_intent._digest(
                [required, validation_profile, app_request, False, timeout, str(patch_path.parent.parent)]):
            return None
        outcomes = tuple(ValidationCommandOutcome(**outcome) for outcome in document["validations"])
        if (not required or any(not isinstance(outcome.command, list)
                    or type(outcome.returncode) is not int or outcome.returncode != 0
                    or type(outcome.duration_ms) is not int or outcome.duration_ms < 0
                    or not isinstance(outcome.stdout_excerpt, str) or not isinstance(outcome.stderr_excerpt, str)
                    for outcome in outcomes)
                or [tuple(outcome.command) for outcome in outcomes] != required):
            return None
        # Match the final validation batch before this receipt, not later activity.
        checks = []
        for row in task.evidence_refs:
            if row["id"] == receipt["id"]:
                break
            if row["category"] == "ValidationCommand":
                checks.append((row["status"], row["detail"]))
        if checks[-len(outcomes):] != [
            ("PASSED", json.dumps(item, ensure_ascii=False)) for item in document["validations"]
        ]:
            return None
        # A historic trial must satisfy the same receipt shape and success
        # invariant as the existing producer. Do not run validation again.
        if validation_profile == "offline_html":
            if type(document.get("first_version")) is not bool:
                return None
            for outcome in outcomes:
                rows = outcome.trials
                if not isinstance(rows, list) or not (0 < len(rows) <= 20) or not all(
                    isinstance(row, dict)
                    and row.get("state") in ("passed", "failed", "untested")
                    and all(isinstance(row.get(k), str) and 0 < len(row[k]) <= 240
                            for k in ("name", "detail"))
                    for row in rows
                ):
                    return None
                if rows[0]["state"] != "passed" or any(row["state"] == "failed" for row in rows):
                    return None
        elif "first_version" in document or any(
            not isinstance(outcome.trials, (list, tuple)) or outcome.trials
            for outcome in outcomes
        ):
            return None

        def observe(*args: str) -> str:
            return _git(repo, *args).decode().rstrip("\n")

        _git(repo, "symbolic-ref", "-q", intent["ref"], expect=1)
        if (Path(observe("rev-parse", "--show-toplevel")).resolve() != repo
                or observe("check-ref-format", "--branch", branch) != branch
                or observe("rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}") != commit):
            return None
        registered = observe("worktree", "list", "--porcelain", "-z").split("\0")
        if any(Path(field[9:]).resolve() == worktree for field in registered if field.startswith("worktree ")):
            return None
        tree, base, title, trailer = observe(
            "show", "-s", "--format=%T%x00%P%x00%s%x00%(trailers:key=Nerelan-Delivery-Branch,valueonly)", commit,
        ).split("\0")
        if (tree != intent["tree"] or base != intent["old"] or base != document["base_sha"]
                or title != f"nerelan({goal_id}): deliver task {task.id}"
                or trailer != branch):
            return None
        reclaim_prefix = f"{PRESERVE_PREFIX}{task.id}/"
        preserved = observe(
            "for-each-ref", "--format=%(refname)%00%(objectname)%00%(parent)%00%(subject)", reclaim_prefix,
        )
        if not any(
            ref == f"{reclaim_prefix}{oid[:12]}" and parents.startswith(commit + " ")
            and subject == f"workspace reclaim: {task.id}"
            for ref, oid, parents, subject in (line.split("\0") for line in preserved.splitlines())
        ):
            return None
        changed = tuple(name for name in observe(
            "diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "-z", commit,
        ).split("\0") if name)
        if not changed or list(changed) != document["changed_files"]:
            return None
        if not _patch_matches_digest(patch_path, patch_sha256):
            return None
        current = store.get_task(task.id)
        if (current.status != task.status or current.repository != task.repository
                or worktree.exists() or worktree.is_symlink()
                or delivery_intent.inspect_publication(store, current) != (stage, intent)
                or receipt["raw_json_digest"] != _saved_location(repo, worktree, registration_identity())
                or current.execution_id != task.execution_id
                or current.evidence_refs != task.evidence_refs):
            return None
    except (OSError, RuntimeError, AttributeError, KeyError, ValueError, TypeError, subprocess.SubprocessError, TaskStoreError):
        return None
    return LocalDeliveryResult(
        "DELIVERED", "local_delivery_succeeded", goal_id, task.id, task.repository,
        branch, commit, str(patch_path), str(manifest_path), changed,
        tuple(ValidationCommandOutcome(tuple(x.command), x.returncode, x.duration_ms,
                                       x.stdout_excerpt, x.stderr_excerpt, tuple(x.trials)) for x in outcomes),
        first_version=document.get("first_version") is True,
    )


def _saved_location(repo: Path, worktree: Path, registration: tuple[str, ...]) -> str:
    """Bind surviving directory identities and the original path, never the deleted checkout."""
    from .delivery_intent import _digest
    from .local_delivery_status import _git

    gitdirs = _git(repo, "rev-parse", "--absolute-git-dir", "--git-common-dir").decode().splitlines()
    if len(gitdirs) != 2:
        raise ValueError("invalid_git_directory")
    identities = []
    for path in (repo, *((repo / value).resolve(strict=True) for value in gitdirs)):
        info = path.stat()
        if not info.st_ino or not path.is_dir():
            raise ValueError("missing_directory_identity")
        identities.append((str(path), info.st_dev, info.st_ino))
    if not registration:
        raise ValueError("invalid_registered_workspace")
    return _digest([registration, str(worktree), *identities])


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
    save_attempt_id: str = "",
    after_not_updated: str = "",
    registration_identity: Callable[[], tuple[str, ...]] = lambda: ("direct",),
) -> LocalDeliveryResult:
    """Validate an isolated detached task worktree and deliver it locally without GitHub.

    Replay completed receipts only. Unresolved publication needs owner reconciliation.
    """
    from .delivery_writer import delivery_writer

    with delivery_writer(store, task_id, create=Path(worktree_path).is_dir()) as (error, writer):
        if error:
            return LocalDeliveryResult("FAILED", error, goal_id, task_id, "")
        return _deliver_local_locked(
            store, writer=writer, task_id=task_id, goal_id=goal_id, worktree_path=worktree_path, repo_dir=repo_dir,
            delivery_root=delivery_root, validation_commands=validation_commands,
            validation_profile=validation_profile, app_request=app_request, target_branch=target_branch,
            validation_timeout_seconds=validation_timeout_seconds, allow_unvalidated=allow_unvalidated,
            save_attempt_id=save_attempt_id, after_not_updated=after_not_updated,
            registration_identity=registration_identity,
        )


def _deliver_local_locked(
    store, *, writer, task_id, goal_id, worktree_path, repo_dir, delivery_root, validation_commands,
    validation_profile, app_request, target_branch, allow_unvalidated, save_attempt_id,
    after_not_updated, registration_identity, validation_timeout_seconds=300, recovery=None,
) -> LocalDeliveryResult:
    """Caller holds delivery_writer until all synchronous work has returned."""
    from . import delivery_intent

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
        if (not wt.exists() and not recovery and not allow_unvalidated
                and (not app_request or (validation_profile == "offline_html" and goal_id != task_id))
                and not Path(worktree_path).is_symlink() and not (out_root / goal_id).is_symlink()):
            replay = _replay_reclaimed_delivery(
                store, task, writer, save_attempt_id, after_not_updated, validation_timeout_seconds,
                goal_id=goal_id, worktree=wt, repo=repo, patch_path=patch_path, manifest_path=manifest_path,
                branch=(target_branch or _default_delivery_branch(goal_id, task_id)).strip(),
                validation_commands=validation_commands, validation_profile=validation_profile,
                app_request=app_request, registration_identity=registration_identity,
            )
            if replay:
                return replay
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
    if not _valid_delivery_branch(branch):
        return LocalDeliveryResult("FAILED", "protected_or_invalid_delivery_branch", goal_id, task_id, task.repository)
    ref_ok = _run_git(["check-ref-format", "--branch", branch], cwd=repo)
    if ref_ok.returncode != 0:
        return LocalDeliveryResult("FAILED", "protected_or_invalid_delivery_branch", goal_id, task_id, task.repository)

    # Refuse overwriting whatever branch is currently checked out in repo_dir.
    checked_out = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo)
    if checked_out.returncode == 0 and checked_out.stdout.strip() == branch:
        return LocalDeliveryResult("FAILED", "delivery_branch_currently_checked_out", goal_id, task_id, task.repository)

    normalized_cmds = _normalized_delivery_commands(validation_commands, validation_profile)
    if normalized_cmds is None:
        return LocalDeliveryResult("FAILED", "project_validation_unavailable", goal_id, task_id, task.repository)
    if not normalized_cmds and not allow_unvalidated:
        return LocalDeliveryResult("FAILED", "validation_commands_required", goal_id, task_id, task.repository)

    base_res = _run_git(["rev-parse", "HEAD"], cwd=wt)
    if base_res.returncode != 0 or not base_res.stdout.strip():
        return LocalDeliveryResult("FAILED", "worktree_head_unavailable", goal_id, task_id, task.repository)
    head_sha = base_res.stdout.strip()
    commit_msg = f"nerelan({goal_id}): deliver task {task_id}"

    recorded = next((ev for ev in task.evidence_refs if ev.get("category") == "LocalDelivery"), None)
    def refused(reason, digest=""):
        return LocalDeliveryResult("FAILED", reason, goal_id, task_id, task.repository,
                                   not_updated_digest=digest)

    registration = ()

    def location_now():
        nonlocal registration
        try:
            # Retain the exact registration used by the last live identity check.
            registration = registration_identity()
            return _location_digest(repo, wt, lambda: registration)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            return None

    if not delivery_intent.valid_request(save_attempt_id, after_not_updated):
        return refused("invalid_save_attempt")
    location = location_now()
    if not location:
        return refused("delivery_identity_changed")
    policy_digest = delivery_intent._digest([normalized_cmds, validation_profile, app_request,
                                      allow_unvalidated, validation_timeout_seconds, str(out_root)])
    history = {}
    stage, intent = delivery_intent.inspect_publication(store, task, history)
    if recovery:
        attempt, recovery_request, verify, expected_patch = recovery
        if (stage != "HEAD_PUBLISHED" or not intent or delivery_intent._digest(intent) != attempt
                or intent.get("writer") != writer or intent.get("location") != location
                or intent.get("policy") != policy_digest or intent.get("attempt_id") != save_attempt_id
                or intent["candidate"] != head_sha or recorded is not None):
            return refused("delivery_recovery_unverified")
    elif intent and "location" in intent:
        if intent["location"] != location or intent["goal_id"] != goal_id:
            return refused("delivery_identity_changed")
        previous = history.get(save_attempt_id)
        if previous:
            outcome, prior = previous
            if (prior["previous"] != after_not_updated or prior["ref"] != "refs/heads/" + branch
                    # A completed no-ID legacy replay reuses its recorded checks.
                    or ((save_attempt_id or outcome != "RECORDED") and prior["policy"] != policy_digest)):
                return refused("delivery_identity_changed")
            if outcome == "NOT_UPDATED":
                if prior == intent and not _detached_at(wt, prior["old"]):
                    return refused("delivery_identity_changed")
                return refused("delivery_ref_not_updated" if save_attempt_id else "delivery_ref_uncertain",
                               delivery_intent._digest(prior))
            if outcome == "RECORDED":
                tree_at_head = _run_git(["--no-replace-objects", "rev-parse", "HEAD^{tree}"], cwd=wt)
                if (not _detached_at(wt, prior["candidate"]) or tree_at_head.returncode
                        or tree_at_head.stdout.strip() != prior["tree"]):
                    return refused("delivery_identity_changed")
        elif (stage == "NOT_UPDATED" and save_attempt_id
              and after_not_updated == delivery_intent._digest(intent)):
            if not _detached_at(wt, intent["old"]):
                return refused("delivery_identity_changed")
            # Fresh, explicit Save only. The transaction checks this predecessor again.
            stage = "NO_INTENT"
        else:
            return refused("delivery_ref_uncertain")
    elif after_not_updated or (save_attempt_id and stage != "NO_INTENT"):
        return refused("delivery_ref_uncertain")

    if stage == "HEAD_PUBLISHED" and intent is not None:
        if intent["goal_id"] != goal_id or intent["ref"] != "refs/heads/" + branch:
            return LocalDeliveryResult("FAILED", "delivery_identity_changed", goal_id, task_id, task.repository)
        if intent["candidate"] == head_sha:
            try:
                paths = _committed_paths(wt, head_sha)
            except (OSError, subprocess.SubprocessError):
                paths = ()
            if not _resume_index_matches(wt, head_sha, paths):
                return LocalDeliveryResult("FAILED", "delivery_index_uncertain", goal_id, task_id, task.repository)
    if not recovery and (stage not in ("NO_INTENT", "LEGACY", "RECORDED")
                         or (recorded is None) != (stage == "NO_INTENT")):
        return LocalDeliveryResult("FAILED", "delivery_ref_uncertain", goal_id, task_id, task.repository)
    prior_manifest = None
    patch_sha256 = None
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
                if "patch_sha256" in prior_manifest:
                    patch_sha256 = prior_manifest.pop("patch_sha256")
                    if not isinstance(patch_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", patch_sha256):
                        return LocalDeliveryResult(
                            "FAILED", "delivery_manifest_invalid", goal_id, task_id, task.repository,
                        )
                # Internal receipt metadata is not an exported manifest field.
                prior_manifest.pop("validation_profile", None)
                outcomes = [ValidationCommandOutcome(**item) for item in prior_manifest["validations"]]
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            return LocalDeliveryResult("FAILED", "delivery_manifest_invalid", goal_id, task_id, task.repository)

    # The commit binds the target branch before any refs or exported files are written.
    subject = _run_git(["--no-replace-objects", "log", "-1", "--format=%s", head_sha], cwd=wt)
    if subject.returncode != 0:
        return LocalDeliveryResult("FAILED", "worktree_head_unavailable", goal_id, task_id, task.repository)
    resuming_commit = subject.stdout.rstrip("\n") == commit_msg
    if resuming_commit:
        trailer = _run_git(["--no-replace-objects", "log", "-1", "--format=%(trailers:key=Nerelan-Delivery-Branch,valueonly)", head_sha], cwd=wt)
        original_branch = trailer.stdout.strip()
        if trailer.returncode != 0 or (not original_branch and prior_manifest is None):
            return LocalDeliveryResult("FAILED", "delivery_branch_unconfirmed", goal_id, task_id, task.repository)
        if original_branch and original_branch != branch:
            return LocalDeliveryResult("FAILED", "delivery_identity_changed", goal_id, task_id, task.repository)
    if recovery:
        if not resuming_commit or prior_manifest is not None:
            return refused("delivery_recovery_unverified")
    elif (resuming_commit or prior_manifest is not None) and recorded is None:
        # Pre-upgrade delivery without a binding cannot authorize fresh publication.
        return LocalDeliveryResult("FAILED", "delivery_ref_uncertain", goal_id, task_id, task.repository)
    if recorded is not None and not resuming_commit:
        return LocalDeliveryResult("FAILED", "delivery_identity_changed", goal_id, task_id, task.repository)
    if recorded is None and not _automatic_commit_supported(wt):
        return LocalDeliveryResult("FAILED", "delivery_git_manual_required", goal_id, task_id, task.repository)
    changed = () if resuming_commit else tuple(_status_paths(wt))
    if not resuming_commit and not changed:
        return LocalDeliveryResult("FAILED", "no_deliverable_changes", goal_id, task_id, task.repository)

    resume_paths: tuple[str, ...] = ()
    if resuming_commit and recorded is None:
        # Publication may have succeeded while the path-limited index reset failed.
        # Never rerun a configured command just to discover that uncertainty.
        try:
            parent = _run_git(["--no-replace-objects", "show", "-s", "--format=%P", head_sha], cwd=wt)
            base_sha = parent.stdout.strip()
            resume_paths = _committed_paths(wt, head_sha)
        except (OSError, subprocess.SubprocessError):
            return LocalDeliveryResult("FAILED", "delivery_index_uncertain", goal_id, task_id, task.repository)
        if (parent.returncode or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", base_sha)
                or not resume_paths or any(not path or _is_runtime_ignored_path(path) for path in resume_paths)
                or not _resume_index_matches(wt, head_sha, resume_paths)):
            return LocalDeliveryResult("FAILED", "delivery_index_uncertain", goal_id, task_id, task.repository)

    # 1. Run deterministic validation commands and persist ValidationCommand evidence.
    legacy = recorded is None and not validation_profile and bool(normalized_cmds)
    checked_tree = _delivery_tree(wt, head_sha, changed) if legacy else ""
    if legacy and not checked_tree:
        return LocalDeliveryResult("FAILED", "delivery_identity_changed", goal_id, task_id, task.repository)
    for cmd in normalized_cmds if recorded is None else ():
        if recovery:
            verify()
        if resume_paths and outcomes and not _resume_index_matches(wt, head_sha, resume_paths):
            return LocalDeliveryResult("FAILED", "delivery_index_uncertain", goal_id, task_id, task.repository)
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
        # Stop on a successful command that changed the checked inputs.
        # Defer an all-pass batch until commit and index verification.
        if rc == 0 and not _automatic_commit_supported(wt):
            return LocalDeliveryResult("FAILED", "delivery_git_manual_required", goal_id, task_id, task.repository)
        if rc == 0 and resuming_commit and validation_profile:
            # A retried profile pass also waits for index verification.
            continue
        if legacy and rc == 0:
            if _delivery_tree(wt, head_sha, changed) != checked_tree:
                return LocalDeliveryResult("FAILED", "delivery_identity_changed", goal_id, task_id, task.repository)
            continue
        try:
            if legacy and rc != 0:
                # Individual exit results only. A failed batch certifies no tree
                # and cannot create a LocalDelivery receipt.
                with store._validation_evidence_batch():
                    for check in outcomes:
                        _record_check(store, task_id, check)
            else:
                _record_check(store, task_id, outcome)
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
            # Keep the observed exits, but a failed command cannot clear index uncertainty.
            if resume_paths and not _resume_index_matches(wt, head_sha, resume_paths):
                return LocalDeliveryResult(
                    "FAILED", "delivery_index_uncertain", goal_id, task_id, task.repository,
                    validations=tuple(outcomes),
                )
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
        if recorded is not None:
            parent_res = _run_git(["--no-replace-objects", "rev-parse", f"{commit_sha}~1"], cwd=wt)
            base_sha = parent_res.stdout.strip() if parent_res.returncode == 0 else ""
    else:
        base_sha = head_sha
        tree = _delivery_tree(wt, head_sha, changed)
        if not tree or ((legacy or validation_profile) and tree != checked_tree):
            return LocalDeliveryResult("FAILED", "delivery_identity_changed", goal_id, task_id, task.repository)
        # Treat CR as part of CRLF only when Git has no configured whitespace policy.
        # Keep the override local to this check so path attributes still take precedence.
        try:
            policy = _run_git(["config", "--get", "core.whitespace"], cwd=wt)
            extra = ["-c", "core.whitespace=cr-at-eol"] if policy.returncode == 1 else []
            clean = policy.returncode in (0, 1) and _run_git(
                [*extra, "diff", "--check", head_sha, tree],
                cwd=wt,
            ).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            clean = False
        if not clean:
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
        # Build and verify an unreachable object. No commit hooks or branch
        # dereference can occur between checking its tree and publishing it.
        trailer_text = f"Nerelan-Delivery-Branch: {branch}"
        candidate = _run_git([*commit_args, "commit-tree", tree, "-p", head_sha,
                              "-m", commit_msg, "-m", trailer_text], cwd=wt)
        commit_sha = candidate.stdout.strip()
        if candidate.returncode or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit_sha):
            return LocalDeliveryResult("FAILED", "git_commit_failed", goal_id, task_id, task.repository)
        metadata = _run_git(["--no-replace-objects", "show", "-s", "--format=%T%n%P%n%B", commit_sha], cwd=wt)
        if metadata.returncode or metadata.stdout.rstrip("\n") != f"{tree}\n{head_sha}\n{commit_msg}\n\n{trailer_text}":
            return LocalDeliveryResult("FAILED", "delivery_identity_changed", goal_id, task_id, task.repository)

    if resuming_commit and (validation_profile or legacy) and recorded is None:
        actual = _run_git(["--no-replace-objects", "rev-parse", f"{commit_sha}^{{tree}}"], cwd=wt)
        if not checked_tree or actual.returncode or actual.stdout.strip() != checked_tree:
            return LocalDeliveryResult("FAILED", "delivery_identity_changed", goal_id, task_id, task.repository)

    committed_paths = resume_paths or _committed_paths(wt, commit_sha)
    if (
        not base_sha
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
    if resuming_commit and recorded is None:
        # A check may have changed staging since preflight.
        if not _resume_index_matches(wt, commit_sha, committed_paths):
            return LocalDeliveryResult("FAILED", "delivery_index_uncertain", goal_id, task_id, task.repository)
    def published_here():
        # Boundary checks only. Never reset or roll back a replacement tree.
        try:
            return location_now() == location and _detached_at(wt, commit_sha)
        except (OSError, subprocess.SubprocessError):
            return False

    if not resuming_commit:
        if location_now() != location or not _detached_at(wt, head_sha):
            return refused("delivery_identity_changed")
        attempt = store._reserve_local_delivery(
            task, goal_id=goal_id, branch=branch, old=head_sha, candidate=commit_sha, tree=tree,
            location=location, writer=writer, attempt_id=save_attempt_id, previous=after_not_updated, policy=policy_digest,
        )
        if not attempt:
            return LocalDeliveryResult("FAILED", "delivery_ref_uncertain", goal_id, task_id, task.repository)
        # On drift after reservation leave the intent unresolved, never publish.
        if location_now() != location:
            return refused("delivery_identity_changed")
        reason = _publish_detached(wt, head_sha, commit_sha)
        if not delivery_intent.observe(store, task, attempt, reason):
            return LocalDeliveryResult("FAILED", "delivery_ref_uncertain", goal_id, task_id, task.repository)
        if reason:
            return refused(reason, attempt if reason == "delivery_ref_not_updated" else "")
        if not published_here():
            return refused("delivery_identity_changed")
        # Path-limited reset updates only these index entries, never HEAD or
        # files. Preserve unrelated staged runtime files. Never rewind a ref.
        try:
            synced = _run_git(["--literal-pathspecs", "reset", "-q", commit_sha, "--", *changed], cwd=wt)
            if synced.returncode:
                return LocalDeliveryResult("FAILED", "delivery_index_uncertain", goal_id, task_id, task.repository)
        except (OSError, subprocess.SubprocessError):
            return LocalDeliveryResult("FAILED", "delivery_index_uncertain", goal_id, task_id, task.repository)
    if not published_here():
        return refused("delivery_identity_changed")
    changed = committed_paths

    if recovery:
        verify()
    if legacy or (resuming_commit and recorded is None and validation_profile):
        try:
            for outcome in outcomes:
                _record_check(store, task_id, outcome)
        except TaskStoreError:
            return LocalDeliveryResult(
                "FAILED", "validation_evidence_persist_failed", goal_id, task_id, task.repository,
                commit_sha=commit_sha, validations=tuple(outcomes),
            )

    # 3. Create non-destructive local delivery branch in repo_dir (never clobber an existing branch).
    existing_ref = _run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo)
    explicit_replay = recorded is not None and bool(save_attempt_id)
    if explicit_replay and (existing_ref.returncode or existing_ref.stdout.strip() != commit_sha):
        return refused("delivery_identity_changed")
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
        if not published_here():
            return refused("delivery_identity_changed")
        if recovery:
            verify()
        branch_res = _run_git(["update-ref", "--no-deref", f"refs/heads/{branch}", commit_sha, "0" * len(commit_sha)], cwd=repo)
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

    # 4. Preserve a recorded export. With a checkout present, a missing or
    # changed patch can be restored only if Git reproduces the attested bytes.
    # A legacy receipt keeps the prior export behavior, without digest backfill.
    patch_bytes: bytes | None = None
    if patch_sha256 is None or not _patch_matches_digest(patch_path, patch_sha256):
        patch_res = _run_git(["format-patch", "-1", commit_sha, "--stdout"], cwd=wt, text=False)
        exported_sha256 = hashlib.sha256(patch_res.stdout).hexdigest()
        if (patch_res.returncode or not patch_res.stdout
                or (patch_sha256 is not None and exported_sha256 != patch_sha256)):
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
        patch_bytes = patch_res.stdout
        patch_sha256 = exported_sha256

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
    if recovery:
        manifest["recovery_request"] = recovery_request
    manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        if recovery:
            from .delivery_recovery import install, _file
            verify(True)
            if patch_bytes != expected_patch:
                return refused("delivery_identity_changed")
            install(patch_path, expected_patch)
            verify(True)
            install(manifest_path, manifest_bytes)
        elif explicit_replay:
            if not _patch_matches_digest(patch_path, patch_sha256) or manifest_path.read_bytes() != manifest_bytes:
                return refused("delivery_identity_changed")
        else:
            if not published_here():
                return refused("delivery_identity_changed")
            if patch_bytes is not None:
                _atomic_write_bytes(patch_path, patch_bytes)
            if not published_here():
                return refused("delivery_identity_changed")
            _atomic_write_bytes(manifest_path, manifest_bytes)
    except OSError:
        if explicit_replay:
            return refused("delivery_identity_changed")
        return LocalDeliveryResult(
            "FAILED", "delivery_artifact_write_failed", goal_id, task_id, task.repository,
            branch=branch, commit_sha=commit_sha, changed_files=changed, validations=tuple(outcomes),
        )

    # 5. Persist durable LocalDelivery evidence on TaskStore (idempotent, NEVER swallowed on error).
    if recorded is None:
        try:
            if not published_here():
                return refused("delivery_identity_changed")
            if recovery:
                verify(True)
                if _file(patch_path) != expected_patch or _file(manifest_path) != manifest_bytes:
                    return refused("delivery_identity_changed")
            delivery_intent.finish(store, task, attempt, {
                **manifest, "patch_sha256": patch_sha256, "validation_profile": validation_profile,
            }, saved_location=_saved_location(repo, wt, registration))
        except (TaskStoreError, ValueError, OSError, subprocess.SubprocessError):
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
