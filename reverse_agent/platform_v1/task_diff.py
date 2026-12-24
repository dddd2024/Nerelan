"""Bounded line previews for a file already recorded on a finished task."""
from __future__ import annotations

import codecs
from difflib import unified_diff
import ntpath
import os
from pathlib import Path
import re
import stat
import subprocess

from reverse_agent.executor_neutral.core import artifact_path_rule, _is_reparse_point
from .codex_protocol import public_text
from .functional_validation import prepared_base
from .local_delivery import _git_common_dir
from .local_versions import _saved_version
from .repository_workspace import resolve_repository_workspace
from .workspace_drift import _git_bytes, _resolve_git_root

MAX_BYTES = 512 * 1024
MAX_LINES = 5000
MAX_PREVIEW_LINES = 1500
MAX_PREVIEW_BYTES = 160 * 1024
_PRIVATE = re.compile(r"(?i)(?:^|/)(?:\.git|\.env(?:\..*)?|\.npmrc|\.netrc|\.pypirc|\.ssh|id_(?:rsa|ed25519)|"
                      r"[^/]*(?:credential|password|secret|private.key)[^/]*|[^/]*\.(?:key|pem|p12|pfx|sqlite3?|db))(?:$|/)")
_KEY = re.compile(r"(?im)-----BEGIN [^\n]*PRIVATE KEY|(?:password|passwd|credential|authorization|api[_-]?key|"
                  r"access[_-]?token|secret|cookie)[\"']?\s*[:=]")


class _Unavailable(ValueError):
    pass


def display_path(raw: str) -> str:
    """Older Git collectors stored C-quoted UTF-8 names instead of -z records."""
    if raw.startswith('"') and raw.endswith('"') and re.search(r"\\[0-7]{3}", raw):
        try:
            return codecs.escape_decode(raw[1:-1].encode("ascii"))[0].decode("utf-8")
        except (ValueError, UnicodeError):
            pass
    return raw


def _blob(root: Path, revision: str, name: str) -> bytes:
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("revision")
    row = _git_bytes(root, "--literal-pathspecs", "ls-tree", "-z", "-l", revision, "--", name)
    if not row:
        return b""
    metadata, path = row.removesuffix(b"\0").split(b"\t", 1)
    mode, kind, oid, size = metadata.split()
    if path.decode() != name or mode not in {b"100644", b"100755"} or kind != b"blob":
        raise _Unavailable("unsupported")
    if int(size) > MAX_BYTES:
        raise _Unavailable("too_large")
    return _git_bytes(root, "cat-file", "blob", oid.decode("ascii"))


def _working_file(root: Path, name: str) -> bytes:
    path = root
    try:
        for part in name.split("/"):
            path = path / part
            if _is_reparse_point(path):
                raise _Unavailable("unsupported")
        info = path.lstat()
    except FileNotFoundError:
        return b""  # Deleted in the task copy.
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not path.resolve().is_relative_to(root):
        raise _Unavailable("unsupported")
    if info.st_size > MAX_BYTES:
        raise _Unavailable("too_large")
    with path.open("rb") as stream:
        return stream.read(MAX_BYTES + 1)


def _lines(blob: bytes) -> list[str]:
    if len(blob) > MAX_BYTES or blob.count(b"\n") > MAX_LINES:
        raise _Unavailable("too_large")
    if b"\0" in blob:
        raise _Unavailable("binary")
    try:
        text = blob.decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise _Unavailable("binary") from exc
    if _KEY.search(text):
        raise _Unavailable("protected")
    if "\r" in text or len(text.splitlines()) > MAX_LINES:
        raise _Unavailable("unsupported")
    # Only LF separates source lines. Preserve the final newline distinction.
    lines = text.split("\n")
    return [line + "\n" for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])


def _preview(before: bytes, after: bytes) -> dict:
    result = []
    length = 0
    masked = False
    truncated = False
    for index, line in enumerate(unified_diff(_lines(before), _lines(after), n=3)):
        if index < 2:  # Never send a filesystem header or an absolute path.
            continue
        length += len(line.encode("utf-8"))
        if len(result) >= MAX_PREVIEW_LINES or length > MAX_PREVIEW_BYTES:
            truncated = True
            break
        # A leading +/- is diff syntax. Passing it into an email matcher
        # turns Python decorators such as +@pytest.mark into an address,
        # loses the marker and shifts all later line numbers.
        safe = line[:1] + public_text(line[1:], MAX_PREVIEW_BYTES)
        masked |= safe != line
        result.append(safe.rstrip("\n"))
        if not line.endswith("\n"):
            result.append("\\ No newline at end of file")
    return {"diff": "\n".join(result), "masked": masked, "truncated": truncated,
            "reason": "" if result or truncated else "no_text_change"}


def task_file_diff(task, index: int, registry: Path, workspace_root: Path) -> dict:
    """Read only the indexed task path. Never trust a browser path, ref or patch file."""
    name = display_path(task.changed_files[index]["path"])
    output = {"task_id": task.id, "path": name, "diff": "", "source": "", "reason": "unavailable"}
    try:
        from .local_drafts import draft_record
        draft = draft_record(task) if task.status in {"FAILED", "BLOCKED"} else None
        if not draft and task.status not in {"READY_FOR_REVIEW", "COMPLETED"}:
            raise _Unavailable("not_ready")
        if (artifact_path_rule(name) or "\\" in name or any(ntpath.isreserved(p) for p in name.split("/"))
                or _PRIVATE.search(name) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}", task.id)):
            raise _Unavailable("protected")
        if draft:
            from .repository_workspace import load_project_workspaces
            entry = load_project_workspaces(registry).get(task.repository)
            if not entry or entry.mode != "local" or name not in draft["paths"]:
                raise _Unavailable("unavailable")
            before = _blob(entry.repo_dir, draft["base_sha"], name)
            after = _blob(entry.repo_dir, draft["draft_tree"], name)
            output.update(source="draft", version=draft["draft_tree"])
        elif any(item.get("category") == "LocalDelivery" for item in task.evidence_refs):
            repo, saved = _saved_version(task, registry, "saved")
            base = _git_bytes(repo, "rev-parse", "--verify", saved + "^").decode().strip()
            before, after = _blob(repo, base, name), _blob(repo, saved, name)
            output.update(source="saved", version=saved)
        else:
            root = workspace_root.resolve(strict=True) / task.id
            if _is_reparse_point(root) or _resolve_git_root(root) != root:
                raise _Unavailable("unavailable")
            base = prepared_base(task, str(root))
            if not base or _git_bytes(root, "rev-parse", "--verify", "HEAD").decode().strip() != base:
                raise _Unavailable("workspace_changed")
            env = {**os.environ, "REVERSE_AGENT_PROJECT_REGISTRY": str(registry)}
            repo = resolve_repository_workspace(task.repository, environ=env).repo_dir.resolve(strict=True)
            common = _git_common_dir(root)
            if repo == root or common is None or common != _git_common_dir(repo):
                raise _Unavailable("unavailable")
            before, after = _blob(repo, base, name), _working_file(root, name)
            output.update(source="workspace", version=base)
        output.update(_preview(before, after))
    except _Unavailable as exc:
        output["reason"] = str(exc)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
        pass
    return output
