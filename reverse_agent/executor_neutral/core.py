from __future__ import annotations

from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
import hashlib, json, os, re, subprocess, tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence


REQUIRED_CHECK_TIMEOUT_SECONDS = 60
_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _plain(value: Any) -> Any:
    if is_dataclass(value):
        return _plain(asdict(value))
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"unsupported canonical JSON type: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    return json.dumps(_plain(value), ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)


def sha256_digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _text(payload: Mapping[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"missing_or_invalid:{name}")
    return value.strip()


def _string_tuple(payload: Mapping[str, Any], name: str) -> tuple[str, ...]:
    value = payload.get(name)
    if not isinstance(value, list) or not value:
        raise ValueError(f"missing_or_invalid:{name}")
    result = tuple(item.strip() for item in value if isinstance(item, str) and item.strip())
    if len(result) != len(value) or len(set(result)) != len(result):
        raise ValueError(f"missing_or_invalid:{name}")
    return result


def _normalize_allowed_path(pattern: str) -> str:
    if not isinstance(pattern, str) or not pattern or pattern != pattern.strip():
        raise ValueError(f"invalid_allowed_path:{pattern}")
    normalized = pattern.replace("\\", "/")
    if (
        normalized.startswith("/")
        or re.match(r"^[A-Za-z]:/", normalized)
        or normalized.endswith("/")
        or "//" in normalized
    ):
        raise ValueError(f"invalid_allowed_path:{pattern}")
    components = normalized.split("/")
    if any(component in {"", ".", ".."} for component in components):
        raise ValueError(f"invalid_allowed_path:{pattern}")
    recursive = normalized.endswith("/**")
    prefix_components = components[:-1] if recursive else components
    if not prefix_components or any(any(char in item for char in "*?[]") for item in prefix_components):
        raise ValueError(f"invalid_allowed_path:{pattern}")
    if not recursive and any(char in normalized for char in "*?[]"):
        raise ValueError(f"invalid_allowed_path:{pattern}")
    return normalized


@dataclass(frozen=True)
class TaskContract:
    schema_version: str
    task_id: str
    objective: str
    repository_identity: str
    base_commit: str
    allowed_paths: tuple[str, ...]
    required_checks: tuple[str, ...]
    executor_hint: str

    def __post_init__(self) -> None:
        for name in ("schema_version", "task_id", "objective", "repository_identity", "executor_hint"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"missing_or_invalid:{name}")
        base_commit = self.base_commit.lower()
        if not _SHA40.fullmatch(base_commit):
            raise ValueError("missing_or_invalid:base_commit")
        normalized_paths = tuple(_normalize_allowed_path(item) for item in self.allowed_paths)
        checks = tuple(self.required_checks)
        if not normalized_paths or len(set(normalized_paths)) != len(normalized_paths):
            raise ValueError("missing_or_invalid:allowed_paths")
        if not checks or len(set(checks)) != len(checks) or any(
            not isinstance(command, str) or not command.strip() for command in checks
        ):
            raise ValueError("missing_or_invalid:required_checks")
        object.__setattr__(self, "base_commit", base_commit)
        object.__setattr__(self, "allowed_paths", normalized_paths)
        object.__setattr__(self, "required_checks", checks)

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "TaskContract":
        if not isinstance(payload, Mapping):
            raise ValueError("contract_must_be_mapping")
        return cls(
            schema_version=_text(payload, "schema_version"),
            task_id=_text(payload, "task_id"),
            objective=_text(payload, "objective"),
            repository_identity=_text(payload, "repository_identity"),
            base_commit=_text(payload, "base_commit"),
            allowed_paths=_string_tuple(payload, "allowed_paths"),
            required_checks=_string_tuple(payload, "required_checks"),
            executor_hint=_text(payload, "executor_hint"),
        )

    def to_dict(self) -> dict[str, Any]:
        return _plain(asdict(self))

    @property
    def digest(self) -> str:
        return sha256_digest(self)


@dataclass(frozen=True)
class ExecutionEvidence:
    schema_version: str
    task_id: str
    executor: str
    contract_digest: str
    base_commit: str
    base_tree: str
    observed_tree: str
    changed_paths: tuple[str, ...]
    git_diff_check: Mapping[str, Any]
    required_check_results: tuple[Mapping[str, Any], ...]
    agent_completion_claim: bool
    started_at: str
    completed_at: str

    def to_dict(self) -> dict[str, Any]:
        return _plain(asdict(self))

    @property
    def digest(self) -> str:
        return sha256_digest(self)


@dataclass(frozen=True)
class AcceptanceResult:
    schema_version: str
    task_id: str
    accepted: bool
    scope_result: str
    required_check_results: tuple[Mapping[str, Any], ...]
    blocking_reasons: tuple[str, ...]
    contract_digest: str
    base_tree: str
    observed_tree: str
    evidence_digest: str

    def to_dict(self) -> dict[str, Any]:
        return _plain(asdict(self))


@dataclass(frozen=True)
class CapabilityObservation:
    task_class: str
    executor: str
    success: bool
    attempts: int
    elapsed_time: float
    failure_class: str | None

    def to_dict(self) -> dict[str, Any]:
        return _plain(asdict(self))


def export_task_bundle(contract: TaskContract, output_dir: Path | str) -> tuple[Path, Path]:
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    json_path = directory / "task_contract.json"
    markdown_path = directory / "task.md"
    json_path.write_text(canonical_json(contract) + "\n", encoding="utf-8")
    markdown = "\n".join(
        [
            f"# Task {contract.task_id}",
            "",
            contract.objective,
            "",
            f"- Repository routing identity (descriptive): `{contract.repository_identity}`",
            f"- Base commit (authoritative content identity): `{contract.base_commit}`",
            f"- Executor hint: `{contract.executor_hint}`",
            f"- Contract SHA-256: `{contract.digest}`",
            "",
            "The trusted collector derives authoritative base and observed tree IDs.",
            "",
            "## Allowed paths",
            "",
            *(f"- `{path}`" for path in contract.allowed_paths),
            "",
            "## Required checks",
            "",
            *(f"- `{command}`" for command in contract.required_checks),
            "",
            f"Each trusted contract check has a fixed {REQUIRED_CHECK_TIMEOUT_SECONDS}-second timeout.",
            "Only modify allowed paths. A completion claim is not acceptance.",
            "",
        ]
    )
    markdown_path.write_text(markdown, encoding="utf-8")
    return json_path, markdown_path


def _run(
    command: Sequence[str] | str,
    *,
    cwd: Path,
    shell: bool = False,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        shell=shell,
        env=dict(env) if env is not None else None,
        timeout=timeout,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _command_result(
    command: Sequence[str] | str,
    result: subprocess.CompletedProcess[str],
    *,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    rendered = command if isinstance(command, str) else " ".join(command)
    payload: dict[str, Any] = {
        "command": rendered,
        "exit_code": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }
    if timeout_seconds is not None:
        payload.update(timed_out=False, timeout_seconds=timeout_seconds)
    return payload


def _captured_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value


def _run_required_check(command: str, repo: Path) -> dict[str, Any]:
    try:
        result = _run(
            command,
            cwd=repo,
            shell=True,
            timeout=REQUIRED_CHECK_TIMEOUT_SECONDS,
        )
        return _command_result(
            command,
            result,
            timeout_seconds=REQUIRED_CHECK_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "command": command,
            "exit_code": None,
            "stdout": _captured_text(exc.stdout),
            "stderr": _captured_text(exc.stderr),
            "timed_out": True,
            "timeout_seconds": REQUIRED_CHECK_TIMEOUT_SECONDS,
        }


def _git(
    repo: Path,
    *args: str,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    result = _run(("git", *args), cwd=repo, env=env)
    if result.returncode != 0:
        raise ValueError(f"git_command_failed:{' '.join(args)}:{result.stderr.strip()}")
    return result


def _real_index_state(repo: Path) -> tuple[Path, bytes | None]:
    raw = _git(repo, "rev-parse", "--git-path", "index").stdout.strip()
    path = Path(raw)
    resolved = (path if path.is_absolute() else repo / path).resolve()
    return resolved, resolved.read_bytes() if resolved.exists() else None


def _changed_paths(name_status_z: str) -> tuple[str, ...]:
    tokens = name_status_z.split("\0")
    if tokens and tokens[-1] == "":
        tokens.pop()
    if len(tokens) % 2:
        raise ValueError("invalid_name_status_evidence")
    paths: list[str] = []
    for index in range(0, len(tokens), 2):
        status, path = tokens[index], tokens[index + 1]
        if not status or not path:
            raise ValueError("invalid_name_status_evidence")
        paths.append(path.replace("\\", "/"))
    return tuple(dict.fromkeys(paths))


_RUNTIME_DB_SUFFIXES = (".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".db", ".db-wal", ".db-shm")


class SnapshotIndirectionError(ValueError):
    """Pre-read traversal/indirection refusal carrying the offending entries."""

    def __init__(self, violations: Sequence[Mapping[str, str]]) -> None:
        self.violations = list(violations)
        super().__init__(f"snapshot_indirection_detected:{self.violations}")


def _runtime_artifact_rule(path: str) -> str:
    value = path.replace("\\", "/")
    lowered = value.lower()
    if lowered.startswith("~/appdata/local/nerelan/"):
        return "runtime_artifact"
    if re.search(r"(^|/)(platform-v1|\.platform_v1_runtime)(/|$)", lowered) and lowered.endswith(_RUNTIME_DB_SUFFIXES):
        return "runtime_artifact"
    return ""


def artifact_path_rule(path: str) -> str:
    value = path.replace("\\", "/")
    parts = value.split("/")
    if (value.startswith("/") or ":" in value or any(p in {"", ".", ".."} for p in parts)):
        return "path_escape"
    runtime = _runtime_artifact_rule(value)
    if runtime:
        return runtime
    if any(p.lower() in {"node_modules", "site-packages", "dist-packages", ".venv", "venv", "__pycache__"}
           or p.lower().endswith((".egg-info", ".dist-info")) for p in parts):
        return "package_payload"
    return ""


def _is_reparse_point(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        raise
    try:
        st = path.lstat()
    except OSError:
        raise
    if st.st_mode & 0o170000 == 0o120000:
        return True
    try:
        import stat as _stat
        if hasattr(st, "st_file_attributes"):
            if st.st_file_attributes & _stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return True
    except Exception:
        pass
    return False


def _relative_path(repo_resolved: Path, candidate: Path) -> str:
    try:
        relative = candidate.relative_to(repo_resolved)
    except ValueError:
        return candidate.as_posix()
    return relative.as_posix()


# Per-execution native TMP scratch at the worktree top (codex_executor._task_temp_env).
_NATIVE_SCRATCH = re.compile(r"\.nt(?:-[0-9a-f]{12})?")
# codex_executor writes the file in text mode: "*\r\n" on Windows. Git reads both as "ignore all".
_SCRATCH_IGNORES = (b"*\n", b"*\r\n")


def _ignored_native_scratch(candidate: Path) -> bool:
    """True only for a plain top-level scratch directory whose own ignore file hides all of it.

    Such a directory can never contribute to the snapshot (``git add -A`` skips
    everything below an ignored directory, and nested ignore files there are not
    read), so its contents are not product evidence. Tests run by the executor may
    leave sub-directories the host cannot read (owner-only temp directories made
    by another sandbox user); they must not fail the artifact (#1468). Anything
    else, including a linked or substituted scratch, is scanned as before.
    """
    import stat as _stat
    if not _NATIVE_SCRATCH.fullmatch(candidate.name):
        return False
    try:
        info = candidate.lstat()
        if (not _stat.S_ISDIR(info.st_mode) or _stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & _stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return False
        ignore = candidate / ".gitignore"
        ignore_info = ignore.lstat()
        if (not _stat.S_ISREG(ignore_info.st_mode)
                or getattr(ignore_info, "st_file_attributes", 0) & _stat.FILE_ATTRIBUTE_REPARSE_POINT
                or ignore_info.st_size > max(map(len, _SCRATCH_IGNORES))):
            return False
        if ignore.read_bytes() not in _SCRATCH_IGNORES:
            return False
        again = candidate.lstat()  # not swapped for a link while reading
        if (again.st_dev, again.st_ino, again.st_mode) != (info.st_dev, info.st_ino, info.st_mode):
            return False
        # An ignore rule does not hide tracked files: `git add -A` would still stage them.
        tracked = subprocess.run(["git", "ls-files", "-z", "--", candidate.name], cwd=candidate.parent,
                                 capture_output=True, timeout=30, check=False)
        return tracked.returncode == 0 and not tracked.stdout
    except (OSError, subprocess.SubprocessError):
        return False


def _scan_workspace_indirections(repo: Path) -> list[dict[str, str]]:
    violations: list[dict[str, str]] = []
    repo_resolved = repo.resolve()

    def onerror(exc: OSError) -> None:
        target = getattr(exc, "filename", None)
        path = Path(target) if target else repo
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        violations.append({"path": _relative_path(repo_resolved, resolved), "rule": "access_error"})

    for dirpath, dirnames, filenames in os.walk(repo, followlinks=False, onerror=onerror):
        current_dir = Path(dirpath)
        try:
            if _is_reparse_point(current_dir):
                violations.append({"path": _relative_path(repo_resolved, current_dir), "rule": "reparse_point"})
                dirnames[:] = []
                continue
            resolved_dir = current_dir.resolve()
            try:
                resolved_dir.relative_to(repo_resolved)
            except ValueError:
                violations.append({"path": _relative_path(repo_resolved, current_dir), "rule": "path_containment"})
                dirnames[:] = []
                continue
        except PermissionError:
            violations.append({"path": _relative_path(repo_resolved, current_dir), "rule": "access_error"})
            dirnames[:] = []
            continue
        except OSError:
            violations.append({"path": _relative_path(repo_resolved, current_dir), "rule": "walk_error"})
            dirnames[:] = []
            continue
        kept = []
        at_top = current_dir == repo
        for name in list(dirnames):
            candidate = current_dir / name
            if at_top and _ignored_native_scratch(candidate):
                continue
            try:
                if _is_reparse_point(candidate):
                    violations.append({"path": _relative_path(repo_resolved, candidate), "rule": "reparse_point"})
                    continue
                resolved_c = candidate.resolve()
                try:
                    resolved_c.relative_to(repo_resolved)
                except ValueError:
                    violations.append({"path": _relative_path(repo_resolved, candidate), "rule": "path_containment"})
                    continue
                kept.append(name)
            except PermissionError:
                violations.append({"path": _relative_path(repo_resolved, candidate), "rule": "access_error"})
            except OSError:
                violations.append({"path": _relative_path(repo_resolved, candidate), "rule": "walk_error"})
        dirnames[:] = kept
        for name in filenames:
            fpath = current_dir / name
            relative = _relative_path(repo_resolved, fpath)
            runtime_rule = _runtime_artifact_rule(relative)
            if runtime_rule:
                violations.append({"path": relative, "rule": runtime_rule})
                continue
            try:
                if _is_reparse_point(fpath):
                    violations.append({"path": relative, "rule": "reparse_point"})
                    continue
                resolved_f = fpath.resolve()
                try:
                    resolved_f.relative_to(repo_resolved)
                except ValueError:
                    violations.append({"path": relative, "rule": "path_containment"})
                    continue
            except PermissionError:
                violations.append({"path": relative, "rule": "access_error"})
            except OSError:
                violations.append({"path": relative, "rule": "walk_error"})
    return violations


def _inspect_native_header(repo: Path, oid: str) -> str:
    proc = subprocess.Popen(["git", "cat-file", "blob", oid], cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        header = proc.stdout.read(4)
    finally:
        proc.stdout.close()
        proc.wait(timeout=60)
    if header[:2] != b"MZ":
        if header == b"\x7fELF" or header in {
                b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf",
                b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"}:
            return "native_executable"
        return ""
    proc = subprocess.Popen(["git", "cat-file", "blob", oid], cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        pe_block = proc.stdout.read(0x2080)
    finally:
        proc.stdout.close()
        proc.wait(timeout=60)
    if len(pe_block) < 0x40:
        return ""
    import struct as _struct
    try:
        e_lfanew = _struct.unpack_from("<I", pe_block, 0x3C)[0]
    except _struct.error:
        return ""
    if e_lfanew >= 0x40 and e_lfanew + 4 <= len(pe_block) and pe_block[e_lfanew:e_lfanew + 4] == b"PE\x00\x00":
        return "native_executable"
    return ""


def artifact_tree_diagnostics(repo: Path, base: str, tree: str) -> list[dict[str, str]]:
    changed = set(_changed_paths(_git(repo, "diff", "--name-status", "-z", "--no-renames", base, tree, "--").stdout))
    diagnostics: list[dict[str, str]] = []
    entries = _git(repo, "ls-tree", "-rz", tree).stdout.split("\0")
    for entry in entries:
        if not entry:
            continue
        metadata, path = entry.split("\t", 1)
        if path.replace("\\", "/") not in changed:
            continue
        mode, kind, oid = metadata.split()
        rule = artifact_path_rule(path)
        if mode == "120000":
            rule = "symlink"
        elif kind != "blob":
            rule = "nonregular_artifact"
        elif not rule:
            rule = _inspect_native_header(repo, oid)
        if rule:
            diagnostics.append({"path": path, "rule": rule})
    return diagnostics


def safe_recovery_tree(repo: Path, base: str, tree: str) -> str:
    rejected = artifact_tree_diagnostics(repo, base, tree)
    if not rejected:
        return tree
    with tempfile.TemporaryDirectory(prefix="reverse-agent-recovery-") as directory:
        env = os.environ.copy()
        env["GIT_INDEX_FILE"] = str(Path(directory) / "index")
        _git(repo, "read-tree", tree, env=env)
        for item in rejected:
            _git(repo, "--literal-pathspecs", "restore", "--source", base, "--staged", "--", item["path"], env=env)
        return _git(repo, "write-tree", env=env).stdout.strip()


def _git_bytes(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    """Run Git without text decoding: blobs and names must not be re-encoded."""
    return subprocess.run(
        ("git", *args), cwd=repo, stdin=subprocess.DEVNULL, capture_output=True, check=False
    )


def normalize_crlf_to_lf(repo: Path, base_commit: str) -> tuple[str, ...]:
    """Restore LF-only line endings in tracked files that were LF-only at ``base_commit``.

    On Windows a native agent that writes a file through PowerShell text
    cmdlets turns every ``\n`` into ``\r\n``, so an LF file shows its whole
    content as changed.  Only files that Git reports as modified relative to
    the base commit and whose base blob was LF-only text are rewritten;
    files that were CRLF at base, new files, deletions and binary files are
    left untouched.  All CRLF pairs in a selected file are converted, so a
    file with mixed line endings becomes wholly LF.

    The comparison uses blob bytes from Git, never the user's or the
    repository's git configuration (``core.autocrlf`` and attributes are
    irrelevant).  ``base_commit`` must be the exact 40-hex commit id; any
    other value yields no paths because there is no trustworthy base to
    compare against.  Returns the normalized repo-relative paths in the
    order Git reports them, which is deterministic for a given base.
    """
    requested = base_commit.strip().lower() if isinstance(base_commit, str) else ""
    if not _SHA40.fullmatch(requested):
        # Without an exact base commit there is no rule to apply; never guess.
        return ()
    root = Path(repo).resolve()
    base = _git(root, "rev-parse", f"{requested}^{{commit}}").stdout.strip().lower()
    if not _SHA40.fullmatch(base):
        raise ValueError("invalid_base_identity")
    listing = _git_bytes(
        root, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=M", base, "--"
    )
    if listing.returncode != 0:
        detail = listing.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"crlf_scan_failed:{detail}")
    normalized: list[str] = []
    for raw in listing.stdout.split(b"\x00"):
        if not raw:
            continue
        try:
            path = raw.decode("utf-8")
        except UnicodeDecodeError:
            # A name that is not UTF-8 cannot be matched to a worktree file
            # reliably; leave it exactly as the agent wrote it.
            continue
        parts = path.split("/")
        if path.startswith("/") or not parts or ":" in parts[0] or any(
            part in {"", ".", ".."} for part in parts
        ):
            continue
        candidate = root / path
        try:
            if _is_reparse_point(candidate) or not candidate.is_file():
                continue
            current = candidate.read_bytes()
        except OSError as exc:
            raise ValueError(f"crlf_scan_unreadable:{path}:{exc}") from None
        if b"\x00" in current or b"\r\n" not in current:
            continue
        original = _git_bytes(root, "cat-file", "blob", f"{base}:{path}")
        if original.returncode != 0:
            continue
        if b"\x00" in original.stdout or b"\r\n" in original.stdout:
            continue
        restored = current.replace(b"\r\n", b"\n")
        if restored == current:
            continue
        try:
            candidate.write_bytes(restored)
        except OSError as exc:
            raise ValueError(f"crlf_write_failed:{path}:{exc}") from None
        normalized.append(path)
    return tuple(normalized)


def _snapshot_workspace(
    repo: Path,
    base_commit: str,
) -> tuple[str, str, tuple[str, ...], dict[str, Any]]:
    base_tree = _git(repo, "rev-parse", f"{base_commit}^{{tree}}").stdout.strip().lower()
    indirection_violations = _scan_workspace_indirections(repo)
    if indirection_violations:
        raise SnapshotIndirectionError(indirection_violations)
    real_index_before, real_bytes_before = _real_index_state(repo)
    temp_dir = Path(tempfile.mkdtemp(prefix="reverse-agent-index-")).resolve()
    temp_index = temp_dir / "index"
    if temp_index.resolve() == real_index_before:
        raise ValueError("temporary_index_matches_real_index")
    alternate_env = os.environ.copy()
    alternate_env["GIT_INDEX_FILE"] = str(temp_index)
    observed_tree = ""
    changed_paths: tuple[str, ...] = ()
    diff_result: dict[str, Any] = {}
    try:
        _git(repo, "read-tree", base_commit, env=alternate_env)
        _git(repo, "add", "-A", "--", ".", env=alternate_env)
        observed_tree = _git(repo, "write-tree", env=alternate_env).stdout.strip().lower()
        name_status = _git(
            repo,
            "diff",
            "--name-status",
            "-z",
            "--no-renames",
            base_tree,
            observed_tree,
            "--",
        )
        changed_paths = _changed_paths(name_status.stdout)
        # A CRLF file's line terminator is not trailing whitespace: without
        # cr-at-eol every added line of such a file failed hygiene, and an agent
        # once deleted its own feature to get past it (#1504, 2026-11-26).
        diff_command = ("git", "-c", "core.whitespace=cr-at-eol", "diff", "--check",
                        base_tree, observed_tree, "--")
        diff_result = _command_result(diff_command, _run(diff_command, cwd=repo))
        violations = artifact_tree_diagnostics(repo, base_tree, observed_tree)
        whitespace = []
        for line in diff_result.get("stdout", "").splitlines():
            match = re.match(r"^(.+):(\d+): (?:trailing whitespace|new blank line at EOF|space before tab)", line)
            if match:
                whitespace.append({"path": match[1], "rule": "whitespace", "line": match[2]})
        diff_result["diagnostics"] = (violations + whitespace)[:20]
        diff_result["diagnostics_truncated"] = len(violations) + len(whitespace) > 20
        diff_result["artifact_violations"] = violations
        if violations:
            diff_result["exit_code"] = 1
    finally:
        real_index_after, real_bytes_after = _real_index_state(repo)
        index_unchanged = (
            real_index_after == real_index_before
            and real_bytes_after == real_bytes_before
        )
        for owned_path in (temp_index, temp_dir / "index.lock"):
            if owned_path.exists():
                owned_path.unlink()
        temp_dir.rmdir()
        if not index_unchanged:
            raise ValueError("real_index_mutated_during_snapshot")
    if not _SHA40.fullmatch(base_tree) or not _SHA40.fullmatch(observed_tree):
        raise ValueError("invalid_tree_identity")
    return base_tree, observed_tree, changed_paths, diff_result


def collect_execution_evidence(
    contract: TaskContract,
    repository: Path | str,
    *,
    executor: str,
    agent_completion_claim: bool,
    started_at: str | None = None,
    completed_at: str | None = None,
) -> ExecutionEvidence:
    supplied = Path(repository).resolve()
    if not supplied.is_dir():
        raise ValueError("repository_not_found")
    root_result = _git(supplied, "rev-parse", "--show-toplevel")
    repo = Path(root_result.stdout.strip()).resolve()
    actual_base = _git(repo, "rev-parse", f"{contract.base_commit}^{{commit}}").stdout.strip().lower()
    if actual_base != contract.base_commit:
        raise ValueError("base_commit_mismatch")
    check_results = tuple(_run_required_check(command, repo) for command in contract.required_checks)
    base_tree, observed_tree, changed_paths, diff_result = _snapshot_workspace(repo, actual_base)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    return ExecutionEvidence(
        schema_version=contract.schema_version,
        task_id=contract.task_id,
        executor=executor.strip() or "unknown",
        contract_digest=contract.digest,
        base_commit=actual_base,
        base_tree=base_tree,
        observed_tree=observed_tree,
        changed_paths=changed_paths,
        git_diff_check=diff_result,
        required_check_results=check_results,
        agent_completion_claim=bool(agent_completion_claim),
        started_at=started_at or now,
        completed_at=completed_at or now,
    )


def _path_allowed(path: str, patterns: tuple[str, ...]) -> bool:
    normalized = path.replace("\\", "/")
    for pattern in patterns:
        if pattern.endswith("/**"):
            if normalized.startswith(pattern[:-3] + "/"):
                return True
        elif normalized == pattern:
            return True
    return False


def _check_result_malformed(result: Mapping[str, Any]) -> bool:
    return (
        not all(isinstance(result.get(name), str) for name in ("command", "stdout", "stderr"))
        or not isinstance(result.get("timed_out"), bool)
        or result.get("timeout_seconds") != REQUIRED_CHECK_TIMEOUT_SECONDS
        or (result.get("exit_code") is not None and not isinstance(result.get("exit_code"), int))
    )


def accept_execution(contract: TaskContract, evidence: ExecutionEvidence) -> AcceptanceResult:
    reasons: list[str] = []
    if evidence.schema_version != contract.schema_version:
        reasons.append("schema_version_mismatch")
    if evidence.task_id != contract.task_id:
        reasons.append("task_id_mismatch")
    if not _SHA40.fullmatch(evidence.base_commit):
        reasons.append("base_commit_malformed")
    elif evidence.base_commit != contract.base_commit:
        reasons.append("base_commit_mismatch")
    if not _SHA40.fullmatch(evidence.base_tree):
        reasons.append("base_tree_malformed")
    if not _SHA40.fullmatch(evidence.observed_tree):
        reasons.append("observed_tree_malformed")
    if not _SHA256.fullmatch(evidence.contract_digest):
        reasons.append("contract_digest_malformed")
    elif evidence.contract_digest != contract.digest:
        reasons.append("contract_digest_mismatch")
    evidence_digest = evidence.digest
    if not _SHA256.fullmatch(evidence_digest):
        reasons.append("evidence_digest_malformed")
    outside = tuple(path for path in evidence.changed_paths if not _path_allowed(path, contract.allowed_paths))
    reasons.extend(f"changed_path_outside_allowed_scope:{path}" for path in outside)
    diff_check = evidence.git_diff_check
    if (
        not isinstance(diff_check, Mapping)
        or not isinstance(diff_check.get("command"), str)
        or not isinstance(diff_check.get("stdout"), str)
        or not isinstance(diff_check.get("stderr"), str)
        or not isinstance(diff_check.get("exit_code"), int)
    ):
        reasons.append("git_diff_check_malformed")
    elif diff_check.get("exit_code") != 0:
        reasons.append("git_diff_check_failed")
    commands = tuple(
        result.get("command") if isinstance(result, Mapping) else None
        for result in evidence.required_check_results
    )
    if commands != contract.required_checks:
        reasons.append("required_check_evidence_mismatch")
    for result in evidence.required_check_results:
        if not isinstance(result, Mapping) or _check_result_malformed(result):
            reasons.append("required_check_result_malformed")
            continue
        if result.get("timed_out"):
            reasons.append(f"required_check_timeout:{result.get('command')}")
        elif result.get("exit_code") != 0:
            reasons.append(f"required_check_failed:{result.get('command')}")
    accepted = not reasons
    summaries = tuple(
        {
            "command": result.get("command") if isinstance(result, Mapping) else None,
            "exit_code": result.get("exit_code") if isinstance(result, Mapping) else None,
            "timed_out": result.get("timed_out") if isinstance(result, Mapping) else None,
            "timeout_seconds": result.get("timeout_seconds") if isinstance(result, Mapping) else None,
            "passed": (
                isinstance(result, Mapping)
                and result.get("timed_out") is False
                and result.get("exit_code") == 0
            ),
        }
        for result in evidence.required_check_results
    )
    return AcceptanceResult(
        schema_version=contract.schema_version,
        task_id=contract.task_id,
        accepted=accepted,
        scope_result="PASS" if not outside else "FAIL",
        required_check_results=summaries,
        blocking_reasons=tuple(dict.fromkeys(reasons)),
        contract_digest=evidence.contract_digest,
        base_tree=evidence.base_tree,
        observed_tree=evidence.observed_tree,
        evidence_digest=evidence_digest,
    )


def observe_capability(
    contract: TaskContract,
    evidence: ExecutionEvidence,
    acceptance: AcceptanceResult,
    *,
    task_class: str = "bounded_coding_task",
    attempts: int = 1,
) -> CapabilityObservation:
    if evidence.task_id != contract.task_id or acceptance.task_id != contract.task_id:
        raise ValueError("task_id_mismatch")
    started = datetime.fromisoformat(evidence.started_at)
    completed = datetime.fromisoformat(evidence.completed_at)
    elapsed = max(0.0, (completed - started).total_seconds())
    failure = None if acceptance.accepted else (
        acceptance.blocking_reasons[0].split(":", 1)[0]
        if acceptance.blocking_reasons else "unknown"
    )
    return CapabilityObservation(
        task_class=task_class,
        executor=evidence.executor,
        success=acceptance.accepted,
        attempts=max(1, attempts),
        elapsed_time=elapsed,
        failure_class=failure,
    )
