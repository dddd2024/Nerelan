import json
import sys
import threading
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
from reverse_agent.platform_v1 import delivery_intent as di, local_delivery as ld
A, B, C = ('save-' + x * 32 for x in 'abc')

@pytest.mark.parametrize('case', ['retry', 'swap', 'pending', 'bad_id', 'changed_head', 'rebind', 'wrong_candidate', 'legacy_retry'])
def test_attempt_http(tmp_path, monkeypatch, case):
    """Save through the actual handler. Rejections leave evidence and file bytes unchanged."""
    repo = _init_repo(tmp_path / 'repo')
    reg = tmp_path / 'projects.json'
    monkeypatch.setenv('REVERSE_AGENT_PROJECT_REGISTRY', str(reg))
    counter = tmp_path / 'checks'
    project = 'local/fixture'
    register_project_workspace(reg, repository='local/fixture', repo_dir=repo, mode='local', validation_commands=[[sys.executable, '-IB', '-c', "import sys;open(sys.argv[1],'ab').write(b'x')", str(counter)]])
    db = tmp_path / 'tasks.db'
    store = TaskStore(db)
    t = store.create_task(title='Fixture', repository=project, executor_kind='deterministic_fixture')
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (t.id,))
    wt = tmp_path / 'work' / t.id
    _git(['worktree', 'add', '--detach', str(wt), 'HEAD'], repo)
    (wt / 'ANSWER').write_bytes(b'checked\n')
    base = _git(['rev-parse', 'HEAD'], wt)
    gd = Path(_git(['rev-parse', '--absolute-git-dir'], wt))
    origin = 'http://127.0.0.1:4173'

    @contextmanager
    def api():
        handler = _handler_factory(store=store, router=ExecutorRouter(), workspace_root=str(wt.parent), allowed_origin=origin, local_client_session=type('Session', (), {'accepts': staticmethod(lambda x: x == 'fixture')})())
        with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
            th = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.03})
            th.start()

            def req(method, **payload):
                c = HTTPConnection(*server.server_address, timeout=30)
                try:
                    url = '/api/tasks/' + t.id + ('/deliver-local' if method == 'POST' else '')
                    c.request(method, url, json.dumps(payload) if method == 'POST' else None, {'Content-Type': 'application/json', 'Origin': origin, 'X-Nerelan-Client-Capability': 'fixture'})
                    r = c.getresponse()
                    return (r.status, json.loads(r.read()))
                finally:
                    c.close()
            try:
                yield req
            finally:
                server.shutdown()
                th.join()

    def send(attempt, **fields):
        with api() as req:
            return req('POST', save_attempt_id=attempt, **fields)

    def snapshot():
        return {p.relative_to(tmp_path): p.read_bytes() for root in (repo, wt, tmp_path / 'deliveries') for p in root.rglob('*') if p.is_file()}

    def log():
        return [tuple(r) for r in store._conn.execute('SELECT * FROM task_evidence ORDER BY seq')]

    def refused(attempt, **fields):
        before = (snapshot(), log(), counter.read_bytes() if counter.exists() else None)
        code, body = send(attempt, **fields)
        assert code in (400, 409), body
        assert (snapshot(), log(), counter.read_bytes() if counter.exists() else None) == before
        return body.get('reason', body.get('error'))
    try:
        if case == 'bad_id':
            assert refused(' ') == 'invalid_save_attempt'
            return
        if case == 'pending':
            monkeypatch.setattr(ld, '_publish_detached', lambda *_: 'delivery_ref_uncertain')
        lock = gd / 'HEAD.lock'
        if case not in ('pending', 'swap', 'rebind', 'wrong_candidate'):
            lock.touch()
        if case == 'legacy_retry':
            with api() as req:
                code, out = req('POST')
        else:
            code, out = send(A)
        if case == 'wrong_candidate':
            assert code == 200
            _git(['switch', '--detach', base], wt)
            assert refused(A) == 'delivery_identity_changed'
            return
        if case in ('swap', 'rebind'):
            assert code == 200, out
            if case == 'swap':
                _git(['worktree', 'move', str(wt), str(wt.parent / 'previous')], repo)
                _git(['worktree', 'add', '--detach', str(wt), out['commit_sha']], repo)
            else:
                other = tmp_path / 'other'
                _git(['clone', '--no-local', str(repo), str(other)], tmp_path)
                _git(['worktree', 'move', str(wt), str(wt.parent / 'previous')], repo)
                _git(['worktree', 'add', '--detach', str(wt), out['commit_sha']], other)
                data = reg.read_text(encoding='utf8')
                old, new = [json.dumps(str(path))[1:-1] for path in (repo, other)]
                assert old in data
                reg.write_text(data.replace(old, new), encoding='utf8')
            assert refused(A) == 'delivery_identity_changed'
            return
        assert code == 409, out
        if case == 'pending':
            assert refused(B) == 'delivery_ref_uncertain'
            assert refused(A) == 'delivery_ref_uncertain'
            return
        lock.unlink()
        assert out['reason'] == 'delivery_ref_not_updated'
        ack = out['not_updated_digest']
        assert len(ack) == 64
        first = log()
        assert len(first) == 2 and first[1][5] == 'NOT_UPDATED'
        store._conn.close()
        store = TaskStore(db)
        if case == 'legacy_retry':
            with api() as req:
                code, repeated = req('POST')
            assert code == 409 and repeated['not_updated_digest'] == ack and (log() == first)
        else:
            assert di.state(store, t) == 'NOT_UPDATED'
            assert refused(A) == 'delivery_ref_not_updated'
            assert refused(A, target_branch='nerelan/different') == 'delivery_identity_changed'
        assert refused(B) == 'delivery_ref_uncertain'
        assert refused(B, after_not_updated='1' * 64) == 'delivery_ref_uncertain'
        if case == 'changed_head':
            _git(['commit', '--allow-empty', '-m', 'other'], wt)
            assert refused(B, after_not_updated=ack) == 'delivery_identity_changed'
            return
        code, out = send(B, after_not_updated=ack)
        assert code == 200, out
        assert log()[:2] == first
        assert di.state(store, t) == 'RECORDED'
        if case != 'legacy_retry':
            assert refused(A) == 'delivery_ref_not_updated'
        assert refused(C, after_not_updated=ack) == 'delivery_ref_uncertain'
        monkeypatch.setattr(ld, '_atomic_write_bytes', lambda *_: pytest.fail('replayed artifact write'))
        code, replay = send(B, after_not_updated=ack)
        assert code == 200 and replay['commit_sha'] == out['commit_sha']
        assert counter.read_bytes() == b'xx'
        assert len(log()) == 7
        assert refused(B, after_not_updated=ack, target_branch='nerelan/different') == 'delivery_identity_changed'
        assert counter.read_bytes() == b'xx'
    finally:
        store._conn.close()

@pytest.mark.parametrize('same', [True, False])
def test_two_connections_one_successor(tmp_path, same):
    from concurrent.futures import ThreadPoolExecutor
    db = tmp_path / 'race.db'
    stores = [TaskStore(db), TaskStore(db)]
    try:
        task = stores[0].create_task(title='race', repository='local/example', executor_kind='deterministic_fixture')
        fields = dict(goal_id=task.id, branch='nerelan/demo', old='a' * 40, tree='b' * 40, location='c' * 64, policy='d' * 64)
        key = di.reserve(stores[0], task, attempt_id=A, candidate='e' * 40, **fields)
        assert key and di.observe(stores[0], task, key, 'delivery_ref_not_updated')
        barrier = threading.Barrier(2)

        def compete(n):
            barrier.wait(timeout=10)
            return di.reserve(stores[n], task, previous=key, attempt_id=B if same or not n else C, candidate=('f' if n else '1') * 40, **fields)
        with ThreadPoolExecutor(max_workers=2) as pool:
            keys = list(pool.map(compete, (0, 1)))
        assert sum((bool(x) for x in keys)) == 1
        history = {}
        stage, intent = di.inspect_publication(stores[1], task, history)
        assert stage == 'RESERVED' and intent['previous'] == key and (history[A][0] == 'NOT_UPDATED')
        assert len(history) == 2 and di._digest(intent) in keys
        assert not di.reserve(stores[0], task, previous=key, attempt_id=C, candidate='9' * 40, **fields)
    finally:
        for store in stores:
            store._conn.close()
