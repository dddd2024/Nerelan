"""Bind a trusted source checkout or a registered project to a Goal repository.

The native desktop may register a local Git root with a fixed delivery check.
GitHub workspaces retain their origin checks. No discovery, checkout or execution.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import uuid
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit


_REPOSITORY_TOKEN = re.compile(r"^[A-Za-z0-9_.-]+$")
_GIT_OUTPUT_LIMIT = 4096
_GIT_TIMEOUT_SECONDS = 5.0
_REGISTRY_LOCK = threading.RLock()
PROJECT_CHECKS = {"python_pytest": "Python · pytest", "npm_test": "JavaScript · npm test",
                  "offline_html": "离线网页结构和脚本语法"}
_VALID_MODES = frozenset({"github", "local", "directory"})
# Environment variables that could redirect Git to another repository, index,
# object store, external diff program or injected configuration.
_SCRUBBED_GIT_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
    "GIT_EXTERNAL_DIFF", "GIT_DIFF_OPTS", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
    "GIT_EXEC_PATH", "GIT_PAGER", "GIT_EDITOR", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_ASKPASS",
    "GIT_TRACE", "GIT_TRACE2", "GIT_TRACE2_EVENT", "GIT_TRACE2_PERF",
)


class RepositoryWorkspaceError(RuntimeError):
    """Stable sanitized fail-closed repository/workspace classification."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class RepositoryWorkspaceBinding:
    """One proven local workspace bound to one Task/Goal repository identity."""

    repository: str
    repo_dir: Path
    mode: str = "github"


@dataclass(frozen=True, slots=True)
class ProjectWorkspaceEntry:
    """One explicitly registered project workspace managed by a single Host."""

    repository: str
    repo_dir: Path
    mode: str = "local"
    default_branch: str = ""
    validation_commands: tuple[tuple[str, ...], ...] = ()
    validation_profile: str = ""

    @property
    def validation_label(self) -> str:
        if self.validation_profile:
            return PROJECT_CHECKS[self.validation_profile]
        return "沿用主机检查" if self.validation_commands else "尚未选择检查，暂不能交付"

    def to_dict(self) -> dict[str, Any]:
        return {
            "repository": self.repository,
            "repo_dir": str(self.repo_dir),
            "mode": self.mode,
            "default_branch": self.default_branch,
            "validation_commands": [list(cmd) for cmd in self.validation_commands],
            **({"validation_profile": self.validation_profile} if self.validation_profile else {}),
        }


def _repository_identity(owner: str, repo: str) -> str:
    if not owner or not repo:
        raise ValueError("repository identity is incomplete")
    if not _REPOSITORY_TOKEN.fullmatch(owner) or not _REPOSITORY_TOKEN.fullmatch(repo):
        raise ValueError("repository identity contains unsupported characters")
    return f"{owner}/{repo}"


def normalize_repository_identity(value: str) -> str:
    """Validate an already-normalized Task/Goal ``owner/repo`` identity."""

    if not isinstance(value, str):
        raise ValueError("repository identity must be a string")
    normalized = value.strip()
    parts = normalized.split("/")
    if len(parts) != 2:
        raise ValueError("repository identity must use owner/repo form")
    return _repository_identity(parts[0], parts[1])


def normalize_github_origin(origin: str) -> str:
    """Normalize supported GitHub transport syntax to ``owner/repo``.

    This is syntax normalization only.  It performs no network lookup, redirect
    resolution, fuzzy matching, or historical repository-alias rewriting.
    """

    if not isinstance(origin, str):
        raise ValueError("origin must be a string")
    value = origin.strip()
    if not value or len(value) > _GIT_OUTPUT_LIMIT:
        raise ValueError("origin is missing or oversized")
    if any(char in value for char in ("\r", "\n", "\x00")):
        raise ValueError("origin contains unsupported control characters")

    path: str
    if value.startswith("git@github.com:"):
        path = value[len("git@github.com:") :]
        if not path:
            raise ValueError("origin path is missing")
    else:
        parsed = urlsplit(value)
        if parsed.scheme not in {"https", "ssh"}:
            raise ValueError("unsupported origin scheme")
        if (parsed.hostname or "").lower() != "github.com":
            raise ValueError("unsupported origin host")
        if parsed.query or parsed.fragment:
            raise ValueError("origin query/fragment is not supported")
        if parsed.scheme == "https" and (parsed.username or parsed.password):
            raise ValueError("credential-bearing origin is not supported")
        if parsed.scheme == "ssh" and parsed.username not in {None, "git"}:
            raise ValueError("unsupported SSH origin user")
        path = parsed.path.lstrip("/")

    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if len(parts) != 2:
        raise ValueError("origin must identify exactly one owner/repo")
    return _repository_identity(parts[0], parts[1])


def git_identity_environment() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _SCRUBBED_GIT_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["LC_ALL"] = "C"
    return env


def _run_git(repo_dir: Path, args: Sequence[str]) -> str:
    """Run one bounded read-only Git command and return bounded stdout."""

    try:
        completed = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=git_identity_environment(),
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RepositoryWorkspaceError("repository_workspace_invalid") from exc
    if completed.returncode != 0:
        raise RepositoryWorkspaceError("repository_workspace_invalid")
    stdout = completed.stdout.strip()
    if not stdout or len(stdout) > _GIT_OUTPUT_LIMIT:
        raise RepositoryWorkspaceError("repository_workspace_identity_unavailable")
    return stdout


def _git_common_dir(repo_dir: Path) -> Path:
    raw = _run_git(repo_dir, ("rev-parse", "--git-common-dir"))
    common = Path(raw)
    if not common.is_absolute():
        common = (repo_dir / common)
    try:
        return common.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise RepositoryWorkspaceError("repository_workspace_invalid") from exc


def _normalize_validation_commands(raw: Any) -> tuple[tuple[str, ...], ...]:
    if not raw:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise RepositoryWorkspaceError("invalid_project_validation_commands")
    out: list[tuple[str, ...]] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or not item or not all(
            isinstance(tok, str) and tok.strip() for tok in item
        ):
            raise RepositoryWorkspaceError("invalid_project_validation_commands")
        out.append(tuple(tok.strip() for tok in item))
    return tuple(out)


def load_project_workspaces(registry_path: str | Path) -> dict[str, ProjectWorkspaceEntry]:
    """Load explicitly registered project workspaces from a host-owned JSON file."""
    path = Path(registry_path)
    with _REGISTRY_LOCK:
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RepositoryWorkspaceError("project_registry_corrupt") from exc
    if not isinstance(raw, dict):
        raise RepositoryWorkspaceError("project_registry_corrupt")
    projects = raw.get("projects", raw)
    if not isinstance(projects, dict):
        raise RepositoryWorkspaceError("project_registry_corrupt")
    entries: dict[str, ProjectWorkspaceEntry] = {}
    for repo_key, item in projects.items():
        if not isinstance(item, dict):
            raise RepositoryWorkspaceError("project_registry_corrupt")
        try:
            repo_id = normalize_repository_identity(str(item.get("repository") or repo_key))
        except ValueError as exc:
            raise RepositoryWorkspaceError("project_registry_corrupt") from exc
        mode = str(item.get("mode") or "local").strip().lower()
        if mode not in _VALID_MODES:
            raise RepositoryWorkspaceError("project_registry_corrupt")
        raw_dir = str(item.get("repo_dir") or "").strip()
        if not raw_dir:
            raise RepositoryWorkspaceError("project_registry_corrupt")
        try:
            val_cmds = _normalize_validation_commands(item.get("validation_commands"))
        except RepositoryWorkspaceError as exc:
            raise RepositoryWorkspaceError("project_registry_corrupt") from exc
        profile = item.get("validation_profile", "")
        if not isinstance(profile, str) or (profile and (profile not in PROJECT_CHECKS or val_cmds or mode != "local")):
            raise RepositoryWorkspaceError("project_registry_corrupt")
        entries[repo_id] = ProjectWorkspaceEntry(
            validation_profile=profile,
            repository=repo_id,
            repo_dir=Path(raw_dir),
            mode=mode,
            default_branch=str(item.get("default_branch") or "").strip(),
            validation_commands=val_cmds,
        )
    return entries


def _write_project_workspaces(registry_path: Path, entries: Mapping[str, ProjectWorkspaceEntry]) -> None:
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "projects": {k: entries[k].to_dict() for k in sorted(entries)},
    }
    tmp = registry_path.parent / f".{registry_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, registry_path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def register_project_workspace(
    registry_path: str | Path,
    *,
    repository: str,
    repo_dir: str | Path,
    mode: str = "local",
    default_branch: str = "",
    validation_commands: Sequence[Sequence[str]] = (),
    create_only: bool = False,
) -> ProjectWorkspaceEntry:
    """Validate and explicitly register a project workspace (github or local mode)."""
    try:
        repo_id = normalize_repository_identity(repository)
    except ValueError as exc:
        raise RepositoryWorkspaceError("repository_workspace_mismatch") from exc
    norm_mode = str(mode or "local").strip().lower()
    if norm_mode not in _VALID_MODES:
        raise RepositoryWorkspaceError("invalid_project_workspace_mode")
    raw_dir = str(repo_dir or "").strip()
    if not raw_dir:
        raise RepositoryWorkspaceError("repository_workspace_invalid")
    try:
        candidate = Path(raw_dir).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise RepositoryWorkspaceError("repository_workspace_invalid") from exc
    if not candidate.is_dir():
        raise RepositoryWorkspaceError("repository_workspace_invalid")
    if norm_mode == "directory":
        root = candidate
    else:
        top_level = _run_git(candidate, ("rev-parse", "--show-toplevel"))
        root = Path(top_level).resolve(strict=True)
        if norm_mode == "github":
            _verify_github_binding(root, repo_id)
    branch = str(default_branch or "").strip()
    if not branch:
        if norm_mode == "directory":
            branch = "directory"
        else:
            try:
                branch = _run_git(root, ("rev-parse", "--abbrev-ref", "HEAD"))
            except RepositoryWorkspaceError:
                branch = "main"
    val_cmds = _normalize_validation_commands(validation_commands)
    entry = ProjectWorkspaceEntry(
        repository=repo_id,
        repo_dir=root,
        mode=norm_mode,
        default_branch=branch,
        validation_commands=val_cmds,
    )
    path = Path(registry_path)
    with _REGISTRY_LOCK:
        current = load_project_workspaces(path)
        existing = current.get(repo_id)
        if create_only and existing is not None:
            raise RepositoryWorkspaceError("project_already_registered")
        if existing is not None and existing.mode == "github" and norm_mode != "github":
            raise RepositoryWorkspaceError("project_workspace_mode_downgrade_refused")
        current[repo_id] = entry
        _write_project_workspaces(path, current)
    return entry


def desktop_repository_id(root: Path) -> str:
    # A display name alone cannot distinguish equal folder names or non-ASCII paths.
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", root.name).strip("-.")[:40] or "project"
    suffix = hashlib.sha256(os.path.normcase(str(root)).encode()).hexdigest()[:12]
    return f"local/{slug}-{suffix}"


def register_desktop_project(
    registry_path: Path, folder: str, profile: str,
) -> ProjectWorkspaceEntry:
    """Register an explicit native selection. Non-Git folders register as ``directory`` mode without writing ``.git``."""
    if profile and profile not in PROJECT_CHECKS:
        raise RepositoryWorkspaceError("project_validation_unavailable")
    try:
        if not folder or not Path(folder).is_absolute():
            raise RepositoryWorkspaceError("repository_workspace_invalid")
        root = Path(folder).resolve(strict=True)
        if not root.is_dir():
            raise RepositoryWorkspaceError("repository_workspace_invalid")
    except OSError as exc:
        raise RepositoryWorkspaceError("repository_workspace_invalid") from exc

    is_git = False
    try:
        toplevel = Path(_run_git(root, ("rev-parse", "--show-toplevel"))).resolve(strict=True)
    except RepositoryWorkspaceError:
        toplevel = None
    except OSError as exc:
        raise RepositoryWorkspaceError("repository_workspace_invalid") from exc
    if toplevel is not None:
        if toplevel != root:
            raise RepositoryWorkspaceError("repository_workspace_invalid")
        try:
            _run_git(root, ("rev-parse", "--verify", "HEAD^{commit}"))
            is_git = True
        except RepositoryWorkspaceError as exc:
            raise RepositoryWorkspaceError("local_project_head_required") from exc

    target_mode = "local" if is_git else "directory"
    target_profile = profile if is_git else ""
    identity = desktop_repository_id(root)
    with _REGISTRY_LOCK:
        projects = load_project_workspaces(registry_path)
        matches = [p for p in projects.values() if p.repo_dir.resolve() == root]
        if len(matches) > 1 or (matches and matches[0].mode not in {"local", "directory"}):
            raise RepositoryWorkspaceError("project_workspace_conflict")
        if matches:
            entry = matches[0]
            if is_git:
                branch = entry.default_branch if (entry.mode == "local" and entry.default_branch) else _run_git(root, ("rev-parse", "--abbrev-ref", "HEAD"))
                if entry.mode == "local" and (not target_profile or entry.validation_profile == target_profile):
                    if not entry.default_branch:
                        entry = replace(entry, default_branch=branch)
                    return entry
                if entry.validation_commands or (entry.validation_profile and entry.validation_profile != target_profile):
                    raise RepositoryWorkspaceError("project_workspace_conflict")
                identity = entry.repository
            else:
                if entry.mode == "directory":
                    return entry
                # Existing local Git entry with missing/unreadable HEAD: never silently downgrade it.
                raise RepositoryWorkspaceError("local_project_head_required")
        else:
            if identity in projects:
                raise RepositoryWorkspaceError("project_workspace_conflict")
            branch = _run_git(root, ("rev-parse", "--abbrev-ref", "HEAD")) if is_git else "directory"
        entry = ProjectWorkspaceEntry(identity, root, target_mode, branch, validation_profile=target_profile)
        projects[identity] = entry
        _write_project_workspaces(registry_path, projects)
        return entry


def unregister_project_workspace(
    registry_path: str | Path, repository: str, *, from_client: bool = False,
) -> bool:
    """Remove a registered project workspace by canonical repository identity."""
    try:
        repo_id = normalize_repository_identity(repository)
    except ValueError as exc:
        raise RepositoryWorkspaceError("repository_workspace_mismatch") from exc
    path = Path(registry_path)
    with _REGISTRY_LOCK:
        current = load_project_workspaces(path)
        if repo_id not in current:
            return False
        if from_client:
            existing = current[repo_id]
            if existing.mode == "github":
                raise RepositoryWorkspaceError("github_project_unregister_host_config_only")
            if existing.validation_commands or existing.validation_profile:
                raise RepositoryWorkspaceError("host_configured_project_unregister_forbidden")
        del current[repo_id]
        _write_project_workspaces(path, current)
    return True


def list_project_workspaces(registry_path: str | Path) -> tuple[ProjectWorkspaceEntry, ...]:
    entries = load_project_workspaces(registry_path)
    return tuple(entries[k] for k in sorted(entries))


def _lookup_registered_entry(
    expected: str,
    environment: Mapping[str, str],
) -> ProjectWorkspaceEntry | None:
    reg_raw = str(environment.get("REVERSE_AGENT_PROJECT_REGISTRY", "")).strip()
    if not reg_raw:
        return None
    entries = load_project_workspaces(reg_raw)
    return entries.get(expected)


def is_offline_app(repository: str) -> bool:
    if not repository.startswith("local/nerelan-app-"):
        return False
    entry = _lookup_registered_entry(repository, os.environ)
    return bool(entry and entry.mode == "local" and entry.validation_profile == "offline_html")


def resolve_repository_workspace(
    expected_repository: str,
    *,
    source_dir: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> RepositoryWorkspaceBinding:
    """Prove the configured SourceDir or registered ProjectWorkspace is the requested repository.

    Resolution order (fail-closed, never searches or falls back to CWD):
    1. Explicit ``source_dir``: if ``expected_repository`` is registered as ``mode="local"``
       in ``REVERSE_AGENT_PROJECT_REGISTRY`` and ``source_dir`` shares its exact Git common dir
       (main repo or linked worktree), returns a ``local`` binding; otherwise verifies GitHub origin.
    2. Registered entry in ``REVERSE_AGENT_PROJECT_REGISTRY`` for ``expected_repository``:
       supports multiple independent projects (both ``github`` and ``local`` modes) on one Host.
    3. Legacy single-repo ``REVERSE_AGENT_REPO_DIR`` with GitHub origin verification.
    """
    environment = os.environ if environ is None else environ
    try:
        expected = normalize_repository_identity(expected_repository)
    except ValueError as exc:
        raise RepositoryWorkspaceError("repository_workspace_mismatch") from exc

    registered = _lookup_registered_entry(expected, environment)
    if registered is not None and registered.mode in {"local", "directory"}:
        legacy_raw = str(environment.get("REVERSE_AGENT_REPO_DIR", "")).strip()
        if legacy_raw:
            try:
                legacy_root = Path(_run_git(Path(legacy_raw).expanduser().resolve(strict=True), ("rev-parse", "--show-toplevel"))).resolve(strict=True)
                legacy_origin = _run_git(legacy_root, ("config", "--get", "remote.origin.url"))
                if normalize_github_origin(legacy_origin) == expected:
                    raise RepositoryWorkspaceError("project_workspace_mode_downgrade_refused")
            except RepositoryWorkspaceError as exc:
                if exc.code == "project_workspace_mode_downgrade_refused":
                    raise
            except (OSError, RuntimeError, ValueError):
                pass

    if source_dir is not None:
        raw_path = str(source_dir).strip()
        if not raw_path:
            raise RepositoryWorkspaceError("repository_workspace_unconfigured")
        try:
            candidate = Path(raw_path).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise RepositoryWorkspaceError("repository_workspace_invalid") from exc
        if not candidate.is_dir():
            raise RepositoryWorkspaceError("repository_workspace_invalid")
        if registered is not None and registered.mode == "directory":
            try:
                reg_root = registered.repo_dir.expanduser().resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise RepositoryWorkspaceError("repository_workspace_invalid") from exc
            if candidate == reg_root:
                return RepositoryWorkspaceBinding(repository=expected, repo_dir=reg_root, mode="directory")
            raise RepositoryWorkspaceError("repository_workspace_mismatch")
        top_level = _run_git(candidate, ("rev-parse", "--show-toplevel"))
        root = Path(top_level).resolve(strict=True)
        if registered is not None and registered.mode in {"local", "directory"}:
            reg_root = registered.repo_dir.resolve(strict=True)
            if _git_common_dir(root) == _git_common_dir(reg_root):
                return RepositoryWorkspaceBinding(repository=expected, repo_dir=root, mode="local")
            raise RepositoryWorkspaceError("repository_workspace_mismatch")
        return _verify_github_binding(root, expected)

    if registered is not None:
        try:
            candidate = registered.repo_dir.expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise RepositoryWorkspaceError("repository_workspace_invalid") from exc
        if not candidate.is_dir():
            raise RepositoryWorkspaceError("repository_workspace_invalid")
        if registered.mode == "directory":
            return RepositoryWorkspaceBinding(repository=expected, repo_dir=candidate, mode="directory")
        top_level = _run_git(candidate, ("rev-parse", "--show-toplevel"))
        root = Path(top_level).resolve(strict=True)
        if registered.mode == "local":
            return RepositoryWorkspaceBinding(repository=expected, repo_dir=root, mode="local")
        return _verify_github_binding(root, expected)

    configured = str(environment.get("REVERSE_AGENT_REPO_DIR", "")).strip()
    if not configured:
        raise RepositoryWorkspaceError("repository_workspace_unconfigured")
    try:
        candidate = Path(configured).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise RepositoryWorkspaceError("repository_workspace_invalid") from exc
    if not candidate.is_dir():
        raise RepositoryWorkspaceError("repository_workspace_invalid")
    top_level = _run_git(candidate, ("rev-parse", "--show-toplevel"))
    root = Path(top_level).resolve(strict=True)
    return _verify_github_binding(root, expected)


def opencode_repository_directory(repository: str) -> str:
    """Keep OpenCode's legacy source when the registry is disabled."""
    if os.environ.get("REVERSE_AGENT_PROJECT_REGISTRY", "").strip():
        return str(resolve_repository_workspace(repository).repo_dir)
    return os.environ.get("REVERSE_AGENT_REPO_DIR", "")


def _verify_github_binding(root: Path, expected: str) -> RepositoryWorkspaceBinding:
    try:
        origin = _run_git(root, ("config", "--get", "remote.origin.url"))
        discovered = normalize_github_origin(origin)
    except RepositoryWorkspaceError as exc:
        if exc.code == "repository_workspace_invalid":
            raise RepositoryWorkspaceError(
                "repository_workspace_identity_unavailable"
            ) from exc
        raise
    except ValueError as exc:
        raise RepositoryWorkspaceError(
            "repository_workspace_identity_unavailable"
        ) from exc

    if discovered != expected:
        raise RepositoryWorkspaceError("repository_workspace_mismatch")

    return RepositoryWorkspaceBinding(repository=discovered, repo_dir=root, mode="github")
