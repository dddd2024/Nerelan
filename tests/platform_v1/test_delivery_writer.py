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

            def req(method):
                c = HTTPConnection(*server.server_address, timeout=30)
                try:
                    url = '/api/tasks/' + task_id + ('/deliver-local' if method == 'POST' else '/delivery-status')
                    c.request(method, url, json.dumps({'save_attempt_id': 'save-fixture-123456789'}) if method == 'POST' else None, {'Content-Type': 'application/json', 'Origin': origin, 'X-Nerelan-Client-Capability': 'fixture'})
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


def _child():
    from reverse_agent.platform_v1 import local_delivery as ld
    task_id, work, mode = sys.argv[1:]
    wt = Path(work)
    os.chdir(wt.parent.parent)
    store = TaskStore("tasks.db")
    try:
        if mode == "crash":
            from reverse_agent.platform_v1.delivery_writer import delivery_writer
            with delivery_writer(store, task_id) as (error, _):
                assert not error
                print("locked", flush=True)
                sys.stdin.readline()
                os._exit(17)
        def pause(*args):
            print("locked", flush=True)
            assert sys.stdin.readline().strip() == "release"
            raise OSError("controlled export failure")
        ld._atomic_write_bytes = pause
        with _serve(store, task_id, wt) as req:
            code, result = req("POST")
            assert code == 409 and result["reason"] == "delivery_artifact_write_failed", result
    finally:
        store._conn.close()


if __name__ == "__main__":
    _child()


@pytest.mark.parametrize("mode", ["export", "crash"])
def test_other_process(tmp_path, monkeypatch, mode):
    from concurrent.futures import ThreadPoolExecutor

    repo = _init_repo(tmp_path / "repo")
    reg = tmp_path / "projects.json"
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(reg))
    counter = tmp_path / "checks"
    register_project_workspace(reg, repository="local/fixture", repo_dir=repo, mode="local",
        validation_commands=[[sys.executable, "-IB", "-c", "import sys;open(sys.argv[1],'ab').write(b'x')", str(counter)]])
    store = TaskStore(tmp_path / "tasks.db")
    def ready():
        task = store.create_task(title="Fixture", repository="local/fixture", executor_kind="deterministic_fixture")
        store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
        path = tmp_path / "work" / task.id
        _git(["worktree", "add", "--detach", str(path), "HEAD"], repo)
        (path / "ANSWER").write_bytes(b"checked\n")
        return task.id, path

    def files():
        # A Windows byte-range lock prevents even reading the locked byte.
        def fingerprint(x):
            if x.name.startswith(".delivery-"):
                info = x.stat()
                return info.st_ino, info.st_size, info.st_mtime_ns
            return hashlib.sha256(x.read_bytes()).digest()
        return {x: fingerprint(x) for x in tmp_path.rglob("*")
                if x.is_file() and not x.name.startswith("tasks.db")}

    task_id, wt = ready()
    other, other_wt = ready()
    try:
        with _serve(store, task_id, wt) as req:
            before = files()
            assert req("GET")[0] == 200
            assert files() == before
            with subprocess.Popen([sys.executable, "-m", "tests.platform_v1.test_delivery_writer",
                                   task_id, str(wt), mode], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True) as child, ThreadPoolExecutor(1) as pool:
                try:
                    assert pool.submit(child.stdout.readline).result(35).strip() == "locked"
                    before = files()
                    changes = store._conn.total_changes
                    trace = []
                    store._conn.set_trace_callback(trace.append)
                    try:
                        assert req("POST") == (409, {"error": "local_delivery_in_progress",
                                                      "error_class": "conflict", "retryable": False})
                    finally:
                        store._conn.set_trace_callback(None)
                    assert not any("task_evidence" in q.lower() for q in trace)
                    live = req("GET")
                    assert live[0] == 200
                    assert files() == before and store._conn.total_changes == changes
                    with _serve(store, other, other_wt) as independent:
                        assert independent("POST")[0] == 200
                    assert counter.read_bytes() == (b"xx" if mode == "export" else b"x")
                finally:
                    if child.poll() is None:
                        child.stdin.write("release\n")
                        child.stdin.flush()
                    try:
                        child.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                        raise
            assert child.returncode == (17 if mode == "crash" else 0)
            from reverse_agent.platform_v1.delivery_writer import delivery_writer
            if mode == "export":
                from reverse_agent.platform_v1.delivery_writer import pending_writer, _marker
                marker = _marker(store, task_id)
                for _ in range(2):
                    with pending_writer(store, task_id) as error:
                        assert not error
                        assert req("GET") == live
                        assert req("POST")[1]["error"] == "local_delivery_in_progress"
                # Model host-state loss/replacement. Production never moves this file.
                archived = marker.rename(tmp_path / "archived")
                with pending_writer(store, task_id) as error:
                    assert error == "local_delivery_lock_unavailable"
                assert not marker.exists()
                marker.write_bytes(archived.read_bytes())
                marker.chmod(0o600)
                with pending_writer(store, task_id) as error:
                    assert error == "delivery_writer_unverified"
                assert live[1]["state"] == "CANDIDATE_HEAD"
                assert counter.read_bytes() == b"xx"
            else:
                assert req("POST")[0] == 200
                assert counter.read_bytes() == b"xx"
    finally:
        store._conn.close()


@pytest.mark.parametrize("mode", ["directory", "hardlink", "memory", "exception"])
def test_marker_refusal_and_release(tmp_path, mode, monkeypatch):
    from reverse_agent.platform_v1 import delivery_writer as writer, local_delivery
    store = TaskStore(":memory:" if mode == "memory" else tmp_path / "host.db")
    try:
        task = store.create_task(title="Writer", repository="local/fixture", executor_kind="deterministic_fixture")
        if mode != "memory":
            marker = writer._marker(store, task.id)
            if mode == "directory":
                marker.mkdir()
            elif mode == "hardlink":
                sentinel = tmp_path / "synthetic"
                sentinel.write_bytes(b"unchanged")
                marker.hardlink_to(sentinel)
        if mode == "exception":
            original = writer.acquire_exclusive
            handles = []
            def audit(handle):
                assert not os.get_inheritable(handle.fileno())
                handles.append(handle)
                original(handle)
            monkeypatch.setattr(writer, "acquire_exclusive", audit)
            with pytest.raises(OSError, match="fixture"):
                with writer.delivery_writer(store, task.id) as (error, _):
                    assert not error
                    identity = marker.stat().st_ino
                    raise OSError("fixture")
            with writer.delivery_writer(store, task.id) as (error, _):
                assert not error and identity == marker.stat().st_ino
            assert len(handles) == 2 and all(h.closed for h in handles)
            return
        before = store._conn.total_changes
        result = local_delivery.deliver_local_workspace(
            store, task_id=task.id, goal_id=task.id, worktree_path=tmp_path / "missing",
            repo_dir=tmp_path, delivery_root=tmp_path / "export")
        assert result.reason == "local_delivery_lock_unavailable"
        assert store._conn.total_changes == before
        if mode == "hardlink":
            assert sentinel.read_bytes() == b"unchanged"
    finally:
        store._conn.close()


def test_pre_protocol_pending_cannot_inherit_new_marker(tmp_path):
    from reverse_agent.platform_v1 import delivery_intent as di
    from reverse_agent.platform_v1.delivery_writer import delivery_writer, pending_writer

    store = TaskStore(tmp_path / "history.db")
    try:
        task = store.create_task(title="Old", repository="local/fixture", executor_kind="deterministic_fixture")
        key = di.reserve(store, task, goal_id=task.id, branch="nerelan/demo", old="a"*40,
                         candidate="b"*40, tree="c"*40, location="d"*64, policy="e"*64,
                         attempt_id="legacy-fixture-12345678")
        assert key and di.observe(store, task, key, "")
        before = store._conn.total_changes
        with delivery_writer(store, task.id) as (error, binding):
            assert not error and binding.startswith("v1:")
        with pending_writer(store, task.id) as error:
            assert error == "delivery_writer_unverified"
        assert store._conn.total_changes == before and di.state(store, task) == "PENDING"
    finally:
        store._conn.close()


def test_simultaneous_first_open(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from reverse_agent.platform_v1 import delivery_writer as writer
    stores = [TaskStore(tmp_path / "first.db") for _ in range(2)]
    try:
        task = stores[0].create_task(title="Race", repository="local/fixture", executor_kind="deterministic_fixture")
        marker = writer._marker(stores[0], task.id)
        start = threading.Barrier(2)
        original = os.open
        def concurrent(path, flags, *args, **kwargs):
            if path == marker and flags & os.O_EXCL:
                start.wait(timeout=10)
            return original(path, flags, *args, **kwargs)
        monkeypatch.setattr(os, "open", concurrent)
        def acquire(store):
            with writer.delivery_writer(store, task.id) as (error, binding):
                return error, binding
        with ThreadPoolExecutor(2) as pool:
            results = sorted(pool.map(acquire, stores))
        assert results == [("", results[0][1]), ("local_delivery_lock_unavailable", None)]
        assert results[0][1] and acquire(stores[1]) == results[0]
    finally:
        for store in stores:
            store._conn.close()
