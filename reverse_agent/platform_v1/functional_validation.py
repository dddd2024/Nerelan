"""Owner-reviewed fixed checks and exact Git artifact proof in the existing TaskStore.

The catalog is host code, not a browser command runner. Contracts/results live in
the existing evidence table; Git's private index supplies immutable tree identity.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import locale
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from typing import Any, Mapping, Sequence

from reverse_agent.executor_neutral.core import _snapshot_workspace, SnapshotIndirectionError
from .repository_workspace import git_identity_environment, is_offline_app, resolve_repository_workspace
from .run_store import TaskStoreError
from .required_review_artifact import validate_required_artifacts

FUNCTIONAL_COMMAND_ID = "approved_functional_checks"
CONTRACT_CATEGORY = "FunctionalContract"
RESULT_CATEGORY = "FunctionalValidation"
CATALOG_VERSION = 1
OUTPUT_LIMIT = 4096
# Failure feedback kept for the next attempt (see functional_feedback).
MAX_REPORTED_FAILURES = 8
FEEDBACK_TAIL_CHARS = 1200
_SHA40 = re.compile(r"[0-9a-f]{40}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_CATALOG = {
    "python_pytest": {"argv": ["@python", "-m", "pytest", "-q", "-p", "no:cacheprovider"], "timeout_seconds": 600},
    "npm_test": {"argv": ["@node", "@npm_cli", "test"], "timeout_seconds": 600},
}
# A check naming several test files gets the profile's timeout once per file, up to
# this many times: one fixed budget made multi-file checks of the slower suites
# time out on every attempt (round 12, #1895's checks needed about 700 s for two files).
MAX_TIMEOUT_TARGETS = 3
# Host-prepared dependency trees for npm checks, one per exact lockfile (#1503).
NODE_MODULES_CACHE_ENV = "REVERSE_AGENT_NODE_MODULES_CACHE"
# Abandoned private cache builds older than this are swept by the next prepare.
_STALE_BUILD_SECONDS = 6 * 3600
_PACKAGE_LOCK_TIMEOUT_SECONDS = 1800


def _lock_key(package_dir: Path) -> str | None:
    lock = package_dir / "package-lock.json"
    return hashlib.sha256(lock.read_bytes()).hexdigest() if lock.is_file() else None


def _is_link(path: Path) -> bool:
    """A symlink or Windows junction (any reparse point that redirects the path)."""
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _copy_tree(source: Path, target: Path) -> None:
    if os.name == "nt":
        # robocopy copies the ~26k-file tree in seconds and follows junctions (no /SL, /XJ);
        # exit codes below 8 mean success.
        result = subprocess.run(["robocopy", str(source), str(target), "/E", "/MT:16", "/R:1", "/W:1",
                                 "/NFL", "/NDL", "/NJH", "/NJS", "/NP"], capture_output=True, check=False)
        if result.returncode >= 8:
            raise OSError("node_modules copy failed")
    else:
        # Links are kept (npm's .bin entries must stay links for their relative imports).
        shutil.copytree(source, target, symlinks=True)
    _privatize_links(target)


def _privatize_links(root: Path) -> None:
    """Keep links that stay inside ``root``; replace any that leave it with a private copy.

    npm ``file:`` dependencies are links out of the cache; a check must get their
    content, not a path to the original. Links between packages inside the copy
    (``.bin/vitest -> ../vitest/vitest.mjs``) keep working as links.
    """
    inside = os.path.realpath(root)
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in (*dirs, *files):
            entry = Path(directory) / name
            if not _is_link(entry):
                continue
            real = os.path.realpath(entry)
            if os.path.commonpath([os.path.normcase(real), os.path.normcase(inside)]) == os.path.normcase(inside):
                continue
            if not os.path.exists(real):
                raise OSError("dangling node_modules link")
            _remove_tree(entry)
            if os.path.isdir(real):
                shutil.copytree(real, entry, symlinks=False)  # outside content: no links kept
            else:
                shutil.copy2(real, entry)
        dirs[:] = [d for d in dirs if not _is_link(Path(directory) / d)]


def _remove_tree(path: Path) -> None:
    """Remove a tree without following links inside it (or only the link itself); verify it is gone."""
    if _is_link(path):
        os.rmdir(path) if os.name == "nt" and not path.is_symlink() else os.unlink(path)
    elif os.path.lexists(path):
        if not path.is_dir():
            os.unlink(path)  # a file named node_modules: unlink the name, never touch its metadata
        else:
            def writable(function, name, exc):
                # Make a read-only entry removable, but never through a link or a shared
                # (hard-linked) file: those would change metadata outside the worktree.
                # Only a failed removal is retried; a failed open or scan keeps its own error.
                if function not in (os.unlink, os.remove, os.rmdir):
                    raise exc
                info = os.lstat(name)
                if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0)
                        or (not stat.S_ISDIR(info.st_mode) and info.st_nlink != 1)):
                    raise exc
                os.chmod(name, 0o700, follow_symlinks=False) if os.name != "nt" else os.chmod(name, 0o700)
                function(name)
            # Python 3.12+ rmtree unlinks nested symlinks and junctions instead of following them.
            shutil.rmtree(path, onexc=writable)
    if os.path.lexists(path):
        raise OSError("node_modules removal failed")


def _contained(package_dir: Path, target: Path) -> Path:
    """``target`` only while no component of the package directory has become a link.

    The package directory was resolved inside the worktree before the check; this
    re-check right before each copy or removal keeps them from following a link
    that replaced the directory or an ancestor in the meantime.
    """
    if package_dir.resolve(strict=True) != package_dir or target.parent != package_dir:
        raise OSError("package directory changed")
    return target


@contextlib.contextmanager
def _package_lock(package_dir: Path):
    """Serialize npm checks on one package directory, across threads and processes."""
    name = hashlib.sha256(os.path.normcase(str(package_dir.resolve())).encode("utf-8")).hexdigest()[:32]
    path = Path(tempfile.gettempdir()) / f"nerelan-npm-check-{name}.lock"
    handle = open(path, "a+b")
    deadline = time.monotonic() + _PACKAGE_LOCK_TIMEOUT_SECONDS
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TaskStoreError("functional_dependencies_unavailable")
                time.sleep(.2)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


@contextlib.contextmanager
def _npm_dependencies(package_dir: Path, worktree: Path | None = None):
    """Give one npm check a fresh private copy of the host's node_modules for its exact lockfile.

    A fresh task worktree has no ``node_modules`` (it is ignored), so its runner
    could never start. When a tree prepared by :func:`prepare_node_modules` exists
    for the byte-identical ``package-lock.json``, whatever ``node_modules`` the
    worktree holds (a directory, a link, links inside it, a leftover) is removed
    without following any link, and a fresh copy is made; with the cache
    configured, an existing tree is removed even when this lockfile has no
    prepared tree, so a leftover copy is never reused; ``node_modules`` is
    ignored, so it is never part of the artifact. The check never sees the shared
    cache, so code under test cannot change what a later check runs. A changed
    lockfile gets no copy and the check reports that it could not run. Checks on
    one package directory are serialized across processes. The copy is removed
    afterwards; a removal failure never replaces the result, and a tree that
    cannot be removed before the copy stops the check as unable to run.

    Threat model: code under test runs as the host's OS user (no sandbox, #299),
    so it can already read or change any file that user can, including this
    cache. These rules keep the host from handing it the shared tree or reusing a
    tree it touched; they do not, and cannot without a sandbox, stop a concurrent
    same-user process from racing path checks.
    """
    root = os.environ.get(NODE_MODULES_CACHE_ENV, "").strip()
    key = _lock_key(package_dir) if root else None
    source = Path(root) / key / "node_modules" if key else None
    if not root:
        yield  # the host does not manage npm dependencies: nothing is touched
        return
    target = package_dir / "node_modules"
    # Node and npm also resolve from every ancestor node_modules up to the worktree root.
    scope = worktree if worktree is not None and package_dir.is_relative_to(worktree) else package_dir

    def clear() -> None:
        # Node and npm resolve from ancestor and (through imported sources) descendant
        # node_modules, so every one in the worktree goes, never following a link.
        for path in _node_modules_in(scope):
            _remove_tree(_contained(path.parent, path))

    with _package_lock(scope):  # one lock per worktree: no check removes another's copy
        try:
            clear()  # any existing tree goes, prepared lockfile or not, so nothing is reused
        except OSError as exc:
            raise TaskStoreError("functional_dependencies_unavailable") from exc
        if source is None or not (source / ".package-lock.json").is_file():
            yield  # no prepared tree for this exact lockfile: the check cannot start its runner
            return
        try:
            if os.path.lexists(target):  # any spelling of node_modules left here stops the copy
                raise OSError("node_modules still present")
            _copy_tree(source, _contained(package_dir, target))
            yield
        finally:
            with contextlib.suppress(OSError):
                clear()


def _node_modules_in(scope: Path) -> list[Path]:
    """Every ``node_modules`` (directory, link or file, any letter case) under ``scope``.

    Links are never followed; a directory that cannot be listed stops the search
    with an error, so nothing a check left behind can hide in it. The one
    exception is inside the executor's own top-level native TMP scratch (a plain
    ``.nt-<hex>`` directory whose ignore file hides all of it, #1468): tests leave
    owner-only temp directories there that the host cannot list. That scratch is
    still searched, and every node_modules visible in it is returned.
    """
    from reverse_agent.executor_neutral.core import _ignored_native_scratch
    scratches = [entry for entry in (scope.iterdir() if scope.is_dir() else ())
                 if _ignored_native_scratch(entry)]

    def unreadable(error: OSError) -> None:
        name = getattr(error, "filename", None)
        if name and any(Path(name).is_relative_to(scratch) and Path(name) != scratch for scratch in scratches):
            return  # an unlistable temp directory inside the executor's ignored scratch
        raise error

    found = []
    for directory, dirs, files in os.walk(scope, followlinks=False, onerror=unreadable):
        found += [Path(directory) / name for name in (*dirs, *files) if name.casefold() == "node_modules"]
        # Nothing is excluded (not even .git): any directory can hold a loader and its dependencies.
        dirs[:] = [d for d in dirs if d.casefold() != "node_modules" and not _is_link(Path(directory) / d)]
    return found


def prepare_node_modules(package_dir: str | Path, cache_root: str | Path) -> Path:
    """Install a trusted checkout's locked npm dependencies into the cache (operator step).

    Runs ``npm ci --ignore-scripts`` (no lifecycle scripts) from copies of
    ``package.json`` and the lockfile in a private build directory, then renames it
    into place, so a concurrent or interrupted run never leaves a partial tree.
    """
    package_dir, cache_root = Path(package_dir), Path(cache_root)
    key = _lock_key(package_dir)
    if key is None:
        raise ValueError("package-lock.json required")
    cache_root.mkdir(parents=True, exist_ok=True)
    for old in cache_root.glob("*.build-*"):
        with contextlib.suppress(OSError):
            if time.time() - old.stat().st_mtime > _STALE_BUILD_SECONDS:
                _remove_tree(old)
    target = cache_root / key
    if (target / "node_modules" / ".package-lock.json").is_file():
        return target / "node_modules"
    build = Path(tempfile.mkdtemp(prefix=f"{key}.build-", dir=cache_root))
    try:
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(package_dir / name, build / name)
        node, npm = _resolved_argv("npm_test")[:2]
        subprocess.run([node, npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=build, check=True)
        if not (build / "node_modules" / ".package-lock.json").is_file():
            raise OSError("npm ci left no complete node_modules")
        try:
            os.rename(build, target)
        except OSError:
            if not (target / "node_modules" / ".package-lock.json").is_file():
                raise  # not another run's completed tree
    finally:
        with contextlib.suppress(OSError):
            _remove_tree(build)  # never replaces an earlier exception
    return target / "node_modules"
    cache_root.mkdir(parents=True, exist_ok=True)
    for old in cache_root.glob("*.build-*"):
        with contextlib.suppress(OSError):
            if time.time() - old.stat().st_mtime > _STALE_BUILD_SECONDS:
                _remove_tree(old)
    build = Path(tempfile.mkdtemp(prefix=f"{key}.build-", dir=cache_root))
    try:
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(package_dir / name, build / name)
        node, npm = _resolved_argv("npm_test")[:2]
        subprocess.run([node, npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=build, check=True)
        if not (build / "node_modules" / ".package-lock.json").is_file():
            raise OSError("npm ci left no complete node_modules")
        try:
            os.rename(build, target)
        except OSError:
            if not (target / "node_modules" / ".package-lock.json").is_file():
                raise  # not another run's completed tree
    finally:
        with contextlib.suppress(OSError):
            _remove_tree(build)  # never replaces an earlier exception
    return target / "node_modules"
    cache_root.mkdir(parents=True, exist_ok=True)
    build = Path(tempfile.mkdtemp(prefix=f"{key}.build-", dir=cache_root))
    try:
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(package_dir / name, build / name)
        node, npm = _resolved_argv("npm_test")[:2]
        subprocess.run([node, npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=build, check=True)
        if not (build / "node_modules" / ".package-lock.json").is_file():
            raise OSError("npm ci left no complete node_modules")
        try:
            os.rename(build, target)
        except OSError:
            if not (target / "node_modules" / ".package-lock.json").is_file():
                raise  # not another run's completed tree
    finally:
        if build.exists():
            _remove_tree(build)
    return target / "node_modules"
    target.mkdir(parents=True, exist_ok=True)
    for name in ("package.json", "package-lock.json"):
        shutil.copyfile(package_dir / name, target / name)
    node, npm = _resolved_argv("npm_test")[:2]
    subprocess.run([node, npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=target, check=True)
    return target / "node_modules"


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def catalog_digest() -> str:
    return digest({"version": CATALOG_VERSION, "profiles": _CATALOG, "output_limit": OUTPUT_LIMIT,
                   "reports": {"python_pytest": "junit", "npm_test": {"node --test": "tap", "vitest run": "junit"}}})


MAX_CHECK_TARGETS = 16
MAX_EXPECTED_FAILURES = 8
# Pytest node ids are file paths plus ::-separated test names, parameters in
# brackets and sometimes quotes; every character class is bounded, no controls.
_EXPECTED_FAILURE_RE = re.compile(r"[A-Za-z0-9_./:\[\]'\" (),=-]{1,200}\Z")


def _relative_path_invalid(value: Any) -> bool:
    return (not isinstance(value, str) or not value or len(value) > 240
            or "\\" in value or ":" in value or "\x00" in value
            # "-" would be a pytest option and "@" an argument file pytest expands.
            or value.startswith(("/", "-", "@")) or value != value.strip()
            or any(part in {"", ".."} for part in value.split("/"))
            or (value != "." and "." in value.split("/")))


def normalize_checks(raw: Any) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw, (list, tuple)) or len(raw) > 8:
        raise TaskStoreError("functional_checks_invalid")
    checks: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw:
        if not isinstance(item, Mapping) or set(item) - {"profile_id", "working_directory", "targets", "expected_failures"}:
            raise TaskStoreError("functional_check_fields_invalid")
        profile = item.get("profile_id")
        directory = item.get("working_directory", ".")
        if not isinstance(profile, str) or profile not in _CATALOG:
            raise TaskStoreError("functional_profile_unapproved")
        if _relative_path_invalid(directory):
            raise TaskStoreError("functional_directory_invalid")
        # Optional pytest paths (relative to working_directory) keep a check to the
        # tests that matter instead of the whole suite under the directory.
        targets = item.get("targets")
        if targets is not None:
            if (profile != "python_pytest" or not isinstance(targets, (list, tuple))
                    or not 1 <= len(targets) <= MAX_CHECK_TARGETS
                    or any(_relative_path_invalid(target) or target == "." for target in targets)
                    or len(set(targets)) != len(targets)):
                raise TaskStoreError("functional_targets_invalid")
        # Optional explicit expected-RED phase (#1328 P0-C): the named tests
        # MUST fail and every other targeted test MUST pass in this phase. A
        # plan may then demand the failing-test-first deliverable without the
        # same phase also requiring all checks green.
        expected = item.get("expected_failures")
        if expected is not None:
            if (profile != "python_pytest" or targets is None
                    or not isinstance(expected, (list, tuple))
                    or not 1 <= len(expected) <= MAX_EXPECTED_FAILURES
                    or any(not isinstance(name, str) or not _EXPECTED_FAILURE_RE.fullmatch(name)
                           for name in expected)
                    or len(set(expected)) != len(expected)):
                raise TaskStoreError("functional_expected_failures_invalid")
        identity = (profile, directory, tuple(targets or ()), tuple(expected or ()))
        if identity in seen:
            raise TaskStoreError("functional_check_duplicate")
        seen.add(identity)
        check: dict[str, Any] = {"profile_id": profile, "working_directory": directory}
        if targets is not None:
            check["targets"] = list(targets)
        if expected is not None:
            check["expected_failures"] = list(expected)
        checks.append(check)
    return tuple(checks)


def validation_guidance(checks: Any) -> dict[str, Any]:
    """Project normalized checks into repository-relative targets and focused commands."""
    targets = []
    commands = []
    for check in normalize_checks(checks):
        directory = check["working_directory"]
        for target in check.get("targets", ()):
            path = str(PurePosixPath(directory) / target)
            if path not in targets:
                targets.append(path)
        command = ("python -m pytest " + " ".join(check.get("targets", ()))
                   if check["profile_id"] == "python_pytest" else "npm test")
        commands.append({"working_directory": directory, "command": command.strip()})
    return {"targets": targets, "focused_checks": commands}


def _missing_targets(checks: Any, root: Path) -> list[str]:
    missing = []
    for check in checks:
        cwd = root.joinpath(*PurePosixPath(check["working_directory"]).parts).resolve()
        for target in check.get("targets", ()):
            path = cwd.joinpath(*PurePosixPath(target).parts).resolve()
            if not path.is_relative_to(root) or not path.exists():
                name = str(PurePosixPath(check["working_directory"]) / target)
                if name not in missing:
                    missing.append(name)
    return missing


def git_output(root: Path, *args: str, missing_ref_ok: bool = False, env: Mapping[str, str] | None = None) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, encoding="utf-8", errors="replace",
                            timeout=15, check=False, env=env)
    if missing_ref_ok and result.returncode == 1 and not result.stdout:
        return ""
    if result.returncode or len(result.stdout) > 16384:
        raise TaskStoreError("functional_git_observation_failed")
    return result.stdout.strip()


def repository_base(repository: str) -> str:
    """Freeze the configured base ref, locally fetched main, or HEAD in an unfetched checkout."""
    binding = resolve_repository_workspace(repository)
    if is_offline_app(repository):
        # A new tool starts at the empty seed. Follow-ups already pin the selected save.
        from .local_apps import app_seed
        return app_seed(binding.repo_dir, repository)
    if binding.mode == "directory":
        # Non-Git plain directories have no commit SHA; do not fail admission/start
        # with functional_git_observation_failed.
        return ""
    env = git_identity_environment()
    base_ref = os.environ.get("REVERSE_AGENT_BASE_REF", "").strip()
    if base_ref:
        if base_ref.startswith("-") or any(ch.isspace() for ch in base_ref):
            raise TaskStoreError("functional_base_invalid")
        head = git_output(binding.repo_dir, "rev-parse", "--verify", f"{base_ref}^{{commit}}", env=env)
    else:
        head = (git_output(binding.repo_dir, "rev-parse", "--verify", "--quiet",
                           "refs/remotes/origin/main^{commit}", missing_ref_ok=True, env=env)
                or git_output(binding.repo_dir, "rev-parse", "HEAD", env=env))
    if not _SHA40.fullmatch(head):
        raise TaskStoreError("functional_base_invalid")
    return head


def prepared_base(task: Any, workspace: str) -> str:
    """Use the executor's persisted workspace-preparation observation, not HEAD later."""
    identities = set()
    for event in task.events:
        if event.get("type") != "WORKSPACE_READY":
            continue
        metadata = event.get("metadata", {})
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except ValueError:
                continue
        if not isinstance(metadata, Mapping):
            continue
        observed_workspace = metadata.get("workspace")
        base = metadata.get("base_sha")
        if (metadata.get("execution_id") == task.execution_id
                and isinstance(observed_workspace, str) and isinstance(base, str)
                and _SHA40.fullmatch(base) and Path(observed_workspace).resolve() == Path(workspace).resolve()):
            identities.add(base)
    return next(iter(identities)) if len(identities) == 1 else ""


def normalize_allowed_paths(value: Any) -> tuple[str, ...]:
    from reverse_agent.executor_neutral.core import _normalize_allowed_path
    if not isinstance(value, (list, tuple)) or len(value) > 200:
        raise TaskStoreError("invalid_functional_allowed_paths")
    try:
        paths = (_normalize_allowed_path(path) for path in value)
        return tuple(sorted(set(paths)))
    except ValueError as exc:
        raise TaskStoreError("invalid_functional_allowed_paths") from exc


def freeze_contract(store: Any, task: Any, *, goal: Any, plan_task: Any, base_commit: str) -> dict[str, Any] | None:
    checks = normalize_checks(plan_task.validation_checks)
    if not checks:
        return None
    if not _SHA40.fullmatch(base_commit) or not _SHA256.fullmatch(goal.artifact_digest):
        raise TaskStoreError("functional_contract_identity_invalid")
    contract = {"version": CATALOG_VERSION, "catalog_digest": catalog_digest(),
                "task_id": task.id, "repository": task.repository, "base_commit": base_commit,
                "goal_id": goal.id, "goal_revision": goal.revision, "goal_artifact_digest": goal.artifact_digest,
                "plan_task_id": plan_task.id, "requires_implementation": plan_task.capability == "execute_task",
                "checks": list(checks)}
    allowed_paths = normalize_allowed_paths(getattr(plan_task, "allowed_paths", ()))
    if allowed_paths:
        contract["allowed_paths"] = list(allowed_paths)
    previous = load_contract(store.get_task(task.id))
    if previous is not None and previous != contract:
        raise TaskStoreError("functional_contract_conflict")
    # An equal decoded document must still match the approved label and
    # canonical bytes under the same lock as the insert.
    store._bind_artifact_evidence(task.id, category=CONTRACT_CATEGORY,
                                 label="approved_goal_checks", document=contract)
    return contract


def load_contract(task: Any) -> dict[str, Any] | None:
    rows = [row for row in task.evidence_refs if row.get("category") == CONTRACT_CATEGORY]
    if not rows:
        return None
    if len(rows) != 1:
        raise TaskStoreError("functional_contract_ambiguous")
    row = rows[0]
    try:
        contract = json.loads(row["detail"])
        fields = {"version", "catalog_digest", "task_id", "repository", "base_commit", "goal_id",
                  "goal_revision", "goal_artifact_digest", "plan_task_id", "requires_implementation", "checks"}
        if (not isinstance(contract, dict) or set(contract) not in (fields, fields | {"allowed_paths"})
                or ("allowed_paths" in contract and
                    (not contract["requires_implementation"] or not contract["allowed_paths"]
                     or list(normalize_allowed_paths(contract["allowed_paths"])) != contract["allowed_paths"]))
                or row["status"] != "APPROVED"
                or row["value"] != digest(contract) or row["raw_json_digest"] != digest(contract)
                or contract["version"] != CATALOG_VERSION or contract["catalog_digest"] != catalog_digest()
                or contract["task_id"] != task.id or contract["repository"] != task.repository
                or not isinstance(contract["base_commit"], str) or not _SHA40.fullmatch(contract["base_commit"])
                or not isinstance(contract["goal_artifact_digest"], str) or not _SHA256.fullmatch(contract["goal_artifact_digest"])
                or not isinstance(contract["requires_implementation"], bool)
                or type(contract["goal_revision"]) is not int or contract["goal_revision"] < 1
                or any(not isinstance(contract[key], str) or not contract[key] for key in ("goal_id", "plan_task_id"))
                or list(normalize_checks(contract["checks"])) != contract["checks"] or not contract["checks"]):
            raise ValueError
    except (ValueError, TypeError, KeyError, TaskStoreError) as exc:
        raise TaskStoreError("functional_contract_invalid_or_stale") from exc
    return contract


def frozen_base(task: Any) -> str:
    """The base commit the approved plan froze for ``task`` (functional or handoff contract), or "".

    An executor that prepares its own worktree (OpenCode) starts from ``task.branch``
    and, when that is empty, from the repository's HEAD at dispatch time. A retry or a
    queued attempt can start hours after its contract was frozen, so HEAD has moved and
    validation then refused the finished work as ``functional_base_mismatch`` (#1526).
    Unreadable or conflicting contracts give "": validation reports them as before.
    """
    from .artifact_handoff import load_handoff_contract
    bases = set()
    for loader in (load_contract, load_handoff_contract):
        try:
            contract = loader(task)
        except TaskStoreError:
            continue
        base = contract.get("base_commit") if isinstance(contract, Mapping) else None
        if isinstance(base, str) and _SHA40.fullmatch(base):
            bases.add(base)
    return next(iter(bases)) if len(bases) == 1 else ""


def _working_directory(root: Path, relative: str) -> Path:
    candidate = root.joinpath(*PurePosixPath(relative).parts).resolve(strict=True)
    if not candidate.is_dir() or not candidate.is_relative_to(root):
        raise TaskStoreError("functional_directory_outside_worktree")
    return candidate


def _resolved_argv(profile: str) -> list[str]:
    if profile == "python_pytest":
        return [str(Path(sys.executable).resolve()), *_CATALOG[profile]["argv"][1:]]
    node, npm = shutil.which("node"), shutil.which("npm")
    if not node or not npm:
        raise TaskStoreError("functional_runtime_unavailable")
    npm_path = Path(npm).resolve()
    candidates = [npm_path] if npm_path.suffix == ".js" else [npm_path.parent / "node_modules/npm/bin/npm-cli.js"]
    cli = next((path for path in candidates if path.is_file()), None)
    if cli is None:
        raise TaskStoreError("functional_npm_cli_unavailable")
    return [str(Path(node).resolve()), str(cli.resolve()), "test"]


def _environment(root: Path, config_dir: Path | None = None) -> dict[str, str]:
    # Model/provider/GitHub credentials and parent Python injection flags are not inherited.
    # Retain non-secret OS user-identity keys: Windows lacks POSIX ``pwd``, so
    # ``getpass.getuser()`` raises OSError if none of these variables are set.
    names = ("PATH", "SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
             "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "COMSPEC", "PATHEXT", "LANG", "LC_ALL",
             "USERNAME", "USER", "LOGNAME")
    env = {key: os.environ[key] for key in names if key in os.environ}
    # The Owner's npm user/global configuration is never read. npm 10+ refuses one file
    # loaded as both user and global config ("double-loading config"), so each gets its
    # own empty file in the check's private directory (2026-11-14: with both set to the
    # null device, npm could not start inside any check).
    user_config = global_config = os.devnull
    if config_dir is not None:
        user_config, global_config = config_dir / "user.npmrc", config_dir / "global.npmrc"
        for path in (user_config, global_config):
            path.write_text("", encoding="utf-8")
        # Keep multi-account runtime state out of the checked worktree so tests that
        # enable REVERSE_AGENT_MULTI_ACCOUNT_ENABLED=1 do not write relative
        # .platform_v1_runtime/ files into a frozen ModelReview workspace.
        env["REVERSE_AGENT_MULTI_ACCOUNT_STORE"] = str(config_dir / "multi_account_break_even.json")
        env["REVERSE_AGENT_MULTI_ACCOUNT_ALERT_LOG_PATH"] = str(config_dir / "multi_account_alerts.jsonl")
    env.update(CI="true", PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE="1",
               NPM_CONFIG_OFFLINE="true", NPM_CONFIG_AUDIT="false",
               NPM_CONFIG_FUND="false", NPM_CONFIG_UPDATE_NOTIFIER="false",
               NPM_CONFIG_USERCONFIG=str(user_config), NPM_CONFIG_GLOBALCONFIG=str(global_config))
    return env


class _WindowsJob:
    """A job is assigned before resuming the child, so descendants cannot escape."""
    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes
        class Limits(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                        ("flags", wintypes.DWORD), ("minimum", ctypes.c_size_t), ("maximum", ctypes.c_size_t),
                        ("active", wintypes.DWORD), ("affinity", ctypes.c_size_t),
                        ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]
        class Extended(ctypes.Structure):
            _fields_ = [("basic", Limits), ("io", ctypes.c_ulonglong * 6),
                        ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                        ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.kernel.CreateJobObjectW.restype = wintypes.HANDLE
        self.kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        self.kernel.SetInformationJobObject.restype = wintypes.BOOL
        self.kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel.CloseHandle.restype = wintypes.BOOL
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = Extended()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error
        self.nt = ctypes.WinDLL("ntdll")
        self.nt.NtResumeProcess.argtypes = [wintypes.HANDLE]
        self.nt.NtResumeProcess.restype = wintypes.LONG

    def attach_and_resume(self, proc: subprocess.Popen[bytes]) -> None:
        import ctypes
        handle = int(proc._handle)
        if not self.kernel.AssignProcessToJobObject(self.handle, handle):
            raise ctypes.WinError(ctypes.get_last_error())
        if self.nt.NtResumeProcess(handle) < 0:
            raise OSError("functional_process_resume_failed")

    def close(self) -> None:
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


class ProcessCleanupUnconfirmed(subprocess.SubprocessError):
    """An owned process could not be confirmed stopped: it may still be running.

    Callers that turn this into a task failure classify it ``cleanup_unconfirmed`` so the
    attempt is held rather than replaced by a sibling execution (#1912 review).
    """


def _terminate(proc: subprocess.Popen[bytes], job: _WindowsJob | None) -> None:
    if job is not None:
        job.close()
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProcessCleanupUnconfirmed(f"process {proc.pid} not confirmed stopped: {exc}") from exc


def _evaluate_expected_red(check: Mapping[str, Any], observed: Mapping[str, Any]) -> dict[str, Any]:
    """Judge an explicit expected-RED phase (#1328 P0-C).

    The named tests MUST fail, every other observed failure is an unexpected
    break, and the counts must agree — so an expected-RED contract can never
    absorb collateral damage or a suite-wide failure.
    """
    expected = list(check["expected_failures"])
    report = observed.get("test_report") or {}
    failures = {item.get("test") for item in report.get("failures", ())}
    missing = [name for name in expected if name not in failures]
    unexpected = sorted(name for name in failures if name not in set(expected))
    # Exit 1 is pytest's plain "tests failed": the only outcome where every
    # targeted test actually ran to a verdict. An interrupted run (exit 2)
    # still writes a JUnit report holding the expected failure, but the tests
    # after the interrupt neither passed nor failed — not acceptable RED
    # evidence (#1354 review).
    met = (not missing and not unexpected and not observed.get("timed_out")
           and observed.get("exit_code") == 1
           and report.get("failed") == len(expected))
    return {"expected_failures": expected, "missing_expected_failures": missing,
            "unexpected_failures": unexpected, "expected_red_met": met}


# Files a test runner reads configuration or setup code from (#1605). Names match
# without regard to case: Windows opens ``Conftest.py`` when asked for ``conftest.py``.
_RUNNER_CONFIG_NAMES = frozenset({"conftest.py", "pytest.ini", ".pytest.ini", "pyproject.toml",
                                  "setup.cfg", "tox.ini", ".npmrc", "package.json"})
_RUNNER_CONFIG_RE = re.compile(r"(?:vitest|vite)\.(?:config|workspace)\.[cm]?[jt]sx?|vitest\.workspace\.json"
                               r"|\.mocharc(?:\.[a-z]+)?|\.pnp\.[a-z0-9.]+")
_VITEST_CONFIG_RE = re.compile(r"(?:vitest|vite)\.config\.[cm]?[jt]sx?")
_SETUP_KEYS = frozenset({"setupFiles", "globalSetup"})
_JS_ESCAPE_RE = re.compile(
    r"\\(?:x([0-9A-Fa-f]{2})|u\{([0-9A-Fa-f]+)\}|u([0-9A-Fa-f]{4})|(\r\n|\n|\r|\u2028|\u2029)|(['\"\\bfnrtv])|(.))"
)


def _decode_js_escapes(text: str) -> str:
    def _sub(match: re.Match[str]) -> str:
        hex2, brace, hex4, linecont, simple, other = match.groups()
        code = hex2 or brace or hex4
        if code is not None:
            cp = int(code, 16)
            return chr(cp) if 0 <= cp <= 0x10FFFF else match.group(0)
        if linecont is not None:
            return ""
        if simple is not None:
            return {"'": "'", '"': '"', "\\": "\\", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}[simple]
        return other if other is not None else match.group(0)

    return _JS_ESCAPE_RE.sub(_sub, text)


def _skip_ws_and_sep(text: str, pos: int) -> int:
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    return pos


def _scan_js_string(
    text: str, pos: int, *, allow_template_expr: bool = True
) -> tuple[str, int] | None:
    if pos >= len(text) or text[pos] not in ('"', "'", "`"):
        return None
    quote, j, n = text[pos], pos + 1, len(text)
    while j < n:
        if text[j] == "\\":
            j += 2
            continue
        if quote == "`" and not allow_template_expr and text[j:j + 2] == "${":
            raise ValueError("dynamic_setup_value")
        if text[j] == quote:
            return _decode_js_escapes(text[pos + 1:j]), j + 1
        j += 1
    return _decode_js_escapes(text[pos + 1:n]), n


_JS_EXPR_CONTINUATIONS = frozenset({".", "(", "[", "?", "+", "-", "*", "/", "%", "=", "!", "<", ">", "&", "|", "^"})


def _validate_expr_terminator(text: str, end: int, terminators: tuple[str, ...]) -> int:
    next_ws = _skip_ws_and_sep(text, end)
    if next_ws < len(text):
        ch = text[next_ws]
        if ch in _JS_EXPR_CONTINUATIONS or ch not in terminators:
            raise ValueError("dynamic_setup_value")
    return next_ws


def _find_matching_bracket(text: str, start: int) -> int | None:
    """Return index of matching ']' for '[' at start, respecting strings and escapes."""
    depth, j, n = 0, start, len(text)
    while j < n:
        c = text[j]
        if c in ('"', "'", "`"):
            res = _scan_js_string(text, j)
            j = res[1] if res is not None else n
            continue
        if c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return None


def _scan_static_string_expr(text: str, pos: int, terminators: tuple[str, ...]) -> tuple[str, int]:
    res = _scan_js_string(text, pos, allow_template_expr=False)
    if res is None:
        raise ValueError("dynamic_setup_value")
    parts = [res[0]]
    end = res[1]
    n = len(text)
    next_ws = _skip_ws_and_sep(text, end)
    while next_ws < n and text[next_ws] == "+":
        rhs_pos = _skip_ws_and_sep(text, next_ws + 1)
        rhs = _scan_js_string(text, rhs_pos, allow_template_expr=False)
        if rhs is None:
            raise ValueError("dynamic_setup_value")
        parts.append(rhs[0])
        end = rhs[1]
        next_ws = _skip_ws_and_sep(text, end)
    return "".join(parts), _validate_expr_terminator(text, end, terminators)


def _extract_setup_values(cleaned: str) -> list[str]:
    """Decode JS property keys & static setup values; fail closed on dynamic expressions."""
    found: list[str] = []
    i, n = 0, len(cleaned)
    while i < n:
        ch = cleaned[i]
        key: str | None = None
        next_i = i + 1
        if ch in ('"', "'", "`"):
            res = _scan_js_string(cleaned, i)
            if res is not None:
                key, next_i = res
        elif ch == "[":
            k_pos = _skip_ws_and_sep(cleaned, i + 1)
            matched = False
            if k_pos < n and cleaned[k_pos] in ('"', "'", "`"):
                try:
                    cand, close = _scan_static_string_expr(cleaned, k_pos, ("]",))
                    if close < n and cleaned[close] == "]":
                        key, next_i, matched = cand, close + 1, True
                except ValueError:
                    pass
            if not matched:
                prev = i - 1
                while prev >= 0 and cleaned[prev].isspace():
                    prev -= 1
                close = _find_matching_bracket(cleaned, i)
                if close is not None and (prev < 0 or cleaned[prev] in ("{", ",")):
                    after = _skip_ws_and_sep(cleaned, close + 1)
                    if after < n and cleaned[after] == ":":
                        raise ValueError("dynamic_setup_value")
        elif (ch.isalpha() or ch in ("_", "$", "\\")) and (i == 0 or not (cleaned[i - 1].isalnum() or cleaned[i - 1] in ("_", "$", "\\"))):
            j = i
            while j < n and (cleaned[j].isalnum() or cleaned[j] in ("_", "$", "\\", "{", "}")):
                j += 1
            key, next_i = _decode_js_escapes(cleaned[i:j]), j
        if key not in _SETUP_KEYS:
            i = next_i
            continue
        colon = _skip_ws_and_sep(cleaned, next_i)
        if colon >= n or cleaned[colon] != ":":
            raise ValueError("dynamic_setup_value")
        val_pos = _skip_ws_and_sep(cleaned, colon + 1)
        if val_pos >= n:
            raise ValueError("dynamic_setup_value")
        if cleaned[val_pos] in ('"', "'", "`"):
            val, after = _scan_static_string_expr(cleaned, val_pos, (",", "}", ";", ")"))
            if val:
                found.append(val)
            i = after
            continue
        if cleaned[val_pos] == "[":
            pos = val_pos + 1
            expect_item = True
            while pos < n:
                pos = _skip_ws_and_sep(cleaned, pos)
                if pos >= n:
                    raise ValueError("dynamic_setup_value")
                if cleaned[pos] == "]":
                    pos += 1
                    break
                if cleaned[pos] == ",":
                    pos += 1
                    expect_item = True
                    continue
                if not expect_item:
                    raise ValueError("dynamic_setup_value")
                val, pos = _scan_static_string_expr(cleaned, pos, (",", "]"))
                if val:
                    found.append(val)
                expect_item = False
            i = _validate_expr_terminator(cleaned, pos, (",", "}", ";", ")"))
            continue
        raise ValueError("dynamic_setup_value")
    return found
_JS_EXPR_END_KW = frozenset({
    "return", "throw", "case", "in", "of", "typeof", "void", "delete",
    "yield", "await", "else", "do", "new",
})


def _strip_js_comments(text: str) -> str:
    """Strip JS // and /* */ comments while preserving string and regex literals."""
    out: list[str] = []
    i, n = 0, len(text)
    expr_end = False
    while i < n:
        ch = text[i]
        if ch in ('"', "'", "`"):
            quote, j = ch, i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == quote:
                    j += 1
                    break
                j += 1
            out.append(text[i:j])
            i, expr_end = j, True
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            j = i + 2
            while j < n and text[j] not in "\r\n\u2028\u2029":
                j += 1
            out.append(" ")
            i = j
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            j = n if end == -1 else end + 2
            out.append(" ")
            i = j
        elif ch == "/" and not expr_end:
            j, in_class = i + 1, False
            while j < n:
                c = text[j]
                if c == "\\":
                    j += 2
                    continue
                if c == "[":
                    in_class = True
                elif c == "]" and in_class:
                    in_class = False
                elif c == "/" and not in_class:
                    j += 1
                    break
                elif c in "\r\n\u2028\u2029":
                    break
                j += 1
            out.append(" /re/ ")
            i, expr_end = j, True
        elif ch.isalnum() or ch in ("_", "$"):
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in ("_", "$")):
                j += 1
            word = text[i:j]
            out.append(word)
            i = j
            expr_end = word not in _JS_EXPR_END_KW
        else:
            out.append(ch)
            if not ch.isspace() and ch not in "\r\n\u2028\u2029":
                expr_end = ch in (")", "]")
            i += 1
    return "".join(out)
def _runner_config_name(name: str) -> bool:
    folded = name.casefold()
    return folded in _RUNNER_CONFIG_NAMES or bool(_RUNNER_CONFIG_RE.fullmatch(folded))


def _untracked_paths(root: Path) -> list[str]:
    """Every untracked and ignored path ``git status`` reports, whatever the ignore rules.

    Ignore rules (``.git/info/exclude`` and global excludes live outside the task
    worktree) only move a path from ``??`` to ``!!``; both are listed. An ignored
    directory is reported once, with a trailing slash. Optional locks stay off so
    the real index is never refreshed.
    """
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), "-c", "core.fsmonitor=false",
         "-c", "core.untrackedCache=false", "status", "--porcelain=v1", "-z", "--no-renames",
         "--ignored=matching", "--untracked-files=all"],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=120, check=False)
    if result.returncode:
        raise TaskStoreError("functional_git_observation_failed")
    return [entry[3:] for entry in result.stdout.decode("utf-8", "surrogateescape").split("\0")
            if entry[:3] in ("?? ", "!! ")]


def _collected_conftests(
    directory: Path, *, skip_pyvenv: bool = True, check_root_conftest: bool = False
) -> list[Path]:
    """conftest.py files pytest might collect or preload below an untracked directory."""
    from .workspace_dependencies import is_node_modules
    found = []
    stack = [directory]
    while stack:
        current = stack.pop()
        if skip_pyvenv and (current / "pyvenv.cfg").is_file():
            if check_root_conftest and current == directory:
                with os.scandir(current) as entries:
                    for entry in entries:
                        if (not entry.is_symlink() and not os.path.isjunction(entry.path)
                                and not entry.is_dir(follow_symlinks=False)
                                and entry.name.casefold() == "conftest.py"):
                            found.append(Path(entry.path))
            continue
        with os.scandir(current) as entries:
            for entry in entries:
                if entry.is_symlink() or os.path.isjunction(entry.path):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.casefold() != ".git" and not is_node_modules(entry.name):
                        stack.append(Path(entry.path))
                elif entry.name.casefold() == "conftest.py":
                    found.append(Path(entry.path))
    return found


def _setup_files(config: Path, root: Path) -> list[Path]:
    """Existing workspace files a vitest/vite config names as setupFiles or globalSetup."""
    if config.stat().st_size > 1048576:
        raise TaskStoreError("functional_runner_config_too_large")
    found = []
    cleaned = _strip_js_comments(config.read_text(encoding="utf-8", errors="replace"))
    try:
        values = _extract_setup_values(cleaned)
    except ValueError as exc:
        relative = config.relative_to(root).as_posix() if config.is_relative_to(root) else config.name
        raise TaskStoreError(f"functional_runner_config_unreviewed:{relative}") from exc
    for raw_value in values:
        value = raw_value.replace("\\", "/")
        if "\x00" in value:
            continue
        path = config.parent.joinpath(*PurePosixPath(value).parts).resolve()
        if path.is_relative_to(root) and path.is_file():
            found.append(path)
    return found


def _require_reviewed(root: Path, tree: str, path: Path) -> None:
    """``path`` must be a blob of the reviewed tree with exactly its on-disk content."""
    relative = path.relative_to(root).as_posix()
    entry = git_output(root, "ls-tree", "-z", tree, "--", relative).rstrip("\0")
    meta, _, name = entry.partition("\t")
    fields = meta.split(" ")
    same_name = name == relative or (os.name == "nt" and name.casefold() == relative.casefold())
    if (len(fields) != 3 or fields[1] != "blob" or not same_name
            or git_output(root, "hash-object", "--", relative) != fields[2]):
        raise TaskStoreError(f"functional_runner_config_unreviewed:{relative}")


def _require_reviewed_runner_inputs(
    check: Mapping[str, Any], root: Path, tree: str, *, excluded_scratch: tuple[Path, ...] = (),
) -> None:
    """Refuse a check whose runner would load configuration the review never saw (#1605).

    A runner may prefer an untracked file over a tracked one (vitest picks an
    ignored ``vitest.config.mjs`` over the tracked ``vite.config.ts``; pytest loads
    every ``conftest.py`` on its way to a test). Each such file on disk must be in
    the reviewed tree with the same content. The tree decides, not ignore rules:
    a task can hide a file through ``.git/info/exclude`` or a global excludes file.
    """
    cwd = _working_directory(root, check["working_directory"])
    anchors = {cwd, *(parent for parent in cwd.parents if parent.is_relative_to(root))}
    collected = []
    for target in check.get("targets", ()):
        path = cwd.joinpath(*PurePosixPath(target).parts).resolve()
        anchors.update(parent for parent in path.parents if parent.is_relative_to(root))
        if path.is_dir():
            anchors.add(path)
            collected.append(path)
    if check["profile_id"] == "python_pytest" and not check.get("targets"):
        collected.append(cwd)

    candidates: set[Path] = set()
    for directory in anchors:
        with os.scandir(directory) as entries:
            candidates.update(Path(entry.path) for entry in entries
                              if _runner_config_name(entry.name) and not entry.is_dir())
    untracked = _untracked_paths(root)
    for relative in untracked:
        path = root.joinpath(*PurePosixPath(relative.rstrip("/")).parts)
        if not relative.endswith("/") and _runner_config_name(path.name) and path.parent in anchors:
            candidates.add(path)
    # Require anchor runner configs to match the reviewed tree first.
    for path in sorted(candidates):
        _require_reviewed(root, tree, path)

    skip_pyvenv = not any(
        "collect-in-virtualenv" in (path.read_text(encoding="utf-8", errors="replace").lower())
        or "collect_in_virtualenv" in (path.read_text(encoding="utf-8", errors="replace").lower())
        for path in candidates
        if path.name.casefold() in {"pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"}
    )

    def pytest_may_load(path: Path, *, directory: bool) -> bool:
        from .workspace_dependencies import is_node_modules
        for top in collected:
            if path == top or path.is_relative_to(top):
                parts = path.relative_to(top).parts
                if not any(part.casefold() == ".git" or is_node_modules(part) for part in (parts if directory else parts[:-1])):
                    return True
        if check["profile_id"] == "python_pytest":
            for anchor in anchors:
                if path.is_relative_to(anchor):
                    rel_parts = path.relative_to(anchor).parts
                    if rel_parts and rel_parts[0].casefold().startswith("test"):
                        if not any(part.casefold() == ".git" or is_node_modules(part) for part in (rel_parts if directory else rel_parts[:-1])):
                            return True
        return False

    conftest_candidates: set[Path] = set()
    def is_test_preload_dir(p: Path) -> bool:
        return check["profile_id"] == "python_pytest" and any(
            p.parent == anchor and p.name.casefold().startswith("test") for anchor in anchors
        )
    for relative in untracked:
        path = root.joinpath(*PurePosixPath(relative.rstrip("/")).parts)
        if any(path.is_relative_to(scratch) for scratch in excluded_scratch):
            continue  # Local delivery also passes these exact paths to pytest --ignore.
        if relative.endswith("/"):
            if pytest_may_load(path, directory=True):
                conftest_candidates.update(
                    _collected_conftests(path, skip_pyvenv=skip_pyvenv, check_root_conftest=is_test_preload_dir(path)))
            # A targeted directory or anchor/test* dir inside an ignored tree is still inspectable.
            for top in collected:
                if top != path and top.is_relative_to(path):
                    conftest_candidates.update(
                        _collected_conftests(top, skip_pyvenv=skip_pyvenv, check_root_conftest=is_test_preload_dir(top)))
            if check["profile_id"] == "python_pytest":
                for anchor in anchors:
                    if anchor == path or anchor.is_relative_to(path):
                        with os.scandir(anchor) as entries:
                            for entry in entries:
                                if (not entry.is_symlink() and not os.path.isjunction(entry.path)
                                        and entry.is_dir(follow_symlinks=False)
                                        and entry.name.casefold().startswith("test")):
                                    conftest_candidates.update(
                                        _collected_conftests(Path(entry.path), skip_pyvenv=skip_pyvenv, check_root_conftest=True))
        elif path.name.casefold() == "conftest.py" and pytest_may_load(path, directory=False):
            conftest_candidates.add(path)
    for path in sorted(conftest_candidates):
        _require_reviewed(root, tree, path)
    candidates.update(conftest_candidates)
    for path in sorted(candidates):
        if path.parent == cwd and _VITEST_CONFIG_RE.fullmatch(path.name.casefold()):
            for setup in _setup_files(path, root):
                _require_reviewed(root, tree, setup)


def _run_check(
    check: Mapping[str, str], root: Path, *, excluded_scratch: tuple[Path, ...] = (),
) -> dict[str, Any]:
    profile = check["profile_id"]
    missing = _missing_targets([check], root)
    if missing:
        raise TaskStoreError("\n".join(f"functional_target_missing:{path}" for path in missing))
    cwd = _working_directory(root, check["working_directory"])
    # npm reads project configuration independently of user/global configuration.
    # Refuse it without inspecting potentially sensitive configuration contents.
    if profile == "npm_test" and any((directory / ".npmrc").exists()
            for directory in (cwd, *cwd.parents) if directory.is_relative_to(root)):
        raise TaskStoreError("functional_npm_project_config_unsupported")
    argv = _resolved_argv(profile)
    with tempfile.TemporaryDirectory(prefix="nerelan-functional-check-") as temporary:
        config = Path(temporary) / "npm-config"
        config.mkdir()
        env = _environment(root, config)
        report = Path(temporary) / "tests.xml"
        report_kind = "junit"
        if profile == "python_pytest":
            argv.extend([f"--rootdir={cwd}", f"--junitxml={report}"])
            argv.extend(f"--ignore={path}" for path in excluded_scratch)
            for target in check.get("targets", ()):
                path = cwd.joinpath(*PurePosixPath(target).parts).resolve()
                if not path.is_relative_to(root) or not path.exists():
                    raise TaskStoreError(f"functional_target_missing:{PurePosixPath(check['working_directory']) / target}")
                argv.append(target)
        if profile == "npm_test":
            package = cwd / "package.json"
            if package.stat().st_size > 1048576:
                raise TaskStoreError("functional_package_metadata_too_large")
            scripts = json.loads(package.read_text(encoding="utf-8")).get("scripts", {})
            command = scripts.get("test", "") if isinstance(scripts, dict) else ""
            if isinstance(scripts, dict) and any(scripts.get(key) for key in ("pretest", "posttest")):
                raise TaskStoreError("functional_npm_lifecycle_hooks_unsupported")
            if command == "node --test":
                report_kind = "tap"
                argv.extend(["--", "--test-reporter=tap"])
            elif command == "vitest run":
                argv.extend(["--", "--reporter=junit", f"--outputFile={report}"])
            else:
                raise TaskStoreError("functional_npm_test_runner_unsupported")
            config_root = Path(temporary)
            for name in ("user.npmrc", "global.npmrc"):
                (config_root / name).write_text("", encoding="utf-8")
            env.update(NPM_CONFIG_USERCONFIG=str(config_root / "user.npmrc"),
                       NPM_CONFIG_GLOBALCONFIG=str(config_root / "global.npmrc"),
                       NPM_CONFIG_CACHE=str(config_root / "cache"))
        with _npm_dependencies(cwd, root) if profile == "npm_test" else contextlib.nullcontext():
            result = _run_process(check, argv, cwd, env)
        tail = result.pop("_output_tail")
        result["test_report"] = _test_report(report_kind, report, tail)
        if result["timed_out"]:
            result["test_report"]["accepted"] = False
        return result


def check_local_delivery(profile: str, root: Path, head: str) -> tuple[int, str, str, str]:
    """Return the checked Git tree only on success, for comparison with the delivery commit."""
    check = {"profile_id": profile, "working_directory": "."}
    if profile not in _CATALOG:
        return -1, "", "project_validation_unavailable", ""
    try:
        _, tree, _, hygiene = _snapshot_workspace(root, head)
        if hygiene["exit_code"]:
            return -1, "", "functional_patch_hygiene_failed", ""
        # A restricted Windows worker may leave private pytest temp directories.
        # Only exclude confirmed, untracked scratch absent from the delivery tree.
        excluded = ()
        if profile == "python_pytest":
            from reverse_agent.executor_neutral.core import _ignored_native_scratch
            excluded = tuple(p for p in root.iterdir() if _ignored_native_scratch(p)
                             and not git_output(root, "ls-tree", tree, "--", p.name))
        _require_reviewed_runner_inputs(check, root, tree, excluded_scratch=excluded)
        observed = _run_check(check, root, excluded_scratch=excluded)
        if git_output(root, "rev-parse", "HEAD") != head or _snapshot_workspace(root, head)[1] != tree:
            return -1, "", "functional_artifact_changed_during_checks", ""
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, TaskStoreError) as exc:
        reason = str(exc).split(":", 1)[0] if isinstance(exc, TaskStoreError) else "functional_observation_failed"
        return -1, "", reason, ""
    report = observed["test_report"]
    summary = f"通过 {report['passed']}，失败 {report['failed']}，跳过 {report['skipped']}"
    if observed["timed_out"]:
        return -1, summary, "check_timeout", ""
    if observed["exit_code"] or not report["accepted"]:
        return observed["exit_code"] or 1, summary, "functional_check_failed" if report["failed"] else "functional_check_not_run", ""
    return 0, summary, "", tree


def _failure_item(case: Any, problem: Any) -> dict[str, str]:
    name = "::".join(part for part in (case.get("classname", ""), case.get("name", "")) if part)
    lines = (problem.text or "").strip().splitlines()
    message = problem.get("message") or (lines[-1] if lines else "")
    return {"test": _feedback_text(name, 200), "message": _feedback_text(message, 300)}


def _feedback_text(value: Any, limit: int) -> str:
    """Bounded, secret-redacted text that a later attempt may read as feedback."""
    from .codex_protocol import public_text
    return public_text(str(value or ""), limit)


def _decode_output(data: bytes) -> str:
    """Decode runner output: UTF-8 when valid, else the host console/ANSI code page."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    fallback = locale.getpreferredencoding(False)
    if os.name == "nt" and not fallback:
        fallback = "mbcs"
    try:
        return data.decode(fallback or "utf-8", errors="replace")
    except (LookupError, UnicodeDecodeError):
        return data.decode("utf-8", errors="replace")


_RUNNER_MISSING_PATTERNS = (
    "is not recognized as an internal or external command",
    "不是内部或外部命令",
    "command not found",
    "no module named pytest",
    "no module named 'pytest'",
    "cannot find module 'jest'",
    "cannot find module 'vitest'",
    "cannot find module 'npm'",
    "could not determine executable to run",
    "spawn enoent",
)
_CANDIDATE_ABORT_MARKERS = (
    "error collecting",
    "collection error",
    "syntaxerror",
    "indentationerror",
    "importerror",
    "modulenotfounderror",
    "nameerror",
    "conftest.py",
    "pretest",
    "posttest",
    "npm err! code elifecycle",
    "cannot find module './",
    "cannot find module '../",
    "err_module_not_found",
)


def _is_runner_not_run(check: Mapping[str, Any]) -> bool:
    """True only when a check failed because its runner could not start (#1505).

    Excludes candidate collection/syntax/import/conftest/pretest failures even
    when JUnit reports 0 tests.
    """
    code = check.get("exit_code")
    if code in (None, 0) or check.get("timed_out"):
        return False
    report = check.get("test_report") or {}
    if int(report.get("tests") or 0) > 0 or report.get("failures"):
        return False
    tail_lower = str(report.get("output_tail") or "").lower()
    if any(marker in tail_lower for marker in _CANDIDATE_ABORT_MARKERS):
        return False
    if int(code) in (127, 9009):
        return True
    return any(pat in tail_lower for pat in _RUNNER_MISSING_PATTERNS)


def _test_report(kind: str, report: Path, tail: bytes) -> dict[str, Any]:
    counts = {"tests": 0, "passed": 0, "failed": 0, "skipped": 0}
    failures: list[dict[str, str]] = []
    try:
        if kind == "junit":
            if not report.is_file() or report.stat().st_size > 8388608:
                raise ValueError
            raw = report.read_bytes()
            if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
                raise ValueError
            cases = list(ET.fromstring(raw).iter("testcase"))
            counts["tests"] = len(cases)
            for case in cases:
                problem = case.find("failure") if case.find("failure") is not None else case.find("error")
                key = "failed" if problem is not None else (
                    "skipped" if case.find("skipped") is not None else "passed")
                counts[key] += 1
                if problem is not None and len(failures) < MAX_REPORTED_FAILURES:
                    failures.append(_failure_item(case, problem))
        else:
            summary = _decode_output(tail)
            observed = {key: int(value) for key, value in re.findall(
                r"(?m)^# (tests|pass|fail|cancelled|skipped) (\d+)\s*$", summary)}
            if set(observed) != {"tests", "pass", "fail", "cancelled", "skipped"}:
                raise ValueError
            counts.update(tests=observed["tests"], passed=observed["pass"],
                          failed=observed["fail"] + observed["cancelled"], skipped=observed["skipped"])
        complete = counts["tests"] == counts["passed"] + counts["failed"] + counts["skipped"]
        result = {"format": kind, **counts, "accepted": complete and counts["passed"] > 0 and counts["failed"] == 0}
    except (OSError, ValueError, ET.ParseError):
        result = {"format": kind, **counts, "accepted": False}
    # Break-even outcomes are recorded once per Goal at its terminal status
    # (control_store.refresh_goal_status): a per-check row has no mode, cost or
    # size, never trains the selector and only evicts real rows from the
    # bounded ledger.
    # What a retry needs to fix: the failing tests, or the end of the output when none were named.
    if failures:
        result["failures"] = failures
    elif not result["accepted"] and tail:
        result["output_tail"] = _feedback_text(_decode_output(tail)[-FEEDBACK_TAIL_CHARS:],
                                               FEEDBACK_TAIL_CHARS * 4)
    return result


def check_timeout_seconds(check: Mapping[str, Any]) -> int:
    """The profile's timeout, scaled by the number of named test files (capped)."""
    targets = check.get("targets") or ()
    return _CATALOG[check["profile_id"]]["timeout_seconds"] * min(max(1, len(targets)), MAX_TIMEOUT_TARGETS)


def _run_process(check: Mapping[str, str], argv: list[str], cwd: Path, env: dict[str, str]) -> dict[str, Any]:
    profile = check["profile_id"]
    started = time.monotonic()
    job = _WindowsJob() if os.name == "nt" else None
    try:
        proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, env=env, shell=False,
                                start_new_session=os.name != "nt",
                                creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW | 4) if job else 0)
        if job:
            try:
                job.attach_and_resume(proc)
            except BaseException:
                job.close()
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=10)
                raise
    except BaseException:
        if job:
            job.close()
        raise
    output_hash = hashlib.sha256()
    output_size = [0]
    retained = bytearray()
    def drain() -> None:
        assert proc.stdout is not None
        while chunk := proc.stdout.read(8192):
            output_hash.update(chunk)
            output_size[0] += len(chunk)
            retained.extend(chunk)
            if len(retained) > OUTPUT_LIMIT:
                del retained[:-OUTPUT_LIMIT]
    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=check_timeout_seconds(check))
        reader.join(timeout=2)
        if reader.is_alive():
            timed_out = True
            _terminate(proc, job)
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate(proc, job)
    finally:
        if job:
            job.close()
        else:
            _terminate(proc, None)
        reader.join(timeout=10)
        if not reader.is_alive() and proc.stdout is not None:
            proc.stdout.close()
    if reader.is_alive():
        raise TaskStoreError("functional_output_drain_incomplete")
    return {**check, "argv": argv, "argv_digest": digest(argv), "exit_code": proc.returncode,
            "timed_out": timed_out, "duration_ms": round((time.monotonic() - started) * 1000),
            "output_digest": output_hash.hexdigest(), "output_bytes": output_size[0],
            "output_truncated": output_size[0] > OUTPUT_LIMIT, "_output_tail": bytes(retained)}


def require_reviewable_patch(root: Path, base: str, tree: str, *, allowed_paths: tuple[str, ...] = (),
                             scope_base: str = "") -> None:
    """Apply the review packet's own diff limit before accepting a producer."""
    from .model_review import exact_diff
    try:
        exact_diff(root, base, tree)
    except TaskStoreError as exc:
        raise TaskStoreError(f"functional_observation_failed:{exc}") from exc
    if allowed_paths:
        from reverse_agent.executor_neutral.core import _path_allowed
        result = subprocess.run(
            ["git", "-C", str(root), "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff",
             "--no-textconv", scope_base or base, tree, "--"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=False,
        )
        try:
            if result.returncode or (result.stdout and not result.stdout.endswith(b"\0")):
                raise ValueError
            paths = result.stdout.decode("utf-8").split("\0")
        except ValueError as exc:
            raise TaskStoreError("functional_observation_failed:artifact_paths_unreadable") from exc
        if any(path and ("\\" in path or not _path_allowed(path, allowed_paths)) for path in paths):
            raise TaskStoreError("functional_observation_failed:artifact_path_outside_allowlist")


def validate_functional(task: Any, *, worktree: str | Path, base_commit: str, execution_id: str) -> dict[str, Any] | None:
    contract = load_contract(task)
    if contract is None:
        return None
    result: dict[str, Any] = {"version": 1, "task_id": task.id, "execution_id": execution_id,
        "contract_digest": digest(contract), "repository": task.repository, "base_commit": base_commit,
        "head_before": "", "head_after": "", "tree_before": "", "tree_after": "",
        "checks": [], "passed": False, "verified": False, "status": "FAILED", "reason": ""}
    try:
        if base_commit != contract["base_commit"]:
            raise TaskStoreError("functional_base_mismatch")
        root = Path(worktree).resolve(strict=True)
        binding = resolve_repository_workspace(task.repository, source_dir=root)
        if binding.repo_dir != root:
            raise TaskStoreError("functional_worktree_root_required")
        if (root / ".reverse-agent-handoff").exists():
            raise TaskStoreError("functional_transient_handoff_present")
        result["head_before"] = git_output(root, "rev-parse", "HEAD")
        if git_output(root, "merge-base", base_commit, result["head_before"]) != base_commit:
            raise TaskStoreError("functional_base_ancestry_mismatch")
        try:
            _, before, changed, hygiene = _snapshot_workspace(root, base_commit)
        except SnapshotIndirectionError as exc:
            result["hygiene_diagnostics"] = [{"path": item["path"], "rule": item["rule"]} for item in exc.violations]
            raise TaskStoreError("functional_patch_hygiene_failed")
        result["tree_before"] = before
        result["hygiene_diagnostics"] = public_hygiene(hygiene, include_locations=True)["diagnostics"]
        from .artifact_handoff import check_input_snapshot, _digest as artifact_digest
        consumed = check_input_snapshot(task, root, head=result["head_before"], tree=before)
        if consumed is not None:
            result["artifact_input_digest"] = artifact_digest(consumed)
        if hygiene["exit_code"] != 0:
            raise TaskStoreError("functional_patch_hygiene_failed")
        if contract["requires_implementation"]:
            if not changed:
                raise TaskStoreError("functional_implementation_missing")
            require_reviewable_patch(root, base_commit, before,
                                     allowed_paths=tuple(contract.get("allowed_paths", ())),
                                     scope_base=consumed["producer"]["commit"] if consumed else "")
        missing = _missing_targets(contract["checks"], root)
        if missing:
            result["missing_targets"] = missing
            raise TaskStoreError("\n".join(f"functional_target_missing:{path}" for path in missing))
        for check in contract["checks"]:
            _require_reviewed_runner_inputs(check, root, before)
        for check in contract["checks"]:
            observed = _run_check(check, root)
            if "expected_failures" in check:
                observed.update(_evaluate_expected_red(check, observed))
                result["checks"].append(observed)
                if not observed["expected_red_met"]:
                    break
                continue
            result["checks"].append(observed)
            if observed["timed_out"] or observed["exit_code"] != 0 or not observed["test_report"]["accepted"]:
                break
        result["head_after"] = git_output(root, "rev-parse", "HEAD")
        _, after, _, after_hygiene = _snapshot_workspace(root, base_commit)
        result["tree_after"] = after
        if before != after or result["head_before"] != result["head_after"]:
            raise TaskStoreError("functional_artifact_changed_during_checks")
        # A timeout is only a check_timeout when no test was observed failing;
        # observed failures stay ordinary capability failures (#1280).
        if any(check["timed_out"] for check in result["checks"]) and not any(
                check["test_report"].get("failed", 0) for check in result["checks"]):
            raise TaskStoreError("check_timeout")
        if after_hygiene["exit_code"] != 0:
            raise TaskStoreError("functional_patch_hygiene_failed")
        if len(result["checks"]) != len(contract["checks"]) or any(
            (not check["expected_red_met"]) if "expected_failures" in check else
            (check["timed_out"] or check["exit_code"] != 0 or not check["test_report"]["accepted"])
            for check in result["checks"]
        ):
            red_missed = next((check for check in result["checks"]
                               if "expected_failures" in check and not check["expected_red_met"]), None)
            if red_missed is not None:
                # Name the exact contract breach so the next repair step knows
                # which expected failure was missing or which test broke (#1328 P0-C).
                raise TaskStoreError("expected_red_missing:" + ",".join(red_missed["missing_expected_failures"])
                                     if red_missed["missing_expected_failures"] else
                                     "expected_red_unexpected:" + ",".join(red_missed["unexpected_failures"]))
            if (any(_is_runner_not_run(check) for check in result["checks"])
                    and not any(int((check.get("test_report") or {}).get("tests") or 0) > 0 for check in result["checks"])):
                raise TaskStoreError("functional_check_not_run")
            raise TaskStoreError("functional_check_failed")
        result.update(passed=True, verified=task.executor_kind != "deterministic_fixture",
                      status="FIXTURE_VERIFIED" if task.executor_kind == "deterministic_fixture" else "VERIFIED")
        if any("expected_failures" in check for check in contract["checks"]):
            # The phase acceptance is the RED evidence itself; the plan's GREEN
            # phase is a separate task with its own contract.
            result["expected_red_phase"] = True
    except (TaskStoreError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        result["reason"] = str(exc) if isinstance(exc, TaskStoreError) else f"functional_observation_failed:{type(exc).__name__}"
    if not result["passed"]:
        reason = result["reason"]
        result["failure_kind"] = (
            "target_mismatch" if reason.startswith("functional_target_missing:") else
            "patch_hygiene" if reason == "functional_patch_hygiene_failed" else
            # The task left runner configuration outside the reviewed diff (#1605).
            "unreviewed_runner_config" if reason.startswith("functional_runner_config_unreviewed:") else
            "check_timeout" if reason == "check_timeout" else
            "expected_red" if reason.startswith(("expected_red_missing:", "expected_red_unexpected:")) else
            "capability_failure" if reason == "functional_check_failed" and any(
                (check.get("test_report") or {}).get("failed", 0) for check in result["checks"])
            else "host_observation")
    return result


def functional_feedback(result: Mapping[str, Any]) -> str:
    lines = [f"Reason: {result.get('reason') or 'functional_check_failed'}"]
    for item in result.get("hygiene_diagnostics", ())[:20]:
        location = _whitespace_line(item)
        suffix = f" (line {location})" if location else ""
        lines.append(f"Artifact rule {item['rule']}: {item['path']}{suffix}")
    for check in result.get("checks", ()):
        report = check.get("test_report") or {}
        targets = " ".join(check.get("targets", ())) or check.get("working_directory", ".")
        state = "timed out" if check.get("timed_out") else f"exit {check.get('exit_code')}"
        not_run = _is_runner_not_run(check)
        lines.append(f"{check.get('profile_id')} {targets}: {state}, "
                     f"{report.get('passed', 0)} passed, {report.get('failed', 0)} failed"
                     + (" (no tests observed; the check could not run)" if not_run else "")
                     + (" (incomplete report; not accepted)" if check.get("timed_out") else ""))
        lines += [f"  FAILED {item['test']}: {item['message']}" for item in report.get("failures", ())]
        if report.get("output_tail"):
            lines.append("  Output tail:\n" + report["output_tail"])
    return "\n".join(lines)


def _whitespace_line(item: Mapping[str, Any]) -> str:
    value = item.get("line")
    if (item.get("rule") == "whitespace" and isinstance(value, str)
            and re.fullmatch(r"[1-9][0-9]{0,8}", value)):
        return value
    return ""


def public_hygiene(hygiene: Mapping[str, Any], *, include_locations: bool = False) -> dict[str, Any]:
    # Retained snapshot comparisons depend on the default projection staying unchanged.
    rows = hygiene.get("diagnostics", hygiene.get("artifact_violations", ()))
    diagnostics = [{"path": re.sub(r"[^A-Za-z0-9_./? -]", "?", _feedback_text(item["path"], 180)),
                    "rule": item["rule"]} for item in rows[:20]]
    if include_locations:
        for source, target in zip(rows[:20], diagnostics):
            location = _whitespace_line(source)
            if location:
                target["line"] = location
    if hygiene.get("exit_code") and not diagnostics:
        diagnostics = [{"path": "(patch)", "rule": "whitespace"}]
    return {"exit_code": hygiene.get("exit_code"), "diagnostics": diagnostics,
            "diagnostics_truncated": bool(hygiene.get("diagnostics_truncated")) or len(rows) > 20,
            "observation_digest": digest(hygiene)}


def run_task_validation(store: Any, task_id: str, *, worktree: str | Path, base_commit: str = "",
                        execution_id: str = "", lease: Any = None) -> tuple[str, int, str, str]:
    """Run the approved oracle, or legacy hygiene, and persist fenced proof.

    The caller retains its existing lifecycle/checkpoint writes. Evidence is
    written first; a crash before binding its digest cannot claim verification.
    """
    from .task_runtime import LocalValidationRunner
    task = store.get_task(task_id)
    try:
        contract = load_contract(task)
    except TaskStoreError as exc:
        return FUNCTIONAL_COMMAND_ID, -1, str(exc), ""
    if contract is None:
        code, output, output_digest = LocalValidationRunner().run(
            task_id=task_id, command_id="git_diff_check", cwd=str(worktree))
        if code == 0:
            try:
                passed, reason = validate_required_artifacts(task, worktree)
            except TaskStoreError as exc:
                passed, reason = False, str(exc)
            if not passed:
                # A model's exit=0 and a clean git diff do not prove that a
                # requested exact-SHA review report was produced.
                return "required_review_artifact", 1, reason, ""
        return "git_diff_check", code, output, output_digest
    if lease is not None:
        store._validate_durable_lease(lease.run_id, lease.owner, lease.epoch)
    from .artifact_handoff import bind_consumer_input, recover_export_validation, retain_validated_artifact
    try:
        consumed = bind_consumer_input(store, task_id, lease=lease, allow_create=False)
        if consumed is not None:
            if base_commit not in {consumed["base_commit"], consumed["producer"]["commit"]}:
                raise TaskStoreError("artifact_validation_base_mismatch")
            base_commit = consumed["base_commit"]
        recovered = recover_export_validation(store, task_id, worktree=worktree, lease=lease)
        if recovered:
            return FUNCTIONAL_COMMAND_ID, 0, "", recovered
    except (TaskStoreError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        reason = str(exc) if isinstance(exc, TaskStoreError) else "artifact_retention_observation_failed"
        return FUNCTIONAL_COMMAND_ID, 1, reason, ""
    # A replay of a consumed timeout allowance reuses the persisted result only
    # while the exact failed tree and approved contract still match.
    from .artifact_handoff import _load_evidence
    from .contract_recovery import KINDS, failed_snapshot
    prior_results = [row for row in task.evidence_refs if row.get("category") == RESULT_CATEGORY]
    if prior_results:
        prior_result = json.loads(prior_results[-1]["detail"])
        if prior_result.get("failure_kind") in KINDS:
            try:
                snapshot = failed_snapshot(task, root=Path(worktree))
                if (base_commit != snapshot["base_commit"]
                        or git_output(Path(worktree), "rev-parse", "HEAD") != snapshot["head"]
                        or _snapshot_workspace(Path(worktree), base_commit)[1] != snapshot["tree"]):
                    raise TaskStoreError("failed_snapshot_workspace_changed")
                return FUNCTIONAL_COMMAND_ID, 1, prior_result["reason"], snapshot["result_digest"]
            except (TaskStoreError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                return FUNCTIONAL_COMMAND_ID, 1, str(exc), ""
    timeout_attempt = _load_evidence(task, "TimeoutCheckAttempt", task.execution_id)
    if timeout_attempt is not None:
        rows = [row for row in task.evidence_refs if row.get("category") == RESULT_CATEGORY]
        if rows:
            previous = json.loads(rows[-1]["detail"])
            if (digest(previous) == rows[-1].get("value") == rows[-1].get("raw_json_digest")
                    and previous.get("task_id") == task.id and previous.get("repository") == task.repository
                    and previous.get("status") == rows[-1].get("status")
                    and previous.get("contract_digest") == digest(contract)
                    and previous.get("execution_id") == task.execution_id
                    and previous.get("base_commit") == base_commit
                    and previous.get("tree_before") == _snapshot_workspace(Path(worktree), base_commit)[1]
                    and previous.get("head_before") == git_output(Path(worktree), "rev-parse", "HEAD")):
                return FUNCTIONAL_COMMAND_ID, 0 if previous["passed"] else 1, previous["reason"], digest(previous)
        return FUNCTIONAL_COMMAND_ID, 1, "check_timeout", ""
    result = validate_functional(task, worktree=worktree,
                                 base_commit=base_commit,
                                 execution_id=execution_id or task.execution_id)
    assert result is not None
    result["run_id"] = lease.run_id if lease is not None else ""
    result["lease_epoch"] = lease.epoch if lease is not None else None
    if result["passed"] and consumed is not None:
        try:
            if bind_consumer_input(store, task_id, lease=lease, allow_create=False) != consumed:
                raise TaskStoreError("artifact_input_changed_during_validation")
        except (TaskStoreError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            result.update(passed=False, verified=False, status="FAILED", reason=(str(exc)
                          if isinstance(exc, TaskStoreError) else "artifact_input_observation_failed"))
    from .contract_recovery import KINDS, retain_failed_tree
    if not result["passed"] and result.get("failure_kind") in KINDS | {"check_timeout"}:
        # Only recoverable misses keep their tree; capability failures retry as before.
        try:
            retain_failed_tree(store, task_id, result, worktree=worktree, lease=lease)
        except (TaskStoreError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            # Without a retained tree there is nothing to fix up from: keep the
            # observed reason and let the ordinary retry path handle it.
            result.update(failure_kind="host_observation",
                          snapshot_error=f"failed_snapshot_unavailable:{type(exc).__name__}")
        if result.get("failure_kind") == "check_timeout":
            from .artifact_handoff import _load_evidence
            prior = _load_evidence(store.get_task(task_id), "TimeoutCheckAttempt", task.execution_id)
            safe = (all(check.get("targets") and all(
                        (Path(worktree) / check["working_directory"] / target.split("::", 1)[0]).is_file()
                        for target in check["targets"]) for check in contract["checks"])
                    and not any((check.get("test_report") or {}).get("failed", 0)
                                for check in result["checks"]))
            if prior is None:
                store._bind_artifact_evidence(task_id, category="TimeoutCheckAttempt", label=task.execution_id,
                                             document=result, lease=lease)
            if prior is None and safe:
                result = validate_functional(task, worktree=worktree, base_commit=base_commit,
                                             execution_id=execution_id or task.execution_id)
                result["run_id"] = lease.run_id if lease is not None else ""
                result["lease_epoch"] = lease.epoch if lease is not None else None
    identity = digest(result)
    fields = dict(category=RESULT_CATEGORY, label=FUNCTIONAL_COMMAND_ID, value=identity,
                  status=result["status"], detail=canonical(result), raw_json_digest=identity)
    if lease is None:
        store.add_evidence(task_id, **fields)
    else:
        store._fenced_add_evidence(lease.run_id, task_id, **fields, owner=lease.owner, epoch=lease.epoch)
    if not result["passed"]:
        # The next attempt (retry or escalation) sees this through its context packet.
        title = "Functional check could not run" if result.get("reason") == "functional_check_not_run" else "Functional check failed"
        feedback = dict(event_type="VALIDATED", title=title,
                        description=functional_feedback(result), metadata={"validation_result": identity})
        if lease is None:
            store.add_event(task_id, **feedback)
        else:
            store._fenced_add_event(lease.run_id, task_id, **feedback, owner=lease.owner, epoch=lease.epoch)
    if result["passed"] and result["verified"]:
        try:
            retain_validated_artifact(store, task_id, identity, worktree=worktree, lease=lease)
        except (TaskStoreError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            reason = str(exc) if isinstance(exc, TaskStoreError) else "artifact_retention_observation_failed"
            return FUNCTIONAL_COMMAND_ID, 1, reason, identity
    return FUNCTIONAL_COMMAND_ID, 0 if result["passed"] else 1, result["reason"], identity


def functional_evidence(task: Any, *, include_check_targets: bool = False) -> dict[str, Any]:
    """Safe read-only proof; approved paths are opt-in for the task UI."""
    if isinstance(task, Mapping):
        from types import SimpleNamespace
        task = SimpleNamespace(**task)
    fallback = {"status": "UNVERIFIED", "verified": False}
    try:
        contract = load_contract(task)
        if contract is None:
            return fallback
        fallback["contract_digest"] = digest(contract)
        if getattr(task, "status", "") not in {"VALIDATING", "READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE", "FAILED"}:
            return fallback
        if getattr(task, "validation_command_id", "") != FUNCTIONAL_COMMAND_ID:
            return fallback
        identity = getattr(task, "validation_output_digest", "")
        rows = [row for row in task.evidence_refs if row.get("category") == RESULT_CATEGORY
                and row.get("value") == identity and row.get("raw_json_digest") == identity]
        if not rows:
            return fallback
        row = rows[-1]
        result = json.loads(row["detail"])
        if (digest(result) != identity or result["task_id"] != task.id
                or result["contract_digest"] != digest(contract)
                or result["repository"] != task.repository or result["base_commit"] != contract["base_commit"]
                or result["execution_id"] != task.execution_id or row["status"] != result["status"]):
            return fallback
        checks = result["checks"]
        from .artifact_handoff import load_input_binding, _digest as artifact_digest
        consumed = load_input_binding(task)
        input_matches = consumed is None or result.get("artifact_input_digest") == artifact_digest(consumed)
        identities = [{key: item[key] for key in ("profile_id", "working_directory", "targets") if key in item}
                      for item in checks]
        consistent = (identities == contract["checks"]
                      and all(type(item["exit_code"]) is int and item["exit_code"] == 0
                              and item["timed_out"] is False and item["test_report"]["accepted"] is True
                              and digest(item["argv"]) == item["argv_digest"] for item in checks)
                      and _SHA40.fullmatch(result["head_before"]) is not None
                      and _SHA40.fullmatch(result["tree_before"]) is not None
                      and result["head_before"] == result["head_after"]
                      and result["tree_before"] == result["tree_after"])
        verified = (consistent and input_matches and result["passed"] is True and result["verified"] is True
                    and result["status"] == "VERIFIED" and task.executor_kind in {"opencode", "codex", "claude_code"}
                    and type(task.validation_exit_code) is int and task.validation_exit_code == 0)
        public_checks = []
        for index, item in enumerate(checks):
            check = {key: item[key] for key in ("profile_id", "working_directory", "exit_code", "timed_out",
                     "duration_ms", "output_digest", "output_bytes", "output_truncated", "test_report")}
            if include_check_targets and index < len(contract["checks"]) and identities[index] == contract["checks"][index]:
                # Scope comes from the approved, normalized contract, never from argv or output.
                targets = contract["checks"][index].get("targets")
                if targets is not None:
                    # An undisplayable scope is not an unscoped check: fail closed in the UI.
                    check["targets"] = targets if all(target.isprintable() for target in targets) else []
            public_checks.append(check)
        return {"status": "VERIFIED" if verified else ("FIXTURE_VERIFIED" if consistent
                and result["status"] == "FIXTURE_VERIFIED" else "FAILED"), "verified": verified,
                "contract_digest": digest(contract), "result_digest": identity,
                "run_id": result.get("run_id", ""), "lease_epoch": result.get("lease_epoch"),
                "base_commit": result["base_commit"], "head": result["head_after"],
                "tree": result["tree_after"], "checks": public_checks, "reason": result["reason"],
                **({"artifact_input": {"plan_task_id": consumed["producer"]["plan_task_id"],
                    "task_id": consumed["producer"]["task_id"], "execution_id": consumed["producer"]["execution_id"],
                    "commit": consumed["producer"]["commit"], "tree": consumed["producer"]["tree"],
                    "result_digest": consumed["producer"]["result_digest"], "binding_digest": artifact_digest(consumed)}}
                   if consumed is not None else {})}
    except (TaskStoreError, ValueError, KeyError, TypeError, AttributeError):
        return fallback


def accepted_checkpoint_proof(task: Any, run: Any) -> dict[str, Any]:
    """Re-observe an accepted result without rerunning accepted executor work."""
    from dataclasses import replace
    if (run.accepted_checkpoint != "POST_VALIDATION"
            or (task.status in {"READY_FOR_REVIEW", "READY_FOR_REVIEW_FIXTURE"}
                and (task.validation_command_id != run.validation_command_id
                     or task.validation_exit_code != run.validation_exit_code
                     or task.validation_output_digest != run.validation_output_digest))):
        return {"status": "UNVERIFIED", "verified": False, "passed": False,
                "reason": "functional_checkpoint_binding_mismatch"}
    candidate = replace(task, status="VALIDATING", validation_command_id=run.validation_command_id,
                        validation_exit_code=run.validation_exit_code,
                        validation_output_digest=run.validation_output_digest)
    proof = functional_evidence(candidate)
    if proof["status"] not in {"VERIFIED", "FIXTURE_VERIFIED"}:
        return {**proof, "passed": False, "reason": proof.get("reason") or "functional_checkpoint_evidence_invalid"}
    try:
        if (proof["run_id"] != run.run_id or type(proof["lease_epoch"]) is not int
                or proof["lease_epoch"] > run.lease_epoch or proof["lease_epoch"] < 1
                or run.execution_id != task.execution_id or proof["base_commit"] != run.repository_base_sha):
            raise TaskStoreError("functional_checkpoint_binding_mismatch")
        root = Path(run.worktree_path).resolve(strict=True)
        if resolve_repository_workspace(task.repository, source_dir=root).repo_dir != root:
            raise TaskStoreError("functional_worktree_root_required")
        if git_output(root, "rev-parse", "HEAD") != proof["head"]:
            raise TaskStoreError("functional_checkpoint_artifact_changed")
        _, tree, _, hygiene = _snapshot_workspace(root, proof["base_commit"])
        if tree != proof["tree"] or hygiene["exit_code"] != 0:
            raise TaskStoreError("functional_checkpoint_artifact_changed")
        return {**proof, "passed": True}
    except (TaskStoreError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return {**proof, "passed": False, "verified": False, "status": "UNVERIFIED",
                "reason": str(exc) if isinstance(exc, TaskStoreError) else "functional_checkpoint_observation_failed"}


def main(argv: Sequence[str] | None = None) -> int:
    """``prepare-node-modules <package dir>``: fill the npm check cache from a trusted checkout."""
    import argparse
    parser = argparse.ArgumentParser(prog="python -m reverse_agent.platform_v1.functional_validation")
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare-node-modules")
    prepare.add_argument("package_dir")
    prepare.add_argument("--cache", default=os.environ.get(NODE_MODULES_CACHE_ENV, ""))
    args = parser.parse_args(argv)
    if not args.cache:
        parser.error(f"--cache or {NODE_MODULES_CACHE_ENV} is required")
    print(prepare_node_modules(args.package_dir, args.cache))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
