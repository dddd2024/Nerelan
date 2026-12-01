"""Shared post-executor line-ending restoration for every native executor (#1830).

A native agent on Windows may write an LF file back through PowerShell text
cmdlets (``Set-Content``/``Out-File``) and turn every line into CRLF.  The diff
then shows the whole file as changed and hides the logical change.  Every
executor calls this one helper after the agent finishes and before validation
and artifact collection; the decision and the rewrite live in
``executor_neutral.core`` so OpenCode, Codex and Claude Code share one
deterministic rule.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .task_runtime import ExecutorCallback, ExecutorRuntimeError


EVENT_TYPE = "LINE_ENDINGS_NORMALIZED"
_MAX_DESCRIBED_FILES = 20


def normalize_executor_line_endings(
    repo: Path | str,
    base_commit: str,
    *,
    task_id: str,
    execution_id: str = "",
    role: str = "executor",
    executor_kind: str = "",
    event_callback: ExecutorCallback | None = None,
) -> tuple[str, ...]:
    """Restore LF in tracked, LF-at-base files the executor rewrote as CRLF.

    Files that were CRLF at base, new files, deletions and binary files are
    left alone.  A failure to inspect the worktree fails the attempt instead
    of silently recording an unreviewable whole-file diff.
    """
    from reverse_agent.executor_neutral.core import normalize_crlf_to_lf

    repo_path = Path(repo)
    # Synthetic unit tests may pass a plain non-git tmp_path; there are no tracked
    # git files at base_commit to inspect or restore outside a git worktree.
    if not (repo_path / ".git").exists():
        return ()

    try:
        normalized = normalize_crlf_to_lf(repo_path, base_commit)
    except (OSError, ValueError) as exc:
        raise ExecutorRuntimeError(f"line_ending_normalization_failed:{exc}") from None
    if not normalized or event_callback is None:
        return normalized
    described = list(normalized[:_MAX_DESCRIBED_FILES])
    description = "restored LF in %d file(s): %s" % (len(normalized), ", ".join(described))
    if len(normalized) > len(described):
        description += ", ..."
    event: dict[str, Any] = {
        "type": EVENT_TYPE,
        "title": "Line endings restored to LF",
        "description": description[:400],
        "metadata": {
            "execution_id": execution_id,
            "role": role,
            "executor_kind": executor_kind,
            "changed_file_count": len(normalized),
            "normalized_files": list(normalized),
        },
    }
    try:
        event_callback(task_id, event)
    except Exception:
        pass
    return normalized
