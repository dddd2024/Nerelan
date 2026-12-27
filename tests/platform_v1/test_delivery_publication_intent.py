import json
import sys
import threading
import subprocess
import sqlite3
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

@pytest.mark.parametrize('case', ['fresh', 'veto', 'lost_old', 'lost_new', 'completed', 'db_failure', 'commit_failure', 'observation_failure', 'terminal_failure', 'legacy', 'unbound'])
def test_boundary(tmp_path, monkeypatch, case):
    """Lose the commit write or the final Git acknowledgement, then reopen the store."""
    repo = _init_repo(tmp_path / 'repo')
    reg = tmp_path / 'projects.json'
    monkeypatch.setenv('REVERSE_AGENT_PROJECT_REGISTRY', str(reg))
    counter = tmp_path / 'checks'
    register_project_workspace(reg, repository='local/fixture', repo_dir=repo, mode='local', validation_commands=[[sys.executable, '-IB', '-c', "import sys;open(sys.argv[1],'ab').write(b'x')", str(counter)]])
    db = tmp_path / 'tasks.db'
    store = TaskStore(db)
    t = store.create_task(title='Fixture', repository='local/fixture', executor_kind='deterministic_fixture')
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

            def req(method):
                c = HTTPConnection(*server.server_address, timeout=30)
                try:
                    url = '/api/tasks/' + t.id + ('/deliver-local' if method == 'POST' else '')
                    c.request(method, url, '{}' if method == 'POST' else None, {'Content-Type': 'application/json', 'Origin': origin, 'X-Nerelan-Client-Capability': 'fixture'})
                    r = c.getresponse()
                    return (r.status, json.loads(r.read()))
                finally:
                    c.close()
            try:
                yield req
            finally:
                server.shutdown()
                th.join()

    def state():
        return dict(head=(gd / 'HEAD').read_bytes(), index=(gd / 'index').read_bytes(), work={p.name: p.read_bytes() for p in wt.iterdir() if p.is_file()}, refs=_git(['show-ref'], repo), manifest=list((tmp_path / 'deliveries').rglob(t.id + '.manifest.json')), events=store._conn.execute('SELECT count(*) FROM task_events WHERE task_id=?', (t.id,)).fetchone()[0], journal=store._conn.execute('SELECT count(*) FROM durable_external_operations WHERE task_id=?', (t.id,)).fetchone()[0], receipts=[(e['category'], e['status']) for e in store.get_task(t.id).evidence_refs])
    original = subprocess.Popen
    observed = []

    def start(argv, *a, **kw):
        proc = original(argv, *a, **kw)
        if argv == ['git', 'update-ref', '--stdin']:
            send = proc.stdin.write

            def write(msg):
                if msg.startswith(b'start\n'):
                    observed.append(msg.splitlines()[2].split()[2].decode())
                if msg == b'commit\n' and case == 'lost_old':
                    raise BrokenPipeError('controlled lost commit write')
                return send(msg)
            proc.stdin.write = write
        return proc
    real_open = Path.open
    loss = []

    def opened(p, *a, **kw):
        f = real_open(p, *a, **kw)
        if p.name == 'acks' and a == ('rb',) and (case == 'lost_new'):
            read = f.read

            def ack(*args):
                data = read(*args)
                if data == b'commit: ok\n':
                    loss.append(True)
                    return b''
                return data
            f.read = ack
        return f
    with api() as req:
        code, first = req('GET')
        assert code == 200
        before = state()
        if case == 'commit_failure':

            def deny_commit(action, arg, *rest):
                if action == sqlite3.SQLITE_TRANSACTION and arg == 'COMMIT':
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            store._conn.set_authorizer(deny_commit)
        if case in ('observation_failure', 'terminal_failure'):
            category = 'RefObservation' if case == 'observation_failure' else 'LocalDeliveryResolution'
            store._conn.execute(f"CREATE TEMP TRIGGER deny BEFORE INSERT ON task_evidence WHEN NEW.category='{category}' BEGIN SELECT RAISE(ABORT,'fixture'); END")
        if case == 'db_failure':
            store._conn.execute("CREATE TEMP TRIGGER deny BEFORE INSERT ON task_evidence WHEN NEW.category='LocalDeliveryIntent' BEGIN SELECT RAISE(ABORT,'fixture'); END")
        if case == 'veto':
            (gd / 'HEAD.lock').touch()
        if case != 'fresh':
            with monkeypatch.context() as patch:
                patch.setattr(subprocess, 'Popen', start)
                patch.setattr(Path, 'open', opened)
                rc, body = req('POST')
            reason = body['reason']
            if case in ('db_failure', 'commit_failure'):
                store._conn.set_authorizer(None)
                assert not observed and rc == 409 and (reason == 'delivery_ref_uncertain')
                assert state() == before and store.local_delivery_state(t) == 'NO_INTENT'
                assert not store._conn.in_transaction
                return
            assert len(observed) == 1
            assert _git(['cat-file', '-t', observed[0]], repo) == 'commit'
            assert counter.read_bytes() == b'x'
            if case in ('completed', 'legacy', 'unbound'):
                assert rc == 200 and body['commit_sha'] == observed[0]
                if case != 'completed':
                    # Emulate a pre-upgrade database without private records.
                    store._conn.execute("DELETE FROM task_evidence WHERE category IN ('LocalDeliveryIntent','RefObservation','LocalDeliveryResolution')")
                    if case == 'unbound':
                        store._conn.execute("DELETE FROM task_evidence WHERE category='LocalDelivery'")
            elif case in ('observation_failure', 'terminal_failure'):
                assert rc == 409 and reason == ('delivery_ref_uncertain' if case == 'observation_failure' else 'delivery_evidence_persist_failed')
                assert not any((e['category'] == 'LocalDelivery' for e in store.get_task(t.id).evidence_refs))
            else:
                assert rc == 409 and (not body['commit_sha'])
                assert reason == ('delivery_ref_not_updated' if case == 'veto' else 'delivery_ref_uncertain')
            assert bool(loss) == (case == 'lost_new')
        else:
            rc, reason = (None, 'no_post')
    store._conn.close()
    store = TaskStore(db)
    try:
        with api() as req:
            changes = store._conn.total_changes
            store._conn.execute('PRAGMA query_only=ON')
            code, after = req('GET')
            assert changes == store._conn.total_changes
            store._conn.execute('PRAGMA query_only=OFF')
            expected = {'fresh': 'NO_INTENT', 'completed': 'RECORDED', 'legacy': 'LEGACY', 'unbound': 'NO_INTENT'}.get(case, 'PENDING')
            assert after.get('local_delivery_state') == expected
            assert 'LocalDeliveryIntent' not in json.dumps(after) and 'LocalDeliveryResolution' not in json.dumps(after)
            if expected != 'NO_INTENT' or case == 'unbound':
                again, result = req('POST')
                if expected == 'PENDING' or case == 'unbound':
                    assert again == 409 and result['reason'] == 'delivery_ref_uncertain'
                else:
                    assert again == 200 and result['commit_sha'] == observed[0]
            assert code == 200
        final = state()
        changes = sorted((k for k in before if before[k] != final[k]))
        delta = sorted((k for k in first.keys() | after.keys() if first.get(k) != after.get(k)))
        n = len(counter.read_bytes()) if counter.exists() else 0
        head = _git(['rev-parse', 'HEAD'], wt)
        print(json.dumps(dict(case=case, save=rc, reason=reason, detail_diff=delta, state_diff=changes, journal=final['journal'], receipts=final['receipts'], manifests=len(final['manifest']), head='old' if head == base else 'candidate', calls=n, observed_ack_lost=bool(loss))))
        assert n == (0 if case == 'fresh' else 1)
        assert final['journal'] == 0
        private = store._conn.execute("SELECT category,status FROM task_evidence WHERE category IN ('LocalDeliveryIntent','RefObservation','LocalDeliveryResolution') ORDER BY seq").fetchall()
        if case not in ('fresh', 'legacy', 'unbound'):
            statuses = ['PENDING']
            if case != 'observation_failure':
                statuses.append({'lost_old': 'UNCERTAIN', 'lost_new': 'UNCERTAIN', 'veto': 'NOT_UPDATED'}.get(case, 'HEAD_PUBLISHED'))
            if case == 'completed':
                statuses.append('RECORDED')
            assert [r[1] for r in private] == statuses
        if case in ('observation_failure', 'terminal_failure', 'unbound'):
            assert not any((c == 'LocalDelivery' for c, v in final['receipts']))
            assert head == observed[0]
            return
        if case not in ('completed', 'legacy'):
            assert delta == ([] if case == 'fresh' else ['local_delivery_state']) and (not final['manifest']) and (not final['receipts'])
            assert changes == (['head'] if case == 'lost_new' else [])
            if case == 'lost_new':
                assert head == observed[0]
                assert subprocess.run(['git', 'diff', '--cached', '--quiet', head, '--', 'ANSWER'], cwd=wt).returncode == 1
        else:
            assert head == observed[0] and len(final['manifest']) == 1
            assert final['receipts'] == [('ValidationCommand', 'PASSED'), ('LocalDelivery', 'DELIVERED')]
            assert after['evidence'] != first['evidence']
            assert Path(body['manifest_path']).resolve() == final['manifest'][0].resolve()
            manifest = json.loads(final['manifest'][0].read_bytes())
            assert manifest['commit_sha'] == head and manifest['base_sha'] == base
            assert _git(['rev-parse', manifest['branch']], repo) == head
            _check_readers(store, t, reg, api, expected, observed[0])
            if case == 'completed':
                # Simulate pre-fix databases without calling a new write path.
                for damage in (
                    "DELETE FROM task_evidence WHERE category='LocalDeliveryResolution'",
                    "UPDATE task_evidence SET detail='{}' WHERE category='RefObservation'",
                    "UPDATE task_evidence SET raw_json_digest='conflict' WHERE category='LocalDelivery'",
                    "INSERT INTO task_evidence SELECT id,task_id,category,label,value,status,detail,raw_json_digest,NULL FROM task_evidence WHERE category='LocalDelivery'",
                ):
                    backup = sqlite3.connect(":memory:")
                    try:
                        store._conn._raw.backup(backup)
                        store._conn.execute(damage)
                        _check_readers(store, t, reg, api, 'UNKNOWN', None)
                        backup.backup(store._conn._raw)
                    finally:
                        backup.close()

    finally:
        store._conn.close()

def _check_readers(store, task, registry, api, state, commit):
    with api() as req:
        _assert_projection(store, task, registry, req, state, commit)


def _assert_projection(store, task, registry, req, state, commit):
    from types import SimpleNamespace
    from reverse_agent.platform_v1.local_versions import _saved_version
    from reverse_agent.platform_v1.repository_workspace import RepositoryWorkspaceError
    from reverse_agent.platform_v1.window_report import _goal_acceptance_basis

    before = store._conn.total_changes
    store._conn.execute("PRAGMA query_only=ON")
    try:
        code, data = req("GET")
        assert code == 200 and data["local_delivery_state"] == state
        loaded = store.get_task(task.id)
        assert any(e["category"] == "ValidationCommand" and e["status"] == "PASSED" for e in loaded.evidence_refs)
        basis = _goal_acceptance_basis(store, SimpleNamespace(id="g", status="COMPLETED", revision=1),
            [dict(active=True, task_id=task.id, goal_revision=1, status=loaded.status)])
        assert (basis == "local_delivery") == bool(commit)
        for items in (data["evidence"], loaded.evidence_refs):
            assert [e["value"] for e in items if e["category"] == "LocalDelivery"] == ([commit] if commit else [])
        if commit:
            assert _saved_version(loaded, registry, "saved")[1] == commit
        else:
            with pytest.raises(RepositoryWorkspaceError):
                _saved_version(loaded, registry, "saved")
        assert store._conn.total_changes == before
    finally:
        store._conn.execute("PRAGMA query_only=OFF")


def reserve(store, t, sha='b'):
    return store._reserve_local_delivery(t, goal_id=t.id, branch='nerelan/example', old='a' * 40, candidate=sha * 40, tree='c' * 40)

def test_race(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    db = tmp_path / 'race.db'
    a, b = (TaskStore(db), TaskStore(db))
    t = a.create_task(title='race', repository='local/fixture', executor_kind='deterministic_fixture')
    try:
        gate = threading.Barrier(2)

        def attempt(store):
            gate.wait(timeout=10)
            return reserve(store, t)
        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(attempt, (a, b)))
        assert sum((bool(x) for x in outcomes)) == 1
        assert not reserve(a, t) and (not reserve(b, t, 'd'))
        assert a.local_delivery_state(t) == b.local_delivery_state(t) == 'PENDING'
        assert not a.get_task(t.id).evidence_refs
        assert a._conn.execute('SELECT count(*) FROM task_evidence WHERE task_id=?', (t.id,)).fetchone()[0] == 1
    finally:
        a._conn.close()
        b._conn.close()

@pytest.mark.parametrize('case', ['nested', 'stale', 'repository', 'duplicate', 'malformed', 'fake_result', 'rollback'])
def test_fail_closed(tmp_path, case):
    a = TaskStore(tmp_path / 'deny.db')
    t = a.create_task(title='deny', repository='local/fixture', executor_kind='deterministic_fixture')
    c = a._conn
    try:
        if case == 'nested':
            c.execute('BEGIN')
        if case == 'stale':
            c.execute("UPDATE tasks SET execution_id='other'")
        if case == 'repository':
            c.execute("UPDATE tasks SET repository='local/other'")
        if case == 'rollback':
            c.execute("CREATE TEMP TRIGGER deny AFTER INSERT ON task_evidence BEGIN SELECT RAISE(ABORT,'fixture'); END")
        if case in ('duplicate', 'malformed', 'fake_result'):
            assert reserve(a, t)
            if case == 'duplicate':
                c.execute('INSERT INTO task_evidence SELECT id,task_id,category,label,value,status,detail,raw_json_digest,NULL FROM task_evidence')
            elif case == 'malformed':
                c.execute("UPDATE task_evidence SET detail='{}'")
            else:
                c.execute("INSERT INTO task_evidence (id,task_id,category,label,value,status,detail,raw_json_digest) "
                          "VALUES ('fake',?,'LocalDelivery','nerelan/example',?,'DELIVERED','{}','')", (t.id, 'b' * 40))
            assert a.local_delivery_state(t) == 'UNKNOWN'
        assert not reserve(a, t)
        if case == 'nested':
            assert c.in_transaction
            c.execute('ROLLBACK')
        if case in ('nested', 'stale', 'repository', 'rollback'):
            assert c.execute('SELECT count(*) FROM task_evidence').fetchone()[0] == 0
    finally:
        c.close()

@pytest.mark.parametrize('category', ['LocalDeliveryIntent', 'RefObservation', 'LocalDeliveryResolution', 'LocalDelivery'])
def test_private_categories(tmp_path, category):
    from reverse_agent.platform_v1.run_store import TaskStoreError
    store = TaskStore(tmp_path / 'db')
    try:
        t = store.create_task(title='private', repository='local/fixture', executor_kind='deterministic_fixture')
        if category == 'LocalDelivery':
            assert reserve(store, t)
        kwargs = dict(category=category, label='x', value='x', status='PENDING')
        with pytest.raises(TaskStoreError, match='reserved_delivery_evidence'):
            store.add_evidence(t.id, **kwargs)
        with pytest.raises(TaskStoreError, match='reserved_delivery_evidence'):
            store._fenced_add_evidence('run', t.id, owner='owner', epoch=1, **kwargs)
        assert store.local_delivery_state(t) == ('PENDING' if category == 'LocalDelivery' else 'NO_INTENT')
    finally:
        store._conn.close()


def test_two_connections_publish_once(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from reverse_agent.platform_v1 import local_delivery
    db = tmp_path / 'two.db'
    stores = [TaskStore(db), TaskStore(db)]
    repo = _init_repo(tmp_path / "repo")
    task = stores[0].create_task(title="Save race", repository="local/example", executor_kind="deterministic_fixture")
    wt = tmp_path / "work"
    _git(["worktree", "add", "--detach", str(wt), "HEAD"], repo)
    (wt / "ANSWER").write_bytes(b"fixture\n")
    counter = tmp_path / "calls"
    at_reservation = threading.Event()
    loser_returned = threading.Event()
    published = []
    publish = local_delivery._publish_detached
    reserve = TaskStore._reserve_local_delivery

    def rendezvous(store, *args, **kwargs):
        at_reservation.set()
        assert loser_returned.wait(timeout=20)
        return reserve(store, *args, **kwargs)

    def counted(root, old, new):
        # Observe the winning reservation on a third connection before Git.
        with sqlite3.connect(db) as reader:
            row, = reader.execute("SELECT detail FROM task_evidence WHERE category='LocalDeliveryIntent'")
            assert json.loads(row[0])["candidate"] == new
        published.append(new)
        return publish(root, old, new)

    def save(store):
        return local_delivery.deliver_local_workspace(
            store, task_id=task.id, goal_id=task.id, worktree_path=wt, repo_dir=repo,
            delivery_root=tmp_path / "deliveries",
            validation_commands=[[sys.executable, "-IB", "-c",
                                  "import sys; open(sys.argv[1], 'ab').write(b'x')", str(counter)]],
        )

    monkeypatch.setattr(TaskStore, "_reserve_local_delivery", rendezvous)
    monkeypatch.setattr(local_delivery, "_publish_detached", counted)
    try:
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(save, stores[0])
            try:
                assert at_reservation.wait(timeout=20)
                second = pool.submit(save, stores[1]).result(timeout=10)
            finally:
                loser_returned.set()
            results = [first.result(timeout=20), second]
        assert sorted(r.reason for r in results) == ["local_delivery_in_progress", "local_delivery_succeeded"]
        assert counter.read_bytes() == b"x"
        assert published == [_git(["rev-parse", "HEAD"], wt)]
        assert stores[1].local_delivery_state(task) == "RECORDED"
        print("two independent connections, 1 validation, 1 committed reservation, 1 publication")
    finally:
        for store in stores:
            store._conn.close()
