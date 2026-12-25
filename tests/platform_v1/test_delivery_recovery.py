import os
import json, sys, threading, subprocess, hashlib
from pathlib import Path
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from contextlib import contextmanager
import pytest
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.repository_workspace import register_project_workspace
from reverse_agent.platform_v1.task_runtime import ExecutorRouter
from reverse_agent.platform_v1.task_service import _handler_factory
from tests.platform_v1.test_multiproject_local_delivery import _init_repo, _git


def _serve(store, task_id, wt):
    origin = 'http://127.0.0.1:4173'
    from reverse_agent.platform_v1.control_store import PlatformControlStore

    @contextmanager
    def api(reader):
        handler = _handler_factory(store=reader, control_store=PlatformControlStore(reader), router=ExecutorRouter(), workspace_root=str(wt.parent), allowed_origin=origin, local_client_session=type('Session', (), {'accepts': staticmethod(lambda x: x == 'fixture')})())
        with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
            th = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.03})
            th.start()

            def req(method="POST", body=None, identity=task_id):
                c = HTTPConnection(*server.server_address, timeout=30)
                try:
                    url = '/api/tasks/' + identity + ('/delivery-recovery' if body is not None else '/deliver-local' if method == 'POST' else '/delivery-status')
                    c.request(method, url, json.dumps(body if body is not None else {'save_attempt_id': 'save-fixture-123456789'}) if method == 'POST' else None, {'Content-Type': 'application/json', 'Origin': origin, 'X-Nerelan-Client-Capability': 'fixture'})
                    r = c.getresponse()
                    return (r.status, json.loads(r.read()))
                finally:
                    c.close()
            try:
                yield req
            finally:
                server.shutdown()
                th.join()
    return api(store)


from reverse_agent.platform_v1 import delivery_intent as di, delivery_writer, local_delivery as ld


@pytest.mark.parametrize("case", [
    "synced", "export", "partial", "head", "worktree", "marker", "conflict", "policy", "index", "artifact",
    "reserved", "uncertain", "missing", "manifest", "expired",
])
def test_owner_resume(tmp_path, monkeypatch, case):
    repo = _init_repo(tmp_path / "repo")
    reg = tmp_path / "projects.json"
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(reg))
    counter = tmp_path / "checks"
    commands = [[sys.executable, "-IB", "-c", "import sys;open(sys.argv[1],'ab').write(b'x')", str(counter)]]
    register_project_workspace(reg, repository="local/fixture", repo_dir=repo, mode="local", validation_commands=commands)
    db = tmp_path / "tasks.db"
    store = TaskStore(db)
    task = store.create_task(title="Fixture", repository="local/fixture", executor_kind="deterministic_fixture")
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
    task_id = task.id
    wt = tmp_path / "work" / task_id
    _git(["worktree", "add", "--detach", str(wt), "HEAD"], repo)
    (wt / "ANSWER").write_bytes(b"checked\n")
    gd = Path(_git(["rev-parse", "--absolute-git-dir"], wt))
    output = tmp_path / "deliveries" / task_id
    patch = output / (task_id + ".patch")
    manifest = output / (task_id + ".manifest.json")
    prepare = {"action": "prepare", "save_attempt_id": "save-fixture-123456789"}
    saved_run = ld._run_git
    saved_write = ld._atomic_write_bytes

    def interrupt(args, **kwargs):
        result = saved_run(args, **kwargs)
        if args[:2] == ["--literal-pathspecs", "reset"]:
            assert result.returncode == 0
            raise OSError("interrupted after sync")
        return result

    def stop(path, data):
        if case == "partial" and path == patch:
            return saved_write(path, data)
        raise OSError("interrupted export")

    def snapshot():
        return ((gd / "HEAD").read_bytes(), (gd / "index").read_bytes(), (wt / "ANSWER").read_bytes() if (wt / "ANSWER").exists() else None)

    def artifacts():
        return {path.name: (path.stat().st_ino, path.read_bytes()) for path in output.glob("*")}

    try:
        with _serve(store, task_id, wt) as req, monkeypatch.context() as m:
            if case in ("reserved", "uncertain"):
                m.setattr(ld, "_publish_detached", lambda *_: "delivery_ref_uncertain")
                if case == "reserved":
                    m.setattr(di, "observe", lambda *_: False)
            elif case in ("synced", "conflict"):
                m.setattr(ld, "_run_git", interrupt)
            else:
                m.setattr(ld, "_atomic_write_bytes", stop)
            assert req()[0] == 409
        store._conn.close()
        store = TaskStore(db)
        stage, doc = di.inspect_publication(store, store.get_task(task_id))
        if case in ("reserved", "uncertain"):
            assert stage == case.upper()
            before = snapshot(), store._conn.total_changes
            with _serve(store, task_id, wt) as req:
                assert req(body=prepare)[1]["error"] == "delivery_writer_unverified"
            assert before == (snapshot(), store._conn.total_changes)
            assert counter.read_bytes() == b"x"
            return
        assert stage == "HEAD_PUBLISHED"
        original = snapshot()
        assert counter.read_bytes() == b"x"

        def forbid(*args, **kwargs):
            pytest.fail("no new publication or reservation")
        monkeypatch.setattr(ld, "_publish_detached", forbid)
        monkeypatch.setattr(store, "_reserve_local_delivery", forbid)
        launched = []
        popen = subprocess.Popen
        def audit(argv, *args, **kwargs):
            launched.append(argv)
            assert not set(argv[1:]).intersection({"reset", "commit-tree", "commit", "checkout"})
            return popen(argv, *args, **kwargs)
        monkeypatch.setattr(subprocess, "Popen", audit)
        with _serve(store, task_id, wt) as req:
            status = req("GET")[1]
            assert status["state"] == "CANDIDATE_HEAD"
            with delivery_writer.delivery_writer(store, task_id) as (error, _):
                assert not error
                assert req(body=prepare)[1]["error"] == "local_delivery_in_progress"
            assert req(body=dict(prepare, save_attempt_id="different-attempt-5555"))[0] == 409
            code, proposal = req(body=prepare)
            assert code == 200, proposal
            assert set(proposal) == {"nonce", "binding", "state"}
            assert proposal.pop("state") == "CONFIRM_REQUIRED"
            confirm = dict(prepare, **proposal, action="resume", confirm=True)
            assert req(body=dict(confirm, confirm=False))[0] == 400
            assert req(body=dict(confirm, nonce="0"*64))[0] == 409
            assert req(body=dict(confirm, binding=status["observation_digest"]))[0] == 409
            assert req(body=confirm, identity="task-unknown")[0] in (404, 409)
            assert snapshot() == original and counter.read_bytes() == b"x"
            if case == "head":
                _git(["switch", "--detach", doc["old"]], wt)
            elif case == "worktree":
                (wt / "ANSWER").write_bytes(b"local edit\n")
            elif case == "expired":
                from reverse_agent.platform_v1 import delivery_recovery as recovery
                from types import SimpleNamespace
                monkeypatch.setattr(recovery, "time", SimpleNamespace(monotonic=lambda: 1e30))
            elif case == "missing":
                delivery_writer._marker(store, task_id).rename(tmp_path / "saved")
            elif case == "manifest":
                output.mkdir(parents=True, exist_ok=True)
                manifest.write_bytes(b"keep this version")
            elif case == "marker":
                marker = delivery_writer._marker(store, task_id)
                saved = marker.rename(tmp_path / "saved")
                marker.write_bytes(saved.read_bytes())
                marker.chmod(0o600)
            elif case == "conflict":
                _git(["branch", doc["ref"].removeprefix("refs/heads/"), doc["old"]], repo)
            elif case == "policy":
                register_project_workspace(reg, repository="local/fixture", repo_dir=repo, mode="local",
                                           validation_commands=[[*commands[0], "changed"]])
            elif case == "index":
                _git(["rm", "--cached", "ANSWER"], wt)
            elif case == "artifact":
                output.mkdir(parents=True, exist_ok=True)
                patch.write_bytes(b"keep this version")
            before = snapshot(), artifacts(), _git(["show-ref"], repo), store._conn.total_changes
            if case == "synced":
                with delivery_writer.delivery_writer(store, task_id) as (error, _):
                    assert not error and req(body=confirm)[1]["error"] == "local_delivery_in_progress"
            code, result = req(body=confirm)
            if case not in ("synced", "export", "partial"):
                assert code == 409, result
                if case == "missing":
                    assert not delivery_writer._marker(store, task_id).exists()
                assert before == (snapshot(), artifacts(), _git(["show-ref"], repo), store._conn.total_changes)
                assert counter.read_bytes() == b"x"
                return
            assert code == 200 and result == {"status": "DELIVERED", "commit_sha": doc["candidate"]}, result
            assert snapshot() == original and counter.read_bytes() == b"xx"
            assert di.inspect_publication(store, store.get_task(task_id)) == ("RECORDED", doc)
            assert _git(["rev-parse", doc["ref"]], repo) == doc["candidate"]
            assert json.loads(manifest.read_bytes())["commit_sha"] == doc["candidate"] and patch.stat().st_size
            if case == "partial":
                assert before[1][patch.name] == artifacts()[patch.name]
            after = artifacts(), store._conn.total_changes
        store._conn.close()
        store = TaskStore(db)
        with _serve(store, task_id, wt) as req:
            launched.clear()
            reopened_changes = store._conn.total_changes
            assert req(body=confirm) == (code, result)
            assert req(body=dict(confirm, nonce="f"*64))[0] == 409
            assert store._conn.total_changes == reopened_changes
            assert not launched and snapshot() == original and artifacts() == after[0]
            assert counter.read_bytes() == b"xx"
    finally:
        store._conn.close()
