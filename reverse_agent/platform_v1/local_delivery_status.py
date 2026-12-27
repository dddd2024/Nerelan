"""Read-only Save observations. No observation grants permission to recover."""
import os
from pathlib import Path
import subprocess

from . import delivery_intent
from .run_store import TaskStoreError
from .local_delivery import _location_digest, _SAFE_SEGMENT
from .repository_workspace import (
    git_identity_environment, load_project_workspaces, resolve_repository_workspace,
)


def _git(root, *args, expect=0):
    env = git_identity_environment()
    env["GIT_NO_LAZY_FETCH"] = "1"
    result = subprocess.run(
        ["git", "--no-optional-locks", "--no-replace-objects", "--literal-pathspecs",
         "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
        cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=False,
    )
    absent = expect == 2 and result.stderr.strip() == b"error: reference does not exist"
    if result.returncode != expect or (result.stderr and not absent):
        raise ValueError("unavailable")
    return result.stdout


def delivery_status(store, control, task, registry, workspace):
    hold = {"state": "MANUAL_HOLD"}
    stage, intent = delivery_intent.inspect_publication(store, task)
    if stage in ("LEGACY", "RECORDED"):
        return {"state": stage}
    if stage not in ("NO_INTENT", "HEAD_PUBLISHED", "NOT_UPDATED", "UNCERTAIN"):
        return hold
    try:
        try:
            goal = control.goal_id_for_task(task.id)
        except TaskStoreError as exc:
            if str(exc) != f"goal_link_not_found:{task.id}":
                return hold
            goal = task.id
        if (task.status not in ("READY_FOR_REVIEW", "COMPLETED")
                or not _SAFE_SEGMENT.fullmatch(task.id) or not _SAFE_SEGMENT.fullmatch(goal)):
            return hold
        wt = (workspace / task.id).resolve(strict=True)
        if workspace not in wt.parents:
            return hold
        binding = resolve_repository_workspace(task.repository, environ={
            **os.environ, "REVERSE_AGENT_PROJECT_REGISTRY": str(registry),
        })
        entry = load_project_workspaces(registry).get(binding.repository)
        if (not entry or entry.mode != binding.mode or entry.repo_dir.resolve(strict=True) != binding.repo_dir):
            return hold
        registration = (str(registry.resolve(strict=True)), binding.repository, binding.mode)
        location = _location_digest(binding.repo_dir, wt, lambda: registration)
        _git(wt, "symbolic-ref", "-q", "HEAD", expect=1)
        head = _git(wt, "rev-parse", "--verify", "HEAD").strip().decode("ascii")
        subject = f"nerelan({goal}): deliver task {task.id}"
        if stage == "NO_INTENT":
            # Absence of a durable marker never proves no prior publication.
            title = _git(wt, "log", "-1", "--format=%s", head).rstrip(b"\n").decode()
            return {"state": "UNBOUND_HEAD" if title == subject else "NO_INTENT"}

        if intent.get("location") != location or intent["goal_id"] != goal:
            return hold
        old, candidate, ref = intent["old"], intent["candidate"], intent["ref"]
        _git(wt, "check-ref-format", ref)
        trailer = "Nerelan-Delivery-Branch: " + ref.removeprefix("refs/heads/")
        meta = _git(wt, "show", "-s", "--format=%T%n%P%n%B", candidate)
        if meta.rstrip(b"\n").decode() != f"{intent['tree']}\n{old}\n{subject}\n\n{trailer}":
            return hold
        if head == candidate and stage in ("HEAD_PUBLISHED", "UNCERTAIN"):
            observed = "CANDIDATE_HEAD"
        elif head == old and stage in ("NOT_UPDATED", "UNCERTAIN"):
            observed = "NOT_UPDATED" if stage == "NOT_UPDATED" else "OLD_HEAD_OBSERVED"
        else:
            return hold

        _git(wt, "symbolic-ref", "-q", ref, expect=1)
        found = _git(wt, "for-each-ref", "--format=%(refname) %(objectname)", ref)
        if found:
            if head != candidate or found != f"{ref} {candidate}\n".encode():
                return hold
            target = "MATCH"
        else:
            # Missing is distinct from lookup failure. Older Git may not
            # support --exists, in which case we cannot confirm absence.
            _git(wt, "show-ref", "--exists", ref, expect=2)
            target = "ABSENT"
        paths = _git(wt, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z",
                     "--no-renames", old, candidate, "--")
        if not paths.endswith(b"\0") or not paths[:-1]:
            return hold
        index = Path(_git(wt, "rev-parse", "--absolute-git-dir").rstrip(b"\n").decode()) / "index"
        if not index.is_file() or index.is_symlink():
            return hold
        _git(wt, "diff", "--cached", "--quiet", "--no-ext-diff", "--no-textconv",
             "--no-renames", "--ignore-submodules=none", head, "--", *paths[:-1].decode().split("\0"))
        if delivery_intent.inspect_publication(store, store.get_task(task.id, event_limit=0)) != (stage, intent):
            return hold
        # Scope is the publication facts only. No worktree, policy or
        # artifact attestation and no proof that the writer has stopped.
        return {"state": observed, "index": "MATCH", "target": target,
                "binding": "EXPLICIT" if intent["attempt_id"] else "IMPLICIT",
                "observation_digest": delivery_intent._digest([intent, stage, head, target, paths.hex()])}
    except (OSError, ValueError, RuntimeError, TaskStoreError, subprocess.SubprocessError):
        return hold
