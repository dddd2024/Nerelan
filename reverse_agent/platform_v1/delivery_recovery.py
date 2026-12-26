"""Explicit completion of a previously published, checked local commit."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import tempfile
import time

from . import delivery_intent as di
from . import local_delivery as ld
from .delivery_writer import pending_writer, _marker, _regular
from .local_delivery_status import delivery_status, _git
from .repository_workspace import load_project_workspaces, PROJECT_CHECKS
from .run_store import TaskStoreError


def _require(ok):
    if not ok:
        raise ValueError("delivery_recovery_unverified")


def _file(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_ino
             and not getattr(info, "st_file_attributes", 0) & 0x400)
    return path.read_bytes()


def install(path, content):
    """Never rename over an existing export, even on a partial retry."""
    path.parent.mkdir(exist_ok=True, parents=True)
    if _file(path) is None:
        stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
        tmp = Path(stream.name)
        try:
            with stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(tmp, path)
        finally:
            tmp.unlink()
    _require(_file(path) == content)


def recover(handler, task_id, body):
    prepare = {"action", "save_attempt_id"}
    confirm = prepare | {"confirm", "nonce", "binding"}
    if not (isinstance(body, dict) and body.get("save_attempt_id")
            and di.valid_request(body["save_attempt_id"], "")
            and ((body.get("action") == "prepare" and set(body) == prepare)
                 or (body.get("action") == "resume" and set(body) == confirm and body["confirm"] is True
                     and all(isinstance(body[k], str) and re.fullmatch("[a-f0-9]{64}", body[k])
                             for k in ("nonce", "binding"))))):
        return 400, {"error": "invalid_delivery_recovery"}
    try:
        with pending_writer(handler.store, task_id, recovery=True) as error:
            if error:
                return 409, {"error": error}
            return _locked(handler, task_id, body)
    except (OSError, RuntimeError, ValueError, TaskStoreError, subprocess.SubprocessError):
        return 409, {"error": "delivery_recovery_unverified"}


def _locked(handler, task_id, body):
    store = handler.store
    task = store.get_task(task_id)
    stage, doc = di.inspect_publication(store, task)
    _require(doc and doc.get("attempt_id") == body["save_attempt_id"]
             and task.status in ("READY_FOR_REVIEW", "COMPLETED"))
    key = di._digest(doc)
    request = di._digest([key, body])
    result = {"status": "DELIVERED", "commit_sha": doc["candidate"]}
    if stage == "RECORDED":
        # Lost acknowledgement. No validation, Git, or artifact work.
        rows = [e for e in task.evidence_refs if e.get("category") == "LocalDelivery"]
        _require(body["action"] == "resume" and len(rows) == 1
                 and json.loads(rows[0]["detail"]).get("recovery_request") == request)
        return 200, result
    _require(stage == "HEAD_PUBLISHED")
    challenges = handler.delivery_confirmations
    if body["action"] == "resume":
        challenge = challenges.get(task_id)
        _require(challenge and challenge[:2] == (body["nonce"], body["binding"])
                 and time.monotonic() < challenge[2])
        del challenges[task_id]
    marker = _marker(store, task_id)
    locked = marker.lstat()
    _require(_regular(locked))
    registry = Path(handler._project_registry_path())
    root = handler._resolve_workspace_root()
    wt = (root / task_id).resolve(strict=True)
    entry = load_project_workspaces(registry).get(task.repository)
    _require(entry and entry.mode == "local" and root in wt.parents)
    repo = entry.repo_dir.resolve(strict=True)
    goal = doc["goal_id"]
    out = registry.parent / "deliveries"
    folder = out / goal
    patch = folder / (task_id + ".patch")
    manifest = folder / (task_id + ".manifest.json")
    profile = entry.validation_profile
    app = ""
    if profile == "offline_html" and goal != task_id:
        linked = handler.control_store.get_goal(goal)
        app = "\n".join((linked.objective, *linked.acceptance_criteria))
    commands = [tuple(str(x) for x in cmd if str(x).strip()) for cmd in entry.validation_commands or ()]
    commands = [cmd for cmd in commands if cmd]
    if profile:
        _require(not commands and profile in PROJECT_CHECKS)
        commands = [(PROJECT_CHECKS[profile],)]
    _require(commands and di._digest([commands, profile, app, False, 300, str(out.resolve())]) == doc["policy"])
    registration = str(registry.resolve(strict=True)), task.repository, entry.mode

    def inspect(target=None):
        latest = marker.lstat()
        _require(_regular(latest) and os.path.samestat(locked, latest)
                 and _marker(store, task_id) == marker)
        current = store.get_task(task_id, event_limit=0)
        _require(current.status == task.status and di.inspect_publication(store, current) == (stage, doc))
        status = delivery_status(store, handler.control_store, current, registry, root)
        _require(status["state"] == "CANDIDATE_HEAD" and (not target or status["target"] == target)
                 and ld._automatic_commit_supported(wt)
                 and load_project_workspaces(registry).get(task.repository) == entry)
        _require(folder.resolve() == registry.parent.resolve() / "deliveries" / goal)
        if profile == "offline_html" and goal != task_id:
            linked = handler.control_store.get_goal(goal)
            _require(app == "\n".join((linked.objective, *linked.acceptance_criteria)))
        _require(b"branch " + doc["ref"].encode() not in
                 _git(wt, "worktree", "list", "--porcelain", "-z").split(b"\0"))
        _require(not _git(wt, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                          "--ignore-submodules=none"))
        index = Path(_git(wt, "rev-parse", "--absolute-git-dir").rstrip(b"\n").decode()) / "index"
        return status, hashlib.sha256(index.read_bytes()).hexdigest()

    status, index_digest = inspect()
    _require(_file(manifest) is None)
    expected = _git(wt, "format-patch", "-1", doc["candidate"], "--stdout")
    original = _file(patch)
    _require(expected and (original is None or (status["target"] == "MATCH" and original == expected)))
    binding = di._digest([key, task.status, status, index_digest, hashlib.sha256(expected).hexdigest(),
                          original is not None])
    if body["action"] == "prepare":
        nonce = secrets.token_hex(32)
        challenges[task_id] = (nonce, binding, time.monotonic() + 120)
        return 200, {"state": "CONFIRM_REQUIRED", "nonce": nonce, "binding": binding}
    _require(body["binding"] == binding)

    def verify(published=False):
        _, digest = inspect("MATCH" if published else status["target"])
        _require(digest == index_digest)
        if not published:
            _require(_file(patch) == original and _file(manifest) is None)

    outcome = ld._deliver_local_locked(
        store, writer=doc["writer"], task_id=task_id, goal_id=goal, worktree_path=wt,
        repo_dir=repo, delivery_root=out, validation_commands=entry.validation_commands or (),
        validation_profile=profile, app_request=app, target_branch=doc["ref"].removeprefix("refs/heads/"),
        save_attempt_id=doc["attempt_id"], after_not_updated=doc["previous"],
        registration_identity=lambda: registration, allow_unvalidated=False,
        recovery=(key, request, verify, expected))
    if outcome.status != "DELIVERED":
        return 409, {"error": outcome.reason}
    return 200, result
