"""Benign relocation of temporary linked worktrees at Save boundaries."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from reverse_agent.platform_v1 import delivery_intent as intent, local_delivery as ld
from reverse_agent.platform_v1.run_store import TaskStore
from tests.platform_v1.test_multiproject_local_delivery import _git, _init_repo


def test_registered_linked_checkout_binds_own_gitdir(tmp_path):
    source = _init_repo(tmp_path / "source")
    registered, wt = tmp_path / "registered", tmp_path / "wt"
    for path in (registered, wt):
        _git(["worktree", "add", "--detach", str(path), "HEAD"], source)

    def directory(path):
        return str(path), path.stat().st_dev, path.stat().st_ino

    common = (source / ".git").resolve()
    task_dir = Path(_git(["rev-parse", "--absolute-git-dir"], wt)).resolve()
    repo_dir = Path(_git(["rev-parse", "--absolute-git-dir"], registered)).resolve()
    paths = (registered.resolve(), wt.resolve(), common, task_dir)
    old = intent._digest(["registered", *map(directory, paths)])
    bound = ld._location_digest(registered.resolve(), wt.resolve(), lambda: "registered")
    assert bound != old
    assert bound == intent._digest(["registered", *map(directory, (*paths, repo_dir))])
    assert ld._location_digest(source.resolve(), wt.resolve(), lambda: "main") == intent._digest(
        ["main", *map(directory, (source.resolve(), wt.resolve(), common, task_dir))])


@pytest.mark.parametrize("boundary", ["relative", "publish", "reset", "branch", "patch", "manifest"])
def test_worktree_relocation(tmp_path, monkeypatch, boundary):
    repo = _init_repo(tmp_path / "repo")
    wt = tmp_path / "wt"
    args = ["worktree", "add", "--detach"]
    if boundary == "relative":
        help_result = subprocess.run(
            ["git", "worktree", "add", "-h"], cwd=repo, env={**os.environ, "LC_ALL": "C"},
            capture_output=True, timeout=10,
        )
        # Git 2.52 exits 129 for help, while 2.56 exits 0.
        assert help_result.returncode in (0, 129) and not help_result.stderr, help_result
        usage = help_result.stdout
        assert usage.startswith(b"usage: git worktree add "), usage
        assert b"--detach" in usage and b"--checkout" in usage, usage
        if b"--relative-paths" not in usage.replace(b"--[no-]", b"--").split():
            pytest.skip("git worktree add does not support --relative-paths")
        args.append("--relative-paths")
    _git([*args, str(wt), "HEAD"], repo)
    if boundary == "relative":
        metadata = Path(_git(["rev-parse", "--absolute-git-dir"], wt))
        assert not Path((metadata / "gitdir").read_text(encoding="utf8").strip()).is_absolute()
    (wt / "ANSWER").write_bytes(b"saved content\n")
    store = TaskStore(tmp_path / "tasks.db")
    task = store.create_task(title="fixture", repository="local/demo", executor_kind="deterministic_fixture")
    branch = ld._default_delivery_branch(task.id, task.id)
    output = tmp_path / "exports"
    publish, run, write = ld._publish_detached, ld._run_git, ld._atomic_write_bytes
    seen, replacement = [], []

    def snapshot():
        gd = Path(_git(["rev-parse", "--absolute-git-dir"], wt))
        return ((gd / "HEAD").read_bytes(), (gd / "index").read_bytes(), (wt / "ANSWER").read_bytes(),
                _git(["show-ref"], repo), {x.name: x.read_bytes() for x in output.rglob("*") if x.is_file()})

    def relocate():
        sha = _git(["rev-parse", "HEAD"], wt)
        _git(["worktree", "move", str(wt), str(tmp_path / "previous")], repo)
        _git(["worktree", "add", "--detach", str(wt), sha], repo)
        (wt / "ANSWER").write_bytes(b"new staging\n")
        _git(["add", "ANSWER"], wt)
        replacement.append(snapshot())

    def published(root, old, new):
        result = publish(root, old, new)
        assert not result
        seen.append(new)
        if boundary == "publish":
            relocate()
        return result

    def ran(args, **kwargs):
        result = run(args, **kwargs)
        if ((boundary == "reset" and args[:2] == ["--literal-pathspecs", "reset"])
                or (boundary == "branch" and args[:2] == ["update-ref", "--no-deref"])):
            assert not result.returncode
            relocate()
        return result

    def wrote(path, content):
        write(path, content)
        if ((boundary == "patch" and path.suffix == ".patch")
                or (boundary == "manifest" and path.suffix == ".json")):
            relocate()

    monkeypatch.setattr(ld, "_publish_detached", published)
    monkeypatch.setattr(ld, "_run_git", ran)
    monkeypatch.setattr(ld, "_atomic_write_bytes", wrote)
    try:
        result = ld.deliver_local_workspace(store, task_id=task.id, goal_id=task.id, worktree_path=wt,
            repo_dir=repo, delivery_root=output, validation_commands=[[sys.executable, "-IB", "-c", "pass"]])
        if boundary == "relative":
            assert result.status == "DELIVERED", result.reason
            assert intent.state(store, task) == "RECORDED"
        else:
            assert len(replacement) == 1
            assert snapshot() == replacement[0]
            assert result.reason == "delivery_identity_changed"
            assert intent.inspect_publication(store, task)[0] == "HEAD_PUBLISHED"
            assert all(e["category"] != "LocalDelivery" for e in store.get_task(task.id).evidence_refs)
            if boundary in ("publish", "reset"):
                assert not _git(["branch", "--list", branch], repo)
        assert len(seen) == 1
    finally:
        store._conn.close()
