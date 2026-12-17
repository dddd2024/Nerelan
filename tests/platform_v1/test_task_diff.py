"""Read previews only through the existing task boundary, before and after delivery."""
import hashlib
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from reverse_agent.platform_v1.local_delivery import deliver_local_workspace
from reverse_agent.platform_v1.opencode_executor import _collect_changed_files
from reverse_agent.platform_v1.repository_workspace import register_project_workspace
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.task_diff import _preview, display_path, task_file_diff
from reverse_agent.platform_v1.task_runtime import ExecutorRouter
from reverse_agent.platform_v1.task_service import _handler_factory


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], encoding="utf-8").strip()


@pytest.fixture
def change(tmp_path, monkeypatch):
    registry = tmp_path / "project_workspaces.json"
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(registry))
    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "local@nerelan.invalid")
    git(repo, "config", "user.name", "Nerelan")
    git(repo, "config", "core.autocrlf", "false")
    (repo / "清单.txt").write_text("标题\n旧内容\n结束\n", encoding="utf8", newline="\n")
    (repo / "old.txt").write_bytes(b"remove me\n")
    git(repo, "add", "清单.txt", "old.txt")
    git(repo, "commit", "-m", "base")
    entry = register_project_workspace(registry, repository="local/demo", repo_dir=repo, mode="local",
        validation_commands=[[sys.executable, "-c", "from pathlib import Path; assert Path('new.txt').read_bytes() == b'hello'"]])
    store = TaskStore(tmp_path / "tasks.sqlite3")
    task = store.create_task(title="Change file", repository=entry.repository, executor_kind="deterministic_fixture")
    root = tmp_path / "tasks"
    wt = root / task.id
    git(repo, "worktree", "add", "--detach", str(wt), "HEAD")
    store.add_event(task.id, event_type="WORKSPACE_READY", title="ready", metadata={
        "base_sha": git(repo, "rev-parse", "HEAD"), "workspace": str(wt), "execution_id": task.execution_id,
    })
    (wt / "清单.txt").write_text("标题\n新内容\n结束\n", encoding="utf8", newline="\n")
    (wt / "new.txt").write_bytes(b"hello")
    (wt / "刚加入.py").write_bytes(b"print(42)\n")
    (wt / "old.txt").unlink()
    git(wt, "add", "--", "清单.txt", "刚加入.py")
    store.set_changed_files(task.id, _collect_changed_files(wt))
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
    try:
        yield store, task.id, registry, root, repo, entry
    finally:
        store._conn.close()


def test_authenticated_diff_tracks_the_saved_commit_without_reading_a_patch(change, tmp_path):
    store, tid, registry, root, repo, entry = change
    task = store.get_task(tid)
    paths = {item["path"]: i for i, item in enumerate(task.changed_files)}
    assert set(paths) == {"清单.txt", "new.txt", "old.txt", "刚加入.py"}
    assert task.changed_files[paths["old.txt"]]["status"] == "deleted"
    assert task.changed_files[paths["刚加入.py"]]["status"] == "added"
    wt = root / tid
    assert display_path(r'"\346\270\205\345\215\225.txt"') == "清单.txt"
    index = Path(git(wt, "rev-parse", "--absolute-git-dir")) / "index"
    def index_hash():
        return hashlib.sha256(index.read_bytes()).hexdigest()
    initial = index_hash()
    origin = "http://127.0.0.1:4173"
    handler = _handler_factory(store, ExecutorRouter(), workspace_root=str(root), allowed_origin=origin,
        local_client_session=type("Session", (), {"accepts": staticmethod(lambda s: s == "test")})())
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def get(subpath, cap="test"):
            req = Request(f"http://127.0.0.1:{server.server_port}/api/tasks/{tid}{subpath}",
                          headers={"Origin": origin, "X-Nerelan-Client-Capability": cap})
            try:
                with urlopen(req, timeout=15) as response:
                    return response.status, json.load(response)
            except HTTPError as exc:
                return exc.code, json.load(exc)
        try:
            route = "/changes/" + str(paths["清单.txt"])
            assert get(route, "")[0] == 401
            assert get(route + "?path=old.txt")[0] == 400
            assert get("/changes/99999")[0] == 404
            assert get("/changes/old.txt")[0] == 400
            assert "新内容" not in json.dumps(get("")[1], ensure_ascii=False)
            code, preview = get(route)
            assert code == 200 and preview["source"] == "workspace" and preview["path"] == "清单.txt"
            assert "-旧内容\n+新内容" in preview["diff"]
            assert get("/changes/" + str(paths["new.txt"]))[1]["diff"].startswith("@@ -0,0 +1 @@\n+hello")
            assert "-remove me" in get("/changes/" + str(paths["old.txt"]))[1]["diff"]
            assert index_hash() == initial
            result = deliver_local_workspace(store, task_id=tid, goal_id="goal-1", worktree_path=wt, repo_dir=repo,
                delivery_root=tmp_path / "delivery", validation_commands=entry.validation_commands)
            assert result.status == "DELIVERED", result
            (wt / "清单.txt").write_bytes(b"later")
            Path(result.patch_path).write_bytes(b"not the saved diff")
            code, saved = get(route)
            assert code == 200 and saved["source"] == "saved" and saved["version"] == result.commit_sha
            assert saved["diff"] == preview["diff"]
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_read_refuses_unlinked_paths_or_moved_worktree(change):
    store, tid, registry, root, repo, _ = change
    def preview(path):
        store.set_changed_files(tid, [{"path": path, "status": "modified"}])
        return task_file_diff(store.get_task(tid), 0, registry, root)
    for name in ("../other", ".git/config", ".env", "id_rsa", "test.pem", ".ssh/config"):
        assert preview(name)["reason"] == "protected"
    (root / tid / "binary.dat").write_bytes(b"\0\1\2")
    assert preview("binary.dat")["reason"] == "binary"
    (root / tid / "large.txt").write_bytes(b"x" * 600000)
    assert preview("large.txt")["reason"] == "too_large"
    (root / tid / "private.txt").write_text("password = 'fake fixture value'", encoding="utf8")
    assert preview("private.txt")["reason"] == "protected"
    git(root / tid, "commit", "-m", "unexpected commit")
    assert preview("清单.txt")["reason"] == "workspace_changed"


def test_preview_limits_and_markers():
    assert _preview(b"same\n", b"same\r\n")["reason"] == "no_text_change"
    limited = _preview(b"", b"abc\n" * 2000)
    assert limited["truncated"] and len(limited["diff"].splitlines()) == 1500
    assert "No newline at end of file" in _preview(b"last\n", b"last")["diff"]
    masked = _preview(b"", b"mail: placeholder@example.invalid\n")
    assert masked["masked"] and "placeholder@" not in masked["diff"]
    assert masked["diff"].splitlines()[1].startswith("+")
    decorator = _preview(b"@pytest.fixture\n", b"@pytest.mark.parametrize\n")
    assert not decorator["masked"]
    assert decorator["diff"].splitlines()[1:] == ["-@pytest.fixture", "+@pytest.mark.parametrize"]
