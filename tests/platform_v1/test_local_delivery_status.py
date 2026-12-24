from reverse_agent.platform_v1.repository_workspace import register_desktop_project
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

@pytest.mark.parametrize('case', ['synced', 'export', 'stale', 'unreadable', 'conflict', 'other_head', 'old', 'not_updated', 'legacy', 'fresh', 'completed'])
def test_delivery_status(tmp_path, monkeypatch, case):
    repo = _init_repo(tmp_path / 'repo')
    reg = tmp_path / 'projects.json'
    monkeypatch.setenv('REVERSE_AGENT_PROJECT_REGISTRY', str(reg))
    counter = tmp_path / 'checks'
    project = register_desktop_project(reg, str(repo), 'python_pytest').repository if case == 'legacy' else 'local/fixture'
    if case != 'legacy':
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
                    url = '/api/tasks/' + t.id + ('/deliver-local' if method == 'POST' else '/delivery-status')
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
    from reverse_agent.platform_v1 import local_delivery as ld
    observer = TaskStore(db)

    def snapshot():
        return {str(x.relative_to(tmp_path)): hashlib.sha256(x.read_bytes()).digest() for x in tmp_path.rglob('*') if x.is_file() and (not x.name.startswith('tasks.db'))}
    try:
        with api(observer) as read:
            observer._conn.execute('PRAGMA query_only=ON')
            live = []
            branch = ld._default_delivery_branch(t.id, t.id)
            if case == 'legacy':
                _git(['add', 'ANSWER'], wt)
                _git(['commit', '-m', f'nerelan({t.id}): deliver task {t.id}', '-m', f'Nerelan-Delivery-Branch: {branch}'], wt)
            elif case != 'fresh':
                original = ld._run_git

                def sync_fault(args, **kw):
                    if args[:2] == ['--literal-pathspecs', 'reset']:
                        raise OSError('sync interrupted')
                    return original(args, **kw)

                def export_fault(*args):
                    if case == 'export':
                        live.append(read('GET'))
                    raise OSError('export interrupted')
                with monkeypatch.context() as m, api(store) as send:
                    if case in ('stale', 'synced', 'unreadable'):
                        m.setattr(ld, '_run_git', sync_fault)
                    elif case == 'old':
                        m.setattr(ld, '_publish_detached', lambda *_: 'delivery_ref_uncertain')
                    elif case == 'not_updated':
                        (gd / 'HEAD.lock').touch()
                    elif case != 'completed':
                        m.setattr(ld, '_atomic_write_bytes', export_fault)
                    code, result = send('POST')
                    assert code == (200 if case == 'completed' else 409), result
                if case == 'synced':
                    _git(['add', 'ANSWER'], wt)
                if case == 'unreadable':
                    (gd / 'index').write_bytes(b'broken')
                if case == 'conflict':
                    _git(['branch', '-f', branch, base], repo)
                if case == 'other_head':
                    _git(['commit', '--allow-empty', '-m', 'new HEAD'], wt)
                assert counter.read_bytes() == b'x'
            before = snapshot()
            statements = []
            changes = observer._conn.total_changes
            observer._conn.set_trace_callback(statements.append)
            calls = []
            original_popen = subprocess.Popen

            def audit(argv, *args, **kwargs):
                assert argv[0] == 'git', argv
                assert not set(argv[1:]).intersection({'update-ref', 'add', 'commit', 'commit-tree', 'reset', 'write-tree', 'checkout'})
                calls.append(argv[1:])
                return original_popen(argv, *args, **kwargs)
            with monkeypatch.context() as m:
                m.setattr(subprocess, 'Popen', audit)
                first = read('GET')
                assert first[0] == 200, first
                assert read('GET') == first
            body = first[1]
            assert set(body) <= {'state', 'observation_digest', 'target', 'index', 'binding'}
            assert body['state'] == {'synced': 'CANDIDATE_HEAD', 'export': 'CANDIDATE_HEAD', 'old': 'OLD_HEAD_OBSERVED', 'not_updated': 'NOT_UPDATED', 'fresh': 'NO_INTENT', 'legacy': 'UNBOUND_HEAD', 'completed': 'RECORDED'}.get(case, 'MANUAL_HOLD')
            if case in ('export', 'synced', 'old', 'not_updated'):
                assert len(body['observation_digest']) == 64 and body['binding'] == 'EXPLICIT'
                assert body['target'] == ('MATCH' if case == 'export' else 'ABSENT')
                assert body['index'] == 'MATCH'
            if case == 'export':
                assert live == [first], live
            assert str(tmp_path) not in str(body) and t.id not in str(body)
            assert statements and all((sql.strip().upper().startswith('SELECT') for sql in statements))
            assert changes == observer._conn.total_changes and snapshot() == before
            print(case, body['state'], 'reads=2 git_reads=', len(calls), 'writes=0 live_equal=', bool(live))
    finally:
        observer._conn.close()
        store._conn.close()
