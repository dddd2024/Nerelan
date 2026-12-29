"""Thin native Codex CLI adapter; shared worktrees and Task validation stay local."""

from __future__ import annotations

import os
import hashlib
import queue
import re
import secrets
import shutil
import stat
import subprocess
import threading
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .codex_protocol import CodexJsonl, CodexProtocolError, public_text
from .eol_normalization import normalize_executor_line_endings
from .opencode_executor import _collect_final_product_files, _emit, _persist_usage_observations
from .repository_preparation import prepare_linked_worktree
from .task_runtime import ExecutorResult, ExecutorRuntimeError, LocalValidationRunner


_TASK_TEMP = ".nt"  # Legacy fixed name: older residue is never adopted or deleted.
_TASK_TEMP_PREFIX = ".nt-"
_ANCHORED_WRITE = (hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")
                   and os.open in os.supports_dir_fd)


def _is_task_temp(path: str) -> bool:
    top = path.replace("\\", "/").split("/", 1)[0]
    return top == _TASK_TEMP or top.startswith(_TASK_TEMP_PREFIX)


def _plain_directory(info: os.stat_result) -> bool:
    return (stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _write_scratch_ignore(scratch: Path, identity: tuple[int, int]) -> None:
    """Create the local ignore file inside the exact directory just made.

    Where the platform supports it, the write is anchored to a no-follow
    directory handle so a swapped path cannot redirect it. Otherwise the
    exclusive create can only add a new file, and the directory identity is
    re-checked afterwards so a substitution still fails closed.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if _ANCHORED_WRITE:
        directory = os.open(scratch, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            if (info.st_dev, info.st_ino) != identity:
                raise OSError("scratch replaced")
            handle = os.open(".gitignore", flags | os.O_NOFOLLOW, 0o666, dir_fd=directory)
        finally:
            os.close(directory)
    else:
        handle = os.open(scratch / ".gitignore", flags, 0o666)
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write("*\n")
    info = scratch.lstat()
    if not _plain_directory(info) or (info.st_dev, info.st_ino) != identity:
        raise OSError("scratch replaced")


def _task_temp_env(worktree: Path, environment: Mapping[str, str]) -> dict[str, str]:
    """Create fresh, short execution scratch, never reuse repository content.

    No readiness probe calls this. Every native attempt gets its own
    unpredictable ``.nt-*`` directory, created exclusively, so a retry in the
    same worktree never collides with an earlier attempt. Earlier scratch,
    including the legacy ``.nt``, is never adopted, followed or deleted.
    """
    try:
        root = worktree.absolute()
        for component in (*reversed(root.parents), root):
            if not _plain_directory(component.lstat()):
                raise OSError("unverifiable workspace")
        if root.resolve(strict=True) != root:
            raise OSError("unverifiable workspace")
        tracked = subprocess.run(["git", "ls-files", "--", _TASK_TEMP, _TASK_TEMP_PREFIX + "*"], cwd=root,
            capture_output=True, timeout=10, check=False)
        if tracked.returncode:
            # A read-only planner may operate in an ordinary (non-Git)
            # directory. Do not require a Git index where none exists.
            # Any visible Git marker, including a worktree .git file,
            # means a failed index check must remain fatal.
            for ancestor in (root, *root.parents):
                try:
                    (ancestor / ".git").lstat()
                except FileNotFoundError:
                    continue
                raise OSError("Git index unavailable")
            if b"not a git repository" not in tracked.stderr.lower():
                raise OSError("Git index unavailable")
        if tracked.stdout:
            # Scratch is excluded from product evidence, so tracked
            # repository content under its names must never be hidden.
            raise OSError("reserved scratch is tracked")
        scratch = root / (_TASK_TEMP_PREFIX + secrets.token_hex(6))
        scratch.mkdir()  # Inherit workspace permissions; no exist_ok or parents.
        info = scratch.lstat()
        if not _plain_directory(info) or scratch.resolve(strict=True) != scratch:
            raise OSError("unverifiable scratch")
        # Local ignore only: no shared Git configuration or exclude-file edits.
        # This also keeps ordinary Git-based role snapshots free of scratch.
        _write_scratch_ignore(scratch, (info.st_dev, info.st_ino))
        if scratch.resolve(strict=True) != scratch:
            raise OSError("scratch escaped workspace")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise ExecutorRuntimeError("native_task_temp_unavailable") from exc
    temp_keys = {"temp", "tmp", "tmpdir", "pytest_debug_temproot"}
    result = {k: v for k, v in environment.items() if k.casefold() not in temp_keys}
    result.update(TEMP=str(scratch), TMP=str(scratch))
    # Test runs inside the agent leave no tool caches in the product tree. A sandboxed
    # (restricted-token) pytest creates .pytest_cache via mkdtemp with an owner-only ACL
    # the host cannot even read, which failed patch hygiene as access_error (#1830).
    # pytest's tmp_path is independent of cacheprovider. Keep its private
    # directories in this attempt's scratch even if a shell overrides TEMP/TMP.
    result.update(PYTEST_ADDOPTS="-p no:cacheprovider", PYTHONDONTWRITEBYTECODE="1",
                  PYTEST_DEBUG_TEMPROOT=str(scratch))
    if os.name != "nt":
        result["TMPDIR"] = str(scratch)
    return result


def validate_codex_model(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
        raise ExecutorRuntimeError("codex_model_id_invalid")
    return value


def validate_gateway_model(value: Any) -> str:
    """Gateway model ids carry a namespace (``group/nerelan-glm-5-3``); still a safe TOML/argv token."""
    if (not isinstance(value, str) or ".." in value
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", value)):
        raise ExecutorRuntimeError("codex_model_id_invalid")
    return value


GATEWAY_PROVIDER_ID = "nerelan_gateway"


def native_cli_home(parent: Mapping[str, str], name: str) -> str | None:
    """A Nerelan-owned CLI home under local application data, kept apart from the Owner's own."""
    base = parent.get("LOCALAPPDATA") if os.name == "nt" else (parent.get("XDG_DATA_HOME") or (
        os.path.join(parent["HOME"], ".local", "share") if parent.get("HOME") else None))
    if not isinstance(base, str) or not base or not os.path.isabs(base) or any(ord(c) < 32 for c in base):
        return None
    return os.path.join(base, "Nerelan", name)


def codex_child_env(parent: Mapping[str, str]) -> dict[str, str]:
    """CLI owns its saved login; provider keys, endpoints and relay tokens stay out."""
    allowed = {
        "path", "systemroot", "pathext", "home", "userprofile", "localappdata",
        "appdata", "temp", "tmp", "codex_home", "lang", "lc_all",
        "username", "user", "logname",
        # Proxy variables stay out: their URLs can carry credentials.
        "systemdrive", "comspec", "windir", "programfiles", "programfiles(x86)", "programdata",
    }
    return {k: v for k, v in parent.items() if k.casefold() in allowed}


def _new_job():
    """The Windows job object owning the CLI's process tree (None elsewhere)."""
    from .functional_validation import _WindowsJob
    return _WindowsJob() if os.name == "nt" else None


def _resolve_npm_codex_native_exe(shim_path: Path) -> Path | None:
    """Resolve an npm `@openai/codex` shim (e.g. `codex.cmd`) to its bundled native `codex.exe`."""
    pkg_root = shim_path.parent / "node_modules" / "@openai" / "codex"
    if not pkg_root.is_dir():
        return None
    import platform
    machine = platform.machine().casefold()
    preferred_arch = "arm64" if "arm" in machine or "aarch64" in machine else "x64"
    matches = sorted(
        path for path in pkg_root.glob("node_modules/@openai/codex-win32-*/vendor/*/bin/codex.exe")
        if path.is_file()
    )
    for path in matches:
        if f"codex-win32-{preferred_arch}" in path.parts:
            return path
    if matches:
        return matches[0]
    fallback = sorted(path for path in pkg_root.rglob("codex.exe") if path.is_file())
    return fallback[0] if fallback else None


def resolve_codex_cli(exe: str | None = None) -> str:
    explicit = exe or os.environ.get("REVERSE_AGENT_CODEX_EXE")
    candidate = explicit
    if not candidate:
        if os.name == "nt":
            # Walk PATH directories in order so whichever valid codex comes first wins
            # (e.g. npm's codex.cmd unwrapped to its bundled native codex.exe vs a standalone codex.exe).
            for raw_entry in os.environ.get("PATH", "").split(os.pathsep):
                entry = raw_entry.strip().strip('"')
                if not entry:
                    continue
                directory = Path(entry)
                try:
                    if not directory.is_dir():
                        continue
                    exe_path = directory / "codex.exe"
                    if exe_path.is_file():
                        candidate = str(exe_path.resolve())
                        break
                    cmd_path = directory / "codex.cmd"
                    if cmd_path.is_file():
                        native = _resolve_npm_codex_native_exe(cmd_path.resolve())
                        if native is not None:
                            candidate = str(native.resolve())
                            break
                except OSError:
                    continue
        else:
            candidate = shutil.which("codex")
    if not candidate:
        raise ExecutorRuntimeError("codex_cli_missing")
    path = Path(candidate).resolve()
    if not path.is_file() or (os.name == "nt" and path.suffix.casefold() != ".exe"):
        raise ExecutorRuntimeError("codex_cli_requires_native_executable")
    return str(path)


def probe_codex_readiness(exe: str | None = None) -> str:
    """Opt-in trusted-host metadata probe; no inference or raw auth-file access."""
    try:
        cli = resolve_codex_cli(exe)
        environment = codex_child_env(os.environ)
        for args in (["exec", "--help"], ["login", "status"]):
            result = subprocess.run([cli, *args], env=environment, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
                check=False, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            output = result.stdout + result.stderr
            if len(output.encode()) > 32 * 1024:
                return "probe_output_invalid"
            if result.returncode:
                return "managed_login_unavailable" if args[0] == "login" else "cli_unavailable"
            if args[0] == "exec" and not all(flag in output for flag in ("--json", "--ephemeral", "--ignore-user-config", "--sandbox")):
                return "cli_incompatible"
            if args[0] == "login" and output.strip() != "Logged in using ChatGPT":
                return "managed_login_unavailable"
        return "managed_login_ready"
    except (ExecutorRuntimeError, OSError, subprocess.SubprocessError):
        return "cli_unavailable"


_THREAD_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def build_codex_resume_argv(cli: str, model: str, sandbox: str, thread_id: str, *,
                            gateway_base: str | None = None) -> list[str]:
    """Continue a persisted Codex session in the process cwd (the new task worktree).

    ``codex exec resume`` has no --cd or --sandbox: the working directory is the
    process cwd and the sandbox comes from config, so writes stay confined to the
    new worktree even when the transcript names an older one (verified 2026-11-30).
    The model is passed again: resume otherwise falls back to the config default.
    """
    if not _THREAD_ID_RE.fullmatch(thread_id or ""):
        raise ExecutorRuntimeError("codex_resume_session_invalid")
    if sandbox not in {"read-only", "workspace-write"}:
        raise ExecutorRuntimeError("codex_sandbox_invalid")
    if gateway_base is None:
        model_flags = ["--model", validate_codex_model(model)] if model != "" else []
    else:
        model_flags = ["--model", validate_gateway_model(model)]
    return [cli, "exec", "resume", "--ignore-user-config", "--json", *model_flags,
            "-c", f'sandbox_mode="{sandbox}"', *_codex_config_flags(gateway_base), thread_id, "-"]


def _codex_config_flags(gateway_base: str | None) -> list[str]:
    """The one set of -c overrides every Codex run uses: approval, provider and Windows sandbox."""
    flags = ["-c", 'approval_policy="never"']
    if gateway_base is None:
        flags += ["-c", 'model_provider="openai"']
    else:
        from ..model_access.contracts import keyless_gateway_base
        if keyless_gateway_base({"auth_method": "none", "protocol_family": "openai",
                                 "base_url": gateway_base}) != gateway_base:
            raise ExecutorRuntimeError("codex_gateway_invalid")
        # A keyless loopback gateway (Magpie) speaks the Responses API; no key, no login.
        flags += ["-c", f'model_provider="{GATEWAY_PROVIDER_ID}"',
                  "-c", f'model_providers.{GATEWAY_PROVIDER_ID}.name="Nerelan gateway"',
                  "-c", f'model_providers.{GATEWAY_PROVIDER_ID}.base_url="{gateway_base}"',
                  "-c", f'model_providers.{GATEWAY_PROVIDER_ID}.wire_api="responses"']
    if os.name == "nt":
        # Ignoring user config also removes the configured Windows sandbox.
        # Select the provisioned restricted sandbox; never fall back to full access.
        flags += ["-c", 'windows.sandbox="elevated"']
    return flags


def build_codex_argv(cli: str, cwd: Path, model: str, sandbox: str, *, gateway_base: str | None = None,
                     persist: bool = False, output_schema: str = "") -> list[str]:
    if sandbox not in {"read-only", "workspace-write"}:
        raise ExecutorRuntimeError("codex_sandbox_invalid")
    if gateway_base is None:
        model_flags = ["--model", validate_codex_model(model)] if model != "" else []
    else:
        model_flags = ["--model", validate_gateway_model(model)]
    # Keep sessions only when the caller opts in (CodexExecutor opts in to support task-isolated resume).
    persistence = [] if persist else ["--ephemeral"]
    schema_flags = ["--output-schema", output_schema] if output_schema else []
    return [cli, "exec", "--ignore-user-config", *persistence, "--json", "--color", "never",
            "--sandbox", sandbox, *model_flags, "--cd", str(cwd), *_codex_config_flags(gateway_base),
            *schema_flags, "-"]


SESSION_STARTED_TITLE = "Native session started"
_RESUME_CHAIN_LIMIT = 10


def _source_attempt(store, task_id: str) -> str:
    """The attempt this Task retries, from the retry's own VALIDATED evidence."""
    for event in reversed(list(store.get_events(task_id))):
        metadata = event.metadata if isinstance(event.metadata, Mapping) else {}
        source = metadata.get("source_task_id")
        if event.type == "VALIDATED" and isinstance(source, str) and source and source != task_id:
            return source
    return ""


_ROLLOUT_NAME = "rollout-*-{thread}.jsonl"


def codex_resume_plan(store, task_id: str, *, binding_ref: str, codex_home: str | None) -> dict[str, str] | None:
    """A persisted gateway session this retry may continue, or None for a fresh session.

    Only this step's retry chain counts (at most ten attempts back), and only an
    attempt on the same Codex binding (so the same model and gateway). The session file must still exist in the
    Nerelan-owned CODEX_HOME; nothing is inferred from model output.
    """
    plan = codex_resume_decision(store, task_id, binding_ref=binding_ref, codex_home=codex_home)
    return plan if "thread_id" in plan else None


def _recorded_native_usage(store, attempt_id: str) -> dict[str, int | None] | None:
    """Sum of persisted native_summary counters for one attempt, or None when UNKNOWN/absent."""
    conn = getattr(store, "_conn", None)
    if conn is None:
        return None
    lock = getattr(store, "_lock", None)
    try:
        if lock is not None:
            lock.acquire()
        try:
            rows = conn.execute(
                "SELECT input_units, cache_read_units, cache_write_units, output_units, reasoning_units "
                "FROM task_usage_observations WHERE task_id = ? AND source_kind = 'native_summary' "
                "AND input_units IS NOT NULL AND output_units IS NOT NULL",
                (attempt_id,),
            ).fetchall()
        finally:
            if lock is not None:
                lock.release()
    except Exception:  # noqa: BLE001 - library/stub stores may lack the usage table
        return None
    if not rows:
        return None
    acc: dict[str, int | None] = {
        "input": 0, "cache_read": 0, "cache_write": None, "output": 0, "reasoning": None,
    }
    for row in rows:
        acc["input"] = int(acc["input"] or 0) + int(row["input_units"])
        acc["cache_read"] = int(acc["cache_read"] or 0) + int(row["cache_read_units"] or 0)
        if row["cache_write_units"] is not None:
            acc["cache_write"] = int(acc["cache_write"] or 0) + int(row["cache_write_units"])
        acc["output"] = int(acc["output"] or 0) + int(row["output_units"])
        if row["reasoning_units"] is not None:
            acc["reasoning"] = int(acc["reasoning"] or 0) + int(row["reasoning_units"])
    return acc


def _reported_models(stream_models, kind, locked_model):
    """The ``models`` an author's EXECUTOR_COMPLETED event reports.

    codex-cli's ``--json`` stream may omit the model on turn events when the host
    locks it with ``--model``. The usage observation then records the locked model,
    and so must this event: review independence compares the two, and an event
    without models made every Codex-authored artifact unreviewable (#1555, #1870).
    Claude Code (a subclass) must still report what its stream said.
    """
    if stream_models:
        return {"models": list(stream_models)}
    if kind == "codex" and locked_model:
        return {"models": [locked_model], "model_source": "host_locked_cli_flag"}
    return {}


def _deduct_prior_session_usage(
    counters: Mapping[str, int | None],
    prior_usages: list[Mapping[str, int | None]],
) -> tuple[dict[str, int | None], bool, bool]:
    """Subtract already-recorded counters of the same resumed Codex session.

    Codex reports cumulative thread usage on ``exec resume``, whereas Claude Code's
    ``result.usage`` is per-turn incremental. Subtracting only prior recorded
    ``native_summary`` observations for the exact resumed ``thread_id`` ensures:
    - no double-counting across 2..N resumes,
    - prior timed-out / UNKNOWN attempts are still accounted for in the resumed total,
    - cross-model intervening attempts on other sessions are never subtracted.
    """
    if not prior_usages:
        return dict(counters), False, False
    adjusted = dict(counters)
    deducted = False
    underflow = False
    for key in ("input", "cache_read", "cache_write", "output", "reasoning"):
        current = adjusted.get(key)
        if current is None:
            continue
        prior_vals = [int(u[key]) for u in prior_usages if isinstance(u, Mapping) and u.get(key) is not None]
        if not prior_vals:
            continue
        prior_total = sum(prior_vals)
        if prior_total > 0:
            deducted = True
        if current < prior_total:
            underflow = True
        adjusted[key] = max(0, int(current) - prior_total)
    return adjusted, deducted, underflow


def resume_chain(store, task_id: str, *, limit: int = _RESUME_CHAIN_LIMIT) -> list[dict[str, Any]]:
    """This Task followed by the attempts it retries (newest first): identity and session facts only.

    Read-only over a real TaskStore. Inside a durable run the executor sees only a
    fenced facade, which exposes this through its own task-bound ``resume_chain``.
    """
    def facts(attempt_id: str) -> dict[str, Any]:
        task = store.get_task(attempt_id)
        session, workspace = "", ""
        for event in store.get_events(attempt_id):
            metadata = event.metadata if isinstance(event.metadata, Mapping) else {}
            value = metadata.get("agent_session_id")
            if isinstance(value, str) and _THREAD_ID_RE.fullmatch(value):
                session = value
            if event.type == "WORKSPACE_READY" and isinstance(metadata.get("workspace"), str):
                workspace = metadata["workspace"]
        return {"task_id": attempt_id, "executor_kind": str(getattr(task, "executor_kind", "")),
                "binding_ref": str(getattr(task, "binding_ref", "")),
                "repository": str(getattr(task, "repository", "")),
                "agent_session_id": session, "workspace": workspace,
                "native_usage": _recorded_native_usage(store, attempt_id)}

    chain, current, seen = [facts(task_id)], task_id, {task_id}
    for _ in range(limit):
        current = _source_attempt(store, current)
        if not current or current in seen:
            break
        seen.add(current)
        chain.append(facts(current))
    return chain


def _session_file_exists(executor_kind: str, home: str, thread_id: str) -> bool:
    """The CLI's own saved session: Codex rollouts, or Claude Code's per-project transcripts."""
    root = Path(home)
    if executor_kind == "claude_code":
        projects = root / "projects"
        return projects.is_dir() and any(path.is_file() for path in projects.glob(f"*/{thread_id}.jsonl"))
    sessions = root / "sessions"
    return sessions.is_dir() and any(path.is_file() for path in sessions.rglob(_ROLLOUT_NAME.format(thread=thread_id)))


def codex_resume_decision(store, task_id: str, *, binding_ref: str, codex_home: str | None,
                          executor_kind: str = "codex") -> dict[str, str]:
    """The resume plan, or ``{"reason": ...}`` naming why this attempt starts a fresh session.

    ``codex_home`` is the Nerelan-owned CLI home of ``executor_kind`` (CODEX_HOME or,
    for Claude Code, CLAUDE_CONFIG_DIR).
    """
    if not codex_home or not binding_ref:
        return {"reason": "no_persistent_codex_home"}
    try:
        fenced = getattr(store, "resume_chain", None)
        chain = fenced(task_id) if callable(fenced) else resume_chain(store, task_id)
        repository = chain[0]["repository"]
        # The latest attempt on this binding: an intervening attempt on another agent
        # does not erase the session's context.
        source = next((item for item in chain[1:] if item["executor_kind"] == executor_kind
                       and item["binding_ref"] == binding_ref and item["repository"] == repository), None)
        if source is None:
            return {"reason": "no_same_binding_attempt" if len(chain) > 1 else "first_attempt"}
        source_id, thread_id, workspace = source["task_id"], source["agent_session_id"], source["workspace"]
    except Exception:  # noqa: BLE001 - unreadable evidence means a fresh session, never a guess
        return {"reason": "evidence_unreadable"}
    if not thread_id or not _THREAD_ID_RE.fullmatch(thread_id):
        return {"reason": "no_session_id", "source_task_id": source_id}
    if not _session_file_exists(executor_kind, codex_home, thread_id):
        return {"reason": "session_file_missing", "source_task_id": source_id}
    prior_native_usage = [
        item["native_usage"]
        for item in chain[1:]
        if item.get("executor_kind") == executor_kind
        and item.get("agent_session_id") == thread_id
        and isinstance(item.get("native_usage"), Mapping)
    ]
    return {"thread_id": thread_id, "source_task_id": source_id, "previous_workspace": workspace,
            **({"prior_native_usage": prior_native_usage} if prior_native_usage else {})}


def resume_note(plan: Mapping[str, str], worktree: Path) -> str:
    """What changed since the resumed turn ended, stated as facts the model cannot see in its history."""
    try:
        status = subprocess.run(["git", "status", "--short"], cwd=worktree, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=10, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        status = "(unavailable)"
    lines = status.splitlines()
    shown = "\n".join(lines[:40]) + (f"\n... {len(lines) - 40} more" if len(lines) > 40 else "")
    previous = plan.get("previous_workspace") or "(unknown)"
    return ("Nerelan resumed this session after your previous turn ended (time limit, stall, restart or a "
            "failed check). Your workspace is now " + str(worktree) + ". Work only there: the earlier path "
            + previous + " is a stale copy; do not read or edit it. Do not assume earlier edits survived: "
            "check the files. Current `git status --short`:\n" + (shown or "(clean: earlier edits are not "
            "present and must be redone)") + "\n\nThe task and current context follow.\n\n")


@dataclass(frozen=True)
class CodexPreparedContext:
    worktree: Path
    base_sha: str
    execution_id: str
    cli_path: str
    executor_kind: str = "codex"


def codex_executor_kwargs(task, *, binding_resolver, artifact_input=None, kind="codex", use_reservation=False,
                          lease_provider=None):
    """Resolve public saved binding and trusted source; no model/profile fallback."""
    from .binding_resolver import BindingResolver
    from .repository_workspace import resolve_repository_workspace
    binding_ref = getattr(task, "binding_ref", "")
    if isinstance(task, Mapping):
        binding_ref = task.get("binding_ref", "")
        repository, branch = task.get("repository", ""), task.get("branch", "")
    else:
        repository, branch = task.repository, task.branch
    if not binding_ref:
        raise ExecutorRuntimeError(f"{kind}_binding_required")
    resolver = binding_resolver or BindingResolver()
    resolve_task = getattr(resolver, "resolve_task", None) if use_reservation else None
    resolved = resolve_task(task, task_executor=kind) if callable(resolve_task) else resolver.resolve(binding_ref, task_executor=kind)
    source = resolve_repository_workspace(repository)
    base = artifact_input["producer"]["commit"] if artifact_input is not None else branch
    if not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ExecutorRuntimeError(f"{kind}_requires_exact_base_sha")
    kwargs = {"binding_resolution": resolved, "repo_dir": str(source.repo_dir), "base_ref": base}
    if resolved.relay_required and lease_provider is not None:
        kwargs["lease_provider"] = lease_provider
    return kwargs


_NATIVE_TIMEOUT_HARD_CAP_SECONDS = 3600
_NATIVE_RUNAWAY_CAP_SECONDS = 24 * 3600


def _resolve_native_stall_seconds(stall_seconds: Any) -> float | None:
    if stall_seconds == "env":
        from .opencode_executor import executor_stall_seconds
        return executor_stall_seconds()
    if stall_seconds is None or stall_seconds == 0:
        return None
    if isinstance(stall_seconds, bool) or not isinstance(stall_seconds, (int, float)) or not stall_seconds > 0:
        return None
    return float(stall_seconds)


_SANDBOX_1326_RE = re.compile(r"CreateProcessWithLogonW[^\n]{0,120}\b1326\b", re.IGNORECASE)
_SANDBOX_1326_MAX_RETRIES = 2
_SANDBOX_1326_BACKOFF_SECONDS = (0.5, 1.0)


def _is_transient_sandbox_1326(stderr_tail: bytes) -> bool:
    """True when Windows ``codex sandbox`` failed at process start with logon error 1326."""
    if not stderr_tail:
        return False
    return bool(_SANDBOX_1326_RE.search(stderr_tail.decode("utf-8", errors="replace")))


# Conservative read-only analysis detection so explicit inspection requests with
# complete prose output and an empty diff succeed instead of failing as
# no_product_changes, while code-change tasks still require a real diff.
# Only strip explicit prohibitions (never bare "不", which could match "能不能修改").
_NEGATED_EDIT_RE = re.compile(
    r"(?:不要|勿|请勿)\s*(?:修改|改动|编辑|改代码|写文件|删除|提交|新增|实现|修复|重构)"
    r"|(?:do\s+not|don't|without)\s+(?:edit|modify|change|write|commit|delete|implement|refactor|create)(?:ing|s)?",
    re.IGNORECASE,
)
_READ_ONLY_MARKER_RE = re.compile(
    r"只读\s*(?:查看|检查|分析|梳理|排查|审查|审计|浏览|阅读|调研|了解|评估|说明|解释|盘点|总结)"
    r"|仅\s*(?:查看|检查|分析|梳理|排查|审查|审计|浏览|阅读|调研|了解|评估|说明|解释|盘点|总结)"
    r"|只\s*(?:查看|检查|分析|梳理|排查|审查|审计|盘点|总结)"
    r"|^\s*(?:分析|评估|梳理|排查|盘点|总结|解释|说明|介绍|汇报|回顾|对比|解读|查看|检查)"
    r"|给出.{0,12}(?:重点|建议|方案|思路|方向|结论|总结|报告|清单)"
    r"|给点?.{0,8}(?:建议|重点|方案|思路)"
    r"|下一步.{0,8}(?:重点|做什么|怎么走|建议|方向)"
    r"|(?:有什么问题|有哪些风险|怎么设计|是如何设计|是怎么设计)"
    r"|^\s*(?:read[- ]?only|inspect\s+only|analysis\s+only|review\s+only)\b",
    re.IGNORECASE,
)
_MUTATION_INTENT_RE = re.compile(
    r"修复|修掉|修好|修一下|就修|实现|实施|部署|执行|发布|上线|安装|配置|运行|跑一下|生成|开发|改造|新增|重构|修改|改一下|改好|改动|编辑|删除|删掉|提交|创建|添加|增加|加上|加个|更新|调整|优化|完善|补充|补上|补齐|补全|移除|去掉|替换|改成|改为|重命名|移动|合并|重写|编写|写个|写进|升级|迁移|清理|拆分|落地|解决|重做|处理一下"
    r"|\b(?:fix|implement|refactor|modify|edit|create|delete|patch|rewrite|update|add|change|write|remove|rename|move|replace|revert|support|make|allow|enable|disable|migrate|upgrade|bump|extract|wire|ensure|deploy|execute|publish|release|install|configure|run|generate|build)\b",
    re.IGNORECASE,
)


def is_read_only_analysis_request(text: str) -> bool:
    """Return True only for explicit read-only/inspection requests without edit intent."""
    if not isinstance(text, str) or not text.strip():
        return False
    if not _READ_ONLY_MARKER_RE.search(text):
        return False
    cleaned = _NEGATED_EDIT_RE.sub(" ", text)
    return _MUTATION_INTENT_RE.search(cleaned) is None


class CodexExecutor:
    """Native Codex CLI executor. Subclasses override only the CLI-specific hooks."""

    KIND = "codex"
    LABEL = "Codex"
    PROVIDER_ID = "codex"
    # Workspace config that could install hooks or replace provider authority.
    PROJECT_CONFIG: tuple[str, ...] = (".codex/config.toml",)
    default_readiness_probe = staticmethod(probe_codex_readiness)

    def _e(self, suffix: str) -> str:
        return f"{self.KIND}_{suffix}"

    @property
    def gateway_base(self) -> str | None:
        """The keyless loopback gateway this run calls directly, if any."""
        resolution = self._binding_resolution
        return resolution.base_url if resolution is not None and getattr(resolution, "gateway_mode", False) else None

    def _validate_options(self) -> None:
        build_codex_argv("codex", Path("."), self._model_id, self._sandbox, gateway_base=self.gateway_base)

    def _resolve_cli(self) -> str:
        return resolve_codex_cli(self._codex_exe)

    def _argv(self, prepared) -> list[str]:
        resume = getattr(self, "_resume_thread", "")
        if resume:
            return build_codex_resume_argv(prepared.cli_path, self._model_id, self._sandbox, resume,
                                           gateway_base=self.gateway_base)
        return build_codex_argv(prepared.cli_path, prepared.worktree, self._model_id, self._sandbox,
                                gateway_base=self.gateway_base,
                                persist=(self.KIND == "codex" or self.gateway_base is not None),
                                output_schema=getattr(self, "_output_schema", ""))

    def _child_env(self) -> dict[str, str]:
        env = codex_child_env(self._parent_env)
        if self.gateway_base is not None:
            # No ChatGPT login is needed or visible, and task sessions stay out of the Owner's history.
            home = native_cli_home(self._parent_env, "codex-home")
            if home is None:
                raise ExecutorRuntimeError("codex_home_unavailable")
            os.makedirs(home, exist_ok=True)
            env = {k: v for k, v in env.items() if k.casefold() != "codex_home"}
            env["CODEX_HOME"] = home
        return env

    def _parser(self, callback):
        return CodexJsonl(callback)

    def __init__(self, *, model_id: str = "", binding_resolution=None, repo_dir: str = "",
                 base_ref: str = "", codex_exe: str | None = None, timeout: float = 300,
                 sandbox: str = "workspace-write", parent_env=None, process_factory=None,
                 readiness_probe=None, lease_provider=None, stall_seconds: Any = "env"):
        self._stall_seconds = _resolve_native_stall_seconds(stall_seconds)
        # With an active stall guard, long continuous-window runs may run up to the
        # 24 h runaway guard (#1551); without a stall guard, keep the 1 h safety cap.
        max_timeout = (_NATIVE_RUNAWAY_CAP_SECONDS if self._stall_seconds is not None
                       else _NATIVE_TIMEOUT_HARD_CAP_SECONDS)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= max_timeout:
            raise ExecutorRuntimeError(self._e("timeout_invalid"))
        self._binding_resolution = binding_resolution
        self._lease_provider = lease_provider
        if binding_resolution is not None:
            self._accept_binding(binding_resolution)
            model_id = binding_resolution.model_id
        self._model_id = self._validate_model(model_id)
        self._repo_dir = repo_dir
        self._base_ref = base_ref
        self._codex_exe = codex_exe
        self._timeout = float(timeout)
        self._sandbox = sandbox
        self._parent_env = os.environ if parent_env is None else parent_env
        self._process_factory = process_factory or subprocess.Popen
        self._readiness_probe = readiness_probe or type(self).default_readiness_probe
        self._validate_options()

    def _validate_model(self, model: str) -> str:
        if self.gateway_base is not None:
            return validate_gateway_model(model)
        return validate_codex_model(model)

    def _accept_binding(self, resolution) -> None:
        """Native CLIs run on the Owner's own managed login, never on a relayed API key."""
        if (resolution.executor_id == self.KIND and getattr(resolution, "gateway_mode", False)
                and resolution.auth_method == "none" and not resolution.relay_required):
            return
        if resolution.executor_id != self.KIND or resolution.auth_method != "external_cli_session" or resolution.relay_required:
            raise ExecutorRuntimeError(self._e("requires_managed_session_binding"))
        if resolution.external_session_status not in {"available", "executor_managed"}:
            raise ExecutorRuntimeError(self._e("session_unavailable"))

    def _require_ready(self, cli) -> None:
        status = self._readiness_probe(cli)
        if self.gateway_base is not None:
            # A gateway run needs a compatible CLI, not the Owner's login.
            if status not in {"managed_login_ready", "managed_login_unavailable"}:
                raise ExecutorRuntimeError(self._e("cli_unavailable"))
            return
        if status != "managed_login_ready":
            raise ExecutorRuntimeError(self._e("managed_login_unavailable"))

    def prepare_worktree_once(self, task_id, root_path, event_callback=None):
        cli = self._resolve_cli()
        self._require_ready(cli)
        if not re.fullmatch(r"[0-9a-f]{40}", self._base_ref):
            raise ExecutorRuntimeError(self._e("requires_exact_base_sha"))
        worktree, base = prepare_linked_worktree(task_id, Path(root_path), event_callback,
            repo_dir_value=self._repo_dir, base_ref=self._base_ref)
        prepared = CodexPreparedContext(worktree, base, f"exec-{task_id}", cli, self.KIND)
        _emit(event_callback, task_id, {"type": "WORKSPACE_READY", "title": f"{self.LABEL} workspace ready",
            "description": "Isolated workspace bound to approved base", "metadata": {
                "workspace": str(worktree), "base_sha": base, "executor_kind": self.KIND,
                "execution_id": prepared.execution_id, "model": self._model_id}})
        return prepared

    def reconstruct_prepared_context(self, *, worktree_path, base_sha, execution_id, **_):
        worktree = Path(worktree_path).resolve()
        self._verify_workspace(worktree, base_sha)
        return CodexPreparedContext(worktree, base_sha, execution_id, self._resolve_cli(), self.KIND)

    def _verify_workspace(self, worktree, expected):
        self._verify_head(worktree, expected)
        source = Path(self._repo_dir).resolve()
        worktree = worktree.resolve()
        if expected != self._base_ref or worktree == source or source in worktree.parents:
            raise ExecutorRuntimeError(self._e("worktree_identity_invalid"))
        def common_directory(root):
            result = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=root,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=10, check=False)
            if result.returncode or not result.stdout.strip() or len(result.stdout) > 4096:
                raise ExecutorRuntimeError(self._e("worktree_identity_invalid"))
            return (root / result.stdout.strip()).resolve()
        if not (worktree / ".git").is_file() or common_directory(source) != common_directory(worktree):
            raise ExecutorRuntimeError(self._e("worktree_identity_invalid"))

    def _verify_head(self, worktree, expected):
        if not re.fullmatch(r"[0-9a-f]{40}", expected) or not worktree.is_dir():
            raise ExecutorRuntimeError(self._e("worktree_identity_invalid"))
        result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=10, check=False)
        if result.returncode or result.stdout.strip() != expected:
            raise ExecutorRuntimeError(self._e("worktree_head_mismatch"))

    def execute(self, task_id, store, *, workspace_root="", event_callback=None):
        from .opencode_executor import RoleContext
        if not workspace_root:
            raise ExecutorRuntimeError("workspace_root_required")
        prepared = self.prepare_worktree_once(task_id, Path(workspace_root), event_callback)
        return self.execute_role_prepared(prepared, store,
            role_context=RoleContext("executor", task_id, prepared.worktree), event_callback=event_callback)

    def execute_role_prepared(self, prepared, store, *, role_context, event_callback=None):
        if role_context.role != "executor":
            raise ExecutorRuntimeError(self._e("single_mode_only"))
        if getattr(prepared, "executor_kind", "") != self.KIND or Path(role_context.workspace).resolve() != prepared.worktree.resolve():
            raise ExecutorRuntimeError(self._e("prepared_identity_mismatch"))
        task_id = role_context.task_id
        if prepared.execution_id != f"exec-{task_id}" or prepared.worktree.name != task_id:
            raise ExecutorRuntimeError(self._e("task_identity_mismatch"))
        self._verify_workspace(prepared.worktree, prepared.base_sha)
        if any((prepared.worktree / relative).exists() for relative in self.PROJECT_CONFIG):
            # Do not inspect config that can install hooks or replace provider authority.
            raise ExecutorRuntimeError(self._e("project_configuration_unapproved"))
        task = store.get_task(task_id)
        title = getattr(task, "title", "")
        if not isinstance(title, str) or not title.strip() or len(title.encode()) > 64 * 1024:
            raise ExecutorRuntimeError(self._e("task_instruction_invalid"))
        from .context_builder import durable_context_metadata, executor_prompt_parts
        from .opencode_executor import output_language_rule
        title, context = executor_prompt_parts(store, task_id=task_id, workspace=prepared.worktree,
                                               expected_head=prepared.base_sha, title=title)
        language = output_language_rule()
        prompt = ("Perform only this admitted task inside this isolated workspace. Preserve existing work. "
                  "Do not commit, push, merge, access credentials, install dependencies, or bypass policy. "
                  "Report changes and checks truthfully; CLI success is not functional acceptance.\n"
                  + (language + "\n" if language else "") + "\n" + title)
        if any(item.get("category") == "LocalStart" for item in getattr(task, "evidence_refs", ())):
            prompt += ("\nContinue from the selected local version. Inspect existing changes left by "
                       "the previous attempt, preserve useful work and check the combined result.\n")
        prompt += context
        quota_context = store.quota_resume_context(task_id) if hasattr(store, "quota_resume_context") else ""
        prompt += quota_context
        if context:
            _emit(event_callback, task_id, {"type":"EXECUTOR_RUNNING", "title":"Durable context rebuilt",
                "description":"Non-authoritative projection from current TaskStore and Git",
                "metadata": durable_context_metadata(context, prepared.base_sha)})
        self._resume_thread = ""
        plan = None
        if self.KIND == "codex" or (self.gateway_base is not None and self.KIND == "claude_code"):
            child_env = self._child_env() if hasattr(self, "_parent_env") else {}
            home = child_env.get("CLAUDE_CONFIG_DIR" if self.KIND == "claude_code" else "CODEX_HOME")
            if not home and self.KIND == "codex":
                profile_home = child_env.get("USERPROFILE") or child_env.get("HOME")
                if profile_home:
                    home = str(Path(profile_home) / ".codex")
            decision = codex_resume_decision(store, task_id, binding_ref=getattr(task, "binding_ref", ""),
                                             codex_home=home, executor_kind=self.KIND)
            if "thread_id" in decision:
                plan = decision
            elif decision["reason"] != "first_attempt":
                # A retry that could not continue its session says so: fresh starts stay measurable.
                _emit(event_callback, task_id, {"type": "EXECUTOR_RUNNING", "title": "Native session not resumed",
                    "description": f"Fresh {self.LABEL} session: {decision['reason']}",
                    "metadata": {"executor_kind": self.KIND, "resume_reason": decision["reason"],
                                 **({"source_task_id": decision["source_task_id"]}
                                    if decision.get("source_task_id") else {})}})
        if plan is not None:
            self._resume_thread = plan["thread_id"]
            # Resumed native sessions already have the boilerplate, language rule and
            # prior context; send only a concise continuation (plus one path line if moved)
            # and keep newly attached repair feedback that cannot exist in prior history.
            prompt = f"Continue and complete the remaining steps:\n{title}"
            has_repair_feedback = any(
                isinstance(item, Mapping) and item.get("category") in {"ContractFixup", "ReviewRepair"}
                for item in getattr(task, "evidence_refs", ())
            )
            if has_repair_feedback and context:
                prompt += context
            if quota_context:
                prompt += quota_context
            previous_ws = plan.get("previous_workspace") or ""
            if previous_ws:
                try:
                    moved = Path(previous_ws).resolve() != prepared.worktree.resolve()
                except OSError:
                    moved = str(previous_ws) != str(prepared.worktree)
                if moved:
                    prompt = f"Workspace path is now {prepared.worktree}.\n" + prompt
            _emit(event_callback, task_id, {"type": "EXECUTOR_RUNNING", "title": "Native session resumed",
                "description": "Continuing the previous attempt's agent session in this workspace",
                "metadata": {"executor_kind": self.KIND, "agent_session_id": plan["thread_id"],
                             "source_task_id": plan["source_task_id"], "model": self._model_id}})
        quota = store.native_quota(task_id, prepared) if hasattr(store, "native_quota") else None
        def session_started(thread_id):
            _emit(event_callback, task_id, {"type": "EXECUTOR_RUNNING", "title": SESSION_STARTED_TITLE,
                "description": f"{self.LABEL} session id recorded",
                "metadata": {"executor_kind": self.KIND, "agent_session_id": thread_id,
                             "resumed": bool(getattr(self, "_resume_thread", "")),
                             "persistent": self.KIND == "codex" or self.gateway_base is not None, "model": self._model_id}})
        def progress(item):
            if quota is not None:
                quota.observe(item)
            _emit(event_callback, task_id, {"type": "EXECUTOR_PROGRESS", "title": self.LABEL,
                "description": public_text(item.get("text") or item.get("command") or f"{self.LABEL} activity"),
                "metadata": {"executor_kind": self.KIND, "event": item}})
        parser = self._parser(progress)
        parser.native_quota = quota
        parser.on_session = session_started
        code = None
        usage_deducted = False
        usage_underflow = False
        def _turn_counters():
            nonlocal usage_deducted, usage_underflow
            from .usage_ledger import _native
            counters = _native(parser.turn.usage, self.KIND) if parser.turn.usage else None
            if (counters is not None and self.KIND == "codex" and plan is not None
                    and plan.get("prior_native_usage")):
                counters, usage_deducted, usage_underflow = _deduct_prior_session_usage(
                    counters, plan["prior_native_usage"])
            return counters

        def persist_unknown_usage():
            counters = _turn_counters()
            metrics = {} if counters is None else {
                "input_units": counters["input"], "output_units": counters["output"],
                "cache_read_units": counters["cache_read"], "cache_write_units": counters["cache_write"],
                "reasoning_units": counters["reasoning"],
            }
            models = parser.turn.models or [self._model_id]
            identity = hashlib.sha256((prepared.execution_id + ":" + (parser.turn.thread_id or "no-thread")).encode()).hexdigest()
            _persist_usage_observations(store, task_id, [{
                "observation_id": f"usage-{self.KIND}-" + hashlib.sha256((identity + model).encode()).hexdigest(),
                "execution_id": prepared.execution_id,
                "role": "executor", "model_id": model, "provider_id": self.PROVIDER_ID,
                # Turn totals belong to one model; with several observed models they stay UNKNOWN.
                "source_kind": "native_summary" if counters is not None and len(models) == 1 else "assistant_message",
                "source_id": f"{self.KIND}-turn-" + identity,
                # CLI tokens do not provide reasoning/cache-write or dollar cost.
                "status": "PARTIAL" if counters is not None and len(models) == 1 else "UNKNOWN",
                **(metrics if len(models) == 1 else {}),
            } for model in models])
            return counters
        resolution = self._binding_resolution
        pool_route = None
        if self.KIND == "codex" and resolution is not None and self.gateway_base:
            from .model_availability import codex_pool_no_match_classification
            pool_route = codex_pool_no_match_classification(
                binding_ref=resolution.binding_ref,
                model_id=self._model_id,
                connection_id=resolution.connection_id,
                base_url=self.gateway_base,
                auth_method=resolution.auth_method,
            )

        stop = parser.desktop_stop = getattr(store, "desktop_stop", None)
        try:
            try:
                code = self._stream(prepared, prompt, parser)
            finally:
                if stop is not None and hasattr(store, "finish_desktop_stream"):
                    store.finish_desktop_stream(stop)
            if isinstance(code, dict) and "checkpoint_id" in code:
                persist_unknown_usage()
                return ExecutorResult(False, -1, "", "", "", workspace=str(prepared.worktree),
                    execution_id=prepared.execution_id, quota_pause=code,
                    failure_classification="quota_paused" if code["state"] == "PAUSED" else "quota_checkpoint_failed")
            if stop is not None and stop.is_set():
                raise CodexProtocolError("desktop_stopped")
            turn = parser.finish()
            if code != 0 or turn.failed:
                raise CodexProtocolError(turn.failure_classification or self._e("process_failed"))
            if turn.tool_launch_failed:
                # The model may finish its turn after a Windows sandbox helper
                # failure. Patch hygiene cannot convert that into a successful
                # executor result or an eligible READY_FOR_REVIEW Task.
                raise CodexProtocolError(self._e("tool_launch_failed"))
            self._verify_workspace(prepared.worktree, prepared.base_sha)
        except (ExecutorRuntimeError, OSError) as exc:
            persist_unknown_usage()
            classification = (
                str(exc) if isinstance(exc, ExecutorRuntimeError)
                else (self._e("process_start_failed") if getattr(exc, "pre_prompt", False) else self._e("process_failed"))
            )
            if pool_route and classification == "codex_turn_failed" and parser.turn.terminal_pool_no_match:
                classification = pool_route
            detail = re.sub(r"\[dispatch_phase=[^\]]*\]", "[dispatch_phase_redacted]", parser.turn.failure_detail)
            error = classification if not detail else f"{classification}: {detail}"
            return ExecutorResult(False, -1, "", "", "", error=error,
                workspace=str(prepared.worktree), execution_id=prepared.execution_id,
                process_exit_code=code, failure_classification=classification,
                failure_reset_at=parser.turn.failure_reset_at)
        recorded_counters = persist_unknown_usage()
        completed_usage = turn.usage
        if usage_deducted and recorded_counters is not None and self.KIND == "codex":
            # Keep EXECUTOR_COMPLETED.metadata.token_usage aligned with the deducted delta
            # so usage_ledger fallback never double-counts resumed Codex sessions.
            completed_usage = {
                "input_tokens": int(recorded_counters["input"] or 0) + int(recorded_counters["cache_read"] or 0),
                "cached_input_tokens": int(recorded_counters["cache_read"] or 0),
                "output_tokens": int(recorded_counters["output"] or 0),
                **({"reasoning_output_tokens": int(recorded_counters["reasoning"])}
                   if recorded_counters.get("reasoning") is not None else {}),
            }
        normalize_executor_line_endings(
            prepared.worktree,
            prepared.base_sha,
            task_id=task_id,
            execution_id=prepared.execution_id,
            role=role_context.role,
            executor_kind=self.KIND,
            event_callback=event_callback,
        )
        exit_code, summary, digest = LocalValidationRunner().run(task_id=task_id, command_id="git_diff_check", cwd=str(prepared.worktree))
        changed_files = [f for f in _collect_final_product_files(prepared.worktree)
                         if not _is_task_temp(f["path"])]
        # git diff --check returns zero for an unchanged worktree. That proves
        # only patch hygiene, not that an implementation task produced work.
        # An empty result must never be promoted to READY_FOR_REVIEW for
        # code-change tasks; explicit read-only analysis requests with a
        # complete reply and clean workspace pass cleanly instead.
        no_product_changes = exit_code == 0 and not changed_files
        read_only_pass = (
            no_product_changes
            and is_read_only_analysis_request(getattr(task, "title", ""))
            and bool((turn.final_text or "").strip())
        )
        _emit(event_callback, task_id, {"type": "EXECUTOR_COMPLETED", "title": f"{self.LABEL} response",
            "description": public_text(turn.final_text), "metadata": {"executor_kind": self.KIND,
                "final_text": turn.final_text, "usage_status": "observed_tokens" if completed_usage is not None else "unknown",
                "token_usage": completed_usage, "cost_status": "unknown", "process_exit_code": code,
                **({"read_only_analysis": True} if read_only_pass else {}),
                **({"codex_pool_route": pool_route, "execution_id": prepared.execution_id} if pool_route else {}),
                **({"prior_session_usage_deducted": True} if usage_deducted else {}),
                **({"cumulative_usage_underflow": True} if usage_underflow else {}),
                # The agent's own session id is the only key that can join this
                # attempt to its upstream requests (Magpie reports the same id).
                **({"agent_session_id": turn.thread_id} if turn.thread_id else {}),
                **_reported_models(turn.models, self.KIND, self._model_id),
                **({"rate_limits": turn.rate_limits} if turn.rate_limits else {}),
                **({"cli_reported_cost_usd": turn.reported_cost_usd}
                   if turn.reported_cost_usd is not None else {})}})
        missing_changes = no_product_changes and not read_only_pass
        return ExecutorResult(exit_code == 0 and not missing_changes, exit_code,
            "git_diff_check", digest,
            ("Read-only analysis completed with no workspace modifications."
             if read_only_pass else
             "No product changes were produced; patch hygiene is not functional acceptance."
             if missing_changes else summary),
            changed_files=changed_files, workspace=str(prepared.worktree),
            execution_id=prepared.execution_id, process_exit_code=code,
            failure_classification=(self._e("no_product_changes") if missing_changes
                                    else ("" if exit_code == 0 else "patch_hygiene_failed")))

    def enforces_read_only_review(self):
        # Subclasses have different permission semantics and must opt in explicitly.
        return self.KIND == "codex" and self._sandbox == "read-only"

    def _review_failure(self, raw_cls: str, detail: str) -> ExecutorRuntimeError:
        """Map a native review failure to its typed cause while keeping redacted detail (#1943)."""
        from .model_availability import (MODEL_REFUSAL_MARKERS, availability_error,
                                         model_refusal_error, no_credits_error,
                                         provider_rate_limit_reply)
        from .model_review import _redact_review_text

        # Classify only fresh terminal evidence before applying the persistence cap,
        # and never persist stale Earlier diagnostic text that could poison routing replay.
        raw_terminal = detail.split("\nEarlier diagnostic:", 1)[0].strip() if detail else ""
        if raw_terminal.startswith("Terminal:"):
            raw_terminal = raw_terminal[len("Terminal:"):].strip()
        classify_limit = max(len(raw_terminal.encode("utf-8", errors="replace")), 500) if raw_terminal else 0
        terminal_detail = _redact_review_text(raw_terminal, classify_limit) if raw_terminal else ""
        safe_detail = _redact_review_text(raw_terminal, 300) if raw_terminal else ""

        code_name = "model_review_process_failed"
        limit_cls = f"{self.KIND}_usage_limit"
        if raw_cls == limit_cls or raw_cls.endswith(":api_error_429"):
            code_name = limit_cls
        elif raw_cls == "quota_exhausted":
            code_name = "quota_exhausted"
        elif raw_cls.startswith("MODEL_UNAVAILABLE"):
            code_name = raw_cls
        elif terminal_detail and (
            provider_rate_limit_reply(terminal_detail)
            or bool(re.search(r"(?i)\bapi\s+error\s*:\s*429\b|\brate_limit_error\b", terminal_detail))
        ):
            code_name = limit_cls
        elif terminal_detail and no_credits_error(terminal_detail):
            code_name = "quota_exhausted"
        elif terminal_detail:
            marker = model_refusal_error(terminal_detail) or next(
                (m.replace(" ", "_") for m in MODEL_REFUSAL_MARKERS
                 if m in terminal_detail.lower() or m.replace(" ", "_") in terminal_detail.lower()),
                None,
            )
            if not marker and any(tok in raw_cls for tok in ("api_error_400", "api_error_404")):
                marker = availability_error(terminal_detail)
            if marker:
                code_name = f"MODEL_UNAVAILABLE:{marker}"
        if code_name == "quota_exhausted" and terminal_detail and no_credits_error(terminal_detail) and not no_credits_error(safe_detail):
            safe_detail = _redact_review_text(f"402 Insufficient credits: {raw_terminal}", 300)
        err = ExecutorRuntimeError(code_name)
        if safe_detail:
            err.failure_detail = safe_detail
        return err

    def execute_review_prepared(self, prepared, store, *, task_id, prompt):
        """Run only the reviewer with native sandbox enforcement and external scratch."""
        entered_stream = False
        try:
            if not self.enforces_read_only_review():
                raise ExecutorRuntimeError("model_review_sandbox_unsupported")
            if (prepared.execution_id != f"exec-{task_id}" or prepared.worktree.name != task_id
                    or prepared.executor_kind != self.KIND):
                raise ExecutorRuntimeError("model_review_prepared_identity_mismatch")
            self._verify_workspace(prepared.worktree, prepared.base_sha)
            if any((prepared.worktree / relative).exists() for relative in self.PROJECT_CONFIG):
                raise ExecutorRuntimeError("codex_project_configuration_unapproved")
            if self._binding_resolution is None:
                raise ExecutorRuntimeError("review_not_independent")
            parser = self._parser(None)
            with tempfile.TemporaryDirectory(prefix="nerelan-review-") as runtime:
                runtime_path = Path(runtime).resolve()
                if runtime_path == prepared.worktree or prepared.worktree in runtime_path.parents:
                    raise ExecutorRuntimeError("model_review_runtime_inside_product")
                entered_stream = True
                code = self._stream(prepared, prompt, parser, runtime_path=runtime_path)
                turn = parser.finish()
        except Exception as exc:
            if not entered_stream:
                try:
                    exc.pre_prompt = True
                except (AttributeError, TypeError):
                    pass
            raise
        if code != 0 or turn.failed or turn.tool_launch_failed:
            if turn.failed and not turn.tool_launch_failed:
                detail = (turn.terminal_failure_detail
                          if turn.terminal_failure_detail or "\nEarlier diagnostic:" in turn.failure_detail
                          else turn.failure_detail)
                raw_cls = turn.failure_classification
            else:
                detail = ""
                raw_cls = ""
            raise self._review_failure(raw_cls, detail)
        self._verify_workspace(prepared.worktree, prepared.base_sha)
        if not turn.thread_id:
            raise ExecutorRuntimeError("review_not_independent")
        # codex-cli 0.163+ `--json` stream omits explicit `model` on turn events
        # when running under host-locked `--ignore-user-config --model <id> -c model_provider="openai"`
        # with `.codex/config.toml` absent. Subclasses (like Claude Code) must still report models.
        actual_models = list(turn.models)
        if not actual_models:
            if self.KIND != "codex" or not self._model_id:
                raise ExecutorRuntimeError("review_not_independent")
            actual_models = [self._model_id]
        model_source = "transport_stream" if turn.models else "host_locked_cli_flag"
        identity = hashlib.sha256((prepared.execution_id + ":" + turn.thread_id).encode()).hexdigest()
        from .usage_ledger import _native
        counters = _native(turn.usage, self.KIND) if turn.usage else None
        usage_metrics = {} if counters is None else {
            "input_units": counters["input"],
            "output_units": counters["output"],
            "cache_read_units": counters["cache_read"],
            "cache_write_units": counters["cache_write"],
            "reasoning_units": counters["reasoning"],
        }
        single_model = len(actual_models) == 1
        try:
            _persist_usage_observations(store, task_id, [{
                "observation_id": "usage-review-" + hashlib.sha256((identity + model).encode()).hexdigest(),
                "execution_id": prepared.execution_id, "role": "reviewer",
                "model_id": model, "provider_id": self.PROVIDER_ID,
                "source_kind": "native_summary" if counters is not None and single_model else "assistant_message",
                "source_id": "review-turn-" + identity,
                "status": "PARTIAL" if counters is not None and single_model else "UNKNOWN",
                **(usage_metrics if single_model else {}),
            } for model in actual_models])
        except Exception as exc:
            from .model_review import CompletionUnknown
            from .run_store import TaskStoreError
            cause = (str(exc).split(":", 1)[0]
                     if isinstance(exc, (TaskStoreError, ExecutorRuntimeError))
                     else type(exc).__name__)
            raise CompletionUnknown(
                f"model_review_completion_unknown:response_unsaved: native reviewer call "
                f"{prepared.execution_id} completed but usage persistence failed ({cause}); "
                "journal stays PENDING, not replayed, reconcile manually"
            ) from exc
        result = {"response": turn.final_text, "actual_models": actual_models,
                  "model_source": model_source,
                  "request_id": turn.thread_id, "execution_id": prepared.execution_id,
                  "binding_ref": self._binding_resolution.binding_ref,
                  "quota_observations": turn.rate_limits}
        if turn.final_text_raw_bytes is not None:
            result["response_raw_bytes"] = turn.final_text_raw_bytes
        if turn.final_text_raw_digest:
            result["response_raw_digest"] = turn.final_text_raw_digest
        if turn.final_text_truncated:
            result["response_truncated"] = True
        return result

    def _stream(self, prepared, prompt, parser, *, runtime_path=None):
        """Run the child CLI, retrying a transient Windows sandbox 1326 launch failure before session start."""
        for attempt in range(_SANDBOX_1326_MAX_RETRIES + 1):
            if getattr(parser, "desktop_stop", None) is not None and parser.desktop_stop.is_set():
                raise CodexProtocolError("desktop_stopped")
            code, stderr_tail, saw_stdout = self._stream_once(prepared, prompt, parser, runtime_path=runtime_path)
            if isinstance(code, dict) or code == 0:
                return code
            # Only retry if the child CLI never started a session or emitted any output/progress
            # (zero model calls, zero workspace mutation) and stderr proves a 1326 launch error.
            has_pending_stdout = (
                saw_stdout
                or int(getattr(parser, "progress_seq", 0)) > 0
                or bool(bytes(getattr(parser, "_buffer", b"")).strip())
                or bool(getattr(parser, "_discarding", False))
                or int(getattr(parser, "_discarded_bytes", 0)) > 0
            )
            if (not getattr(parser.turn, "thread_id", "")
                    and getattr(parser, "_events", 0) == 0
                    and not has_pending_stdout
                    and _is_transient_sandbox_1326(stderr_tail)):
                if attempt < _SANDBOX_1326_MAX_RETRIES:
                    time.sleep(_SANDBOX_1326_BACKOFF_SECONDS[min(attempt, len(_SANDBOX_1326_BACKOFF_SECONDS) - 1)])
                    continue
                err = ExecutorRuntimeError(self._e("process_start_failed"))
                err.pre_prompt = True
                raise err
            return code
        return code

    def _stream_once(self, prepared, prompt, parser, *, runtime_path=None):
        from .functional_validation import ProcessCleanupUnconfirmed, _terminate
        from .native_quota import QuotaBoundary, stop_and_confirm
        launched = False
        job = None
        try:
            environment = _task_temp_env(runtime_path or prepared.worktree, self._child_env())
            job = _new_job()
            try:
                proc = self._process_factory(self._argv(prepared),
                    cwd=str(prepared.worktree), env=environment, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
                    start_new_session=os.name != "nt",
                    creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW | 4) if job else 0)
                if job:
                    try:
                        job.attach_and_resume(proc)
                    except BaseException:
                        job.close()
                        job = None
                        try:
                            if proc.poll() is None:
                                proc.kill()
                            proc.wait(timeout=5)
                        except (OSError, subprocess.TimeoutExpired) as cleanup_error:
                            raise ProcessCleanupUnconfirmed(
                                f"process {proc.pid} not confirmed stopped after attach failure") from cleanup_error
                        raise
                launched = True
            except BaseException:
                if job:
                    job.close()
                raise
        except Exception as exc:
            if not launched and not isinstance(exc, ProcessCleanupUnconfirmed):
                try:
                    exc.pre_prompt = True
                except (AttributeError, TypeError):
                    pass
            raise
        packets = queue.Queue(maxsize=16)
        stopping = threading.Event()
        def send(packet):
            while not stopping.is_set():
                try:
                    packets.put(packet, timeout=0.1)
                    return
                except queue.Full:
                    pass
        def read(pipe, channel):
            try:
                while not stopping.is_set():
                    chunk = pipe.read1(4096) if hasattr(pipe, "read1") else pipe.read(4096)
                    if not chunk:
                        break
                    send((channel, chunk))
            except (OSError, ValueError):
                send(("reader_error", b""))
            finally:
                send((channel, None))
        readers = [threading.Thread(target=read, args=(proc.stdout, "out"), daemon=True),
                   threading.Thread(target=read, args=(proc.stderr, "err"), daemon=True)]
        def write_prompt():
            try:
                proc.stdin.write(prompt.encode())
                proc.stdin.flush()
                if getattr(proc, "supports_quota_checkpoint", False) is not True:
                    proc.stdin.close()
            except (OSError, ValueError):
                send(("writer_error", b""))
        readers.append(threading.Thread(target=write_prompt, daemon=True))
        for reader in readers:
            reader.start()
        deadline = time.monotonic() + self._timeout
        last_progress_at = time.monotonic()
        has_progress_seq = hasattr(parser, "progress_seq")
        last_progress_seq = getattr(parser, "progress_seq", 0) if has_progress_seq else 0
        finished = set()
        stderr_bytes = 0
        stderr_tail = bytearray()
        saw_stdout = False
        quota_boundary = False
        job_drained = False
        try:
            while len(finished) < 2:
                if getattr(parser, "desktop_stop", None) is not None and parser.desktop_stop.is_set():
                    # The finally block must still confirm termination of the entire owned job.
                    raise CodexProtocolError("desktop_stopped")
                now = time.monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    raise CodexProtocolError(self._e("timeout"))
                stall_remaining = (self._stall_seconds - (now - last_progress_at)
                                   if self._stall_seconds is not None else None)
                if stall_remaining is not None and stall_remaining <= 0:
                    raise CodexProtocolError("executor_stalled")
                wait_for = min(remaining, stall_remaining, 0.1) if stall_remaining is not None else min(remaining, 0.1)
                try:
                    channel, chunk = packets.get(timeout=max(0.001, wait_for))
                except queue.Empty:
                    # Windows helpers can inherit both pipes and outlive codex.exe.
                    # Once the CLI exits, release only its owned descendants, then
                    # drain the readers as usual. Exit alone never completes a turn.
                    if job is not None and self.KIND == "codex" and not job_drained and proc.poll() is not None:
                        try:
                            job_drained = stop_and_confirm(proc, job)
                        except (OSError, subprocess.SubprocessError) as exc:
                            raise ProcessCleanupUnconfirmed("Codex job cleanup failed") from exc
                        if not job_drained:
                            raise ProcessCleanupUnconfirmed("Codex job still active after exit")
                    continue
                if channel == "reader_error":
                    raise CodexProtocolError(self._e("stream_read_failed"))
                if channel == "writer_error":
                    raise CodexProtocolError(self._e("stdin_write_failed"))
                if chunk is None:
                    finished.add(channel)
                elif channel == "out":
                    if chunk.strip():
                        saw_stdout = True
                    parser.feed(chunk)
                    if has_progress_seq:
                        seq = getattr(parser, "progress_seq", 0)
                        if seq > last_progress_seq:
                            last_progress_seq = seq
                            last_progress_at = time.monotonic()
                    elif chunk.strip():
                        last_progress_at = time.monotonic()
                else:
                    stderr_bytes += len(chunk)
                    if stderr_bytes > 256 * 1024:
                        raise CodexProtocolError(self._e("stderr_limit_exceeded"))
                    stderr_tail.extend(chunk)
                    if len(stderr_tail) > 2048:
                        del stderr_tail[:-2048]
            stop = getattr(parser, "desktop_stop", None)
            while True:
                if stop is not None and stop.is_set():
                    raise CodexProtocolError("desktop_stopped")
                remaining = max(0.001, deadline - time.monotonic())
                try:
                    code = proc.wait(timeout=min(0.1, remaining) if stop is not None else remaining)
                    return code, bytes(stderr_tail), saw_stdout
                except subprocess.TimeoutExpired as exc:
                    if stop is None or time.monotonic() >= deadline:
                        raise CodexProtocolError(self._e("timeout")) from exc
        except QuotaBoundary:
            quota_boundary = True
            return parser.native_quota.finish(proc, job, parser, prompt), bytes(stderr_tail), saw_stdout
        finally:
            stopping.set()
            # Close only this owned process tree, including surviving tool children.
            try:
                _terminate(proc, job)
            except (OSError, subprocess.SubprocessError):
                if not quota_boundary:
                    raise
                # The quota result already records unconfirmed stop as FAILED;
                # never replace it with a generic timeout or claim saved bytes.
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                pipe.close()
            for reader in readers:
                reader.join(timeout=1)
