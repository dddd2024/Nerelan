"""Provider-free ownership regression on real on-disk configuration."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic, sleep
from threading import Event
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from reverse_agent.model_access.profile_ownership import ProfileDirectoryWriter, ProfileWriterUnavailable
from reverse_agent.model_access.store import ModelProfileStore
from reverse_agent.platform_v1 import group_sync, trusted_host


_NATIVE = {"name": "Fixture", "provider": "codex", "auth_method": "external_cli_session",
           "base_url": "https://example.invalid"}
_HOST = """
import json, sys
from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost
try:
    host = CombinedTrustedHost(task_db_path=sys.argv[1], vault=None,
                               model_control_port=0, task_api_port=0)
except ValueError as exc:
    print(str(exc), flush=True)
    sys.exit(75)
try:
    host.start(coordinator_paused=True)
    print(json.dumps([host.model_control_url, host.task_api_url]), flush=True)
    sys.stdin.readline()
finally:
    host.stop()
"""


def _host(db):
    return trusted_host.CombinedTrustedHost(
        task_db_path=str(db), vault=None, model_control_port=0, task_api_port=0)


def _child(db, **kwargs):
    env = {**os.environ, "REVERSE_AGENT_AUTONOMOUS": "0", "REVERSE_AGENT_MAGPIE": "0",
           "REVERSE_AGENT_CODEX_ENABLED": "0", "REVERSE_AGENT_CLAUDE_CODE_ENABLED": "0",
           "REVERSE_AGENT_MULTI_ACCOUNT_ENABLED": "0"}
    return subprocess.Popen([sys.executable, "-u", "-c", _HOST, str(db)], env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, **kwargs)


def _end(proc, *, abrupt=False):
    if abrupt:
        proc.kill()
    result = proc.communicate(None if abrupt else "stop\n", timeout=15)
    assert (proc.returncode != 0 if abrupt else proc.returncode == 0), result


def _wait_for_writer_to_drain(host):
    deadline = monotonic() + 5
    while not host._profile_writer.drained and monotonic() < deadline:
        sleep(0.01)
    assert host._profile_writer.drained


def _update(host, account):
    request = Request(host.model_control_url + "/api/connections/native",
                      method="PUT", data=json.dumps(dict(_NATIVE, account_ref=account)).encode(),
                      headers={"Content-Type": "application/json", "Origin": "http://127.0.0.1:4173"})
    with urlopen(request, timeout=10) as response:
        return json.load(response)


@pytest.mark.parametrize("abrupt", [False, True])
def test_one_profile_writer_across_processes_despite_different_database_and_ports(tmp_path, abrupt):
    shared = tmp_path / "shared"
    other = tmp_path / "independent"
    first = _child(shared / "first.sqlite3")
    try:
        first_ports = json.loads(first.stdout.readline())
        second = _child(shared / "different.sqlite3")
        output, error = second.communicate("stop\n", timeout=10)
        assert (second.returncode, output.strip(), error) == (75, "model_configuration_in_use", "")
        assert not (shared / "different.sqlite3").exists()
        independent = _child(other / "different.sqlite3")
        try:
            assert not set(first_ports).intersection(json.loads(independent.stdout.readline()))
        finally:
            _end(independent)
    finally:
        _end(first, abrupt=abrupt)
    successor = _child(shared / "next.sqlite3")
    try:
        assert len(json.loads(successor.stdout.readline())) == 2
    finally:
        _end(successor)


def test_online_apply_uses_owner_and_offline_conflict_precedes_any_side_effect(tmp_path):
    state = tmp_path / "model_setup_state.json"
    host = _host(tmp_path / "tasks.sqlite3")
    host.start(coordinator_paused=True)
    try:
        assert _update(host, "before")["account_ref"] == "before"
        profiles = host._store
        profiles.upsert_connection({"connection_id": "magpie", "name": "fixture",
                                    "provider": "openai-compatible", "auth_method": "none",
                                    "base_url": "http://127.0.0.1:17891"})
        group = "group/nerelan-ownership"
        plan = {"groups": {group: {"members": ["fixture/model"], "identity": "fixture"}},
                "diff": {"added": [group]}}
        side_effects = []
        def fake_magpie(command):
            side_effects.append(command)
            return 0, "", ""

        with pytest.raises(ProfileWriterUnavailable, match="model_configuration_in_use"):
            group_sync.apply_group_sync(plan, state_path=state, magpie_runner=fake_magpie)
        with pytest.raises(ProfileWriterUnavailable, match="model_configuration_in_use"):
            ModelProfileStore(state).upsert_connection(dict(_NATIVE, connection_id="native", account_ref="foreign"))
        assert ModelProfileStore(state).get_connection_public("native")["account_ref"] == "before"
        assert side_effects == []
        assert not state.with_name("model_routing_overrides.json").exists()

        live = group_sync.apply_group_sync(plan, state_path=state, store=profiles, magpie_runner=fake_magpie)
        assert live["overrides_updated"] == [group]
        assert set(live["bindings_created"]) == {"opencode", "codex", "claude_code"}
    finally:
        host.stop()

    result = group_sync.apply_group_sync(plan, state_path=state, magpie_runner=fake_magpie)
    assert result["overrides_updated"] == [group]
    assert ModelProfileStore(state).get_connection_public("native")["account_ref"] == "before"


def test_new_host_cannot_take_over_while_old_mutation_drains(tmp_path, monkeypatch):
    from reverse_agent.model_access import store as stores

    state = tmp_path / "model_setup_state.json"
    one = _host(tmp_path / "one.sqlite3")
    one.start(coordinator_paused=True)
    entered, release = Event(), Event()
    atomic = stores._write_atomic

    def paused(data, path):
        if Path(path) == state:
            entered.set()
            assert release.wait(10)
        return atomic(data, path)

    with monkeypatch.context() as local, ThreadPoolExecutor(max_workers=1) as pool:
        local.setattr(stores, "_write_atomic", paused)
        request = pool.submit(_update, one, "old-in-flight")
        try:
            assert entered.wait(5)
            one.stop()
            with pytest.raises(ProfileWriterUnavailable, match="model_configuration_in_use"):
                _host(tmp_path / "two.sqlite3")
            assert not (tmp_path / "two.sqlite3").exists()
        finally:
            release.set()
        assert request.result(timeout=10)["account_ref"] == "old-in-flight"
    _wait_for_writer_to_drain(one)

    two = _host(tmp_path / "two.sqlite3")
    two.start(coordinator_paused=True)
    try:
        assert _update(two, "successor")["account_ref"] == "successor"
    finally:
        two.stop()


def test_request_delayed_until_after_stop_cannot_write_replacement_configuration(tmp_path, monkeypatch):
    one = _host(tmp_path / "one.sqlite3")
    one.start(coordinator_paused=True)
    entered, release = Event(), Event()
    upsert = one._store.upsert_connection

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return upsert(*args, **kwargs)

    monkeypatch.setattr(one._store, "upsert_connection", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(_update, one, "late-previous-host")
        try:
            assert entered.wait(5)
            one.stop()
            with pytest.raises(ProfileWriterUnavailable, match="model_configuration_writer_draining"):
                one.start(coordinator_paused=True)
            with pytest.raises(ProfileWriterUnavailable, match="model_configuration_in_use"):
                _host(tmp_path / "two.sqlite3")
            release.set()
            with pytest.raises(HTTPError) as error:
                request.result(timeout=10)
            assert b"model_configuration_writer_stopped" in error.value.read()
            _wait_for_writer_to_drain(one)
            two = _host(tmp_path / "two.sqlite3")
            two.start(coordinator_paused=True)
            try:
                assert _update(two, "successor")["account_ref"] == "successor"
                state = tmp_path / "model_setup_state.json"
                assert ModelProfileStore(state).get_connection_public("native")["account_ref"] == "successor"
            finally:
                two.stop()
        finally:
            release.set()


def test_existing_profile_owner_blocks_first_adoption_and_symlink_alias(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    with ProfileDirectoryWriter(shared / "model_setup_state.json"):
        monkeypatch.delenv("REVERSE_AGENT_TASK_DB_PATH", raising=False)
        monkeypatch.delenv("REVERSE_AGENT_TASK_DB_DIR", raising=False)
        monkeypatch.setattr(trusted_host, "_default_task_db_path", lambda: str(shared / "tasks.sqlite3"))
        def never_adopt(*_):
            pytest.fail("attempted adoption before writer ownership")
        monkeypatch.setattr(trusted_host, "adopt_legacy_task_store", never_adopt)
        with pytest.raises(ProfileWriterUnavailable, match="model_configuration_in_use"):
            trusted_host.CombinedTrustedHost(vault=None)
        assert not (shared / "tasks.sqlite3").exists()
        if os.name != "nt":  # No symlink privileges are required on Windows.
            alias = tmp_path / "alias"
            alias.symlink_to(shared, target_is_directory=True)
            with pytest.raises(ProfileWriterUnavailable, match="model_configuration_in_use"):
                _host(alias / "other.sqlite3")


def test_stale_constructed_store_and_same_object_restart_refuse_to_overwrite(tmp_path):
    state = tmp_path / "model_setup_state.json"
    original = _host(tmp_path / "old.sqlite3")
    original.start(coordinator_paused=True)
    try:
        assert _update(original, "first")["account_ref"] == "first"
        stale = ModelProfileStore(state)
    finally:
        original.stop()
    fresh = ModelProfileStore(state)
    fresh.upsert_connection(dict(_NATIVE, connection_id="native", account_ref="offline"))
    with pytest.raises(ProfileWriterUnavailable, match="model_configuration_changed_reopen"):
        stale.upsert_connection(dict(_NATIVE, connection_id="native", account_ref="wrong"))
    with pytest.raises(ProfileWriterUnavailable, match="model_configuration_changed_reopen"):
        original.start(coordinator_paused=True)
    assert ModelProfileStore(state).get_connection_public("native")["account_ref"] == "offline"


def test_standalone_durable_model_control_refuses_before_socket_creation(tmp_path, monkeypatch):
    from reverse_agent.model_access import service

    state = tmp_path / "model_setup_state.json"
    def no_socket(*_, **__):
        pytest.fail("tried to bind a service port without configuration ownership")
    monkeypatch.setattr(service, "ExclusiveThreadingHTTPServer", no_socket)
    with ProfileDirectoryWriter(state):
        with pytest.raises(ProfileWriterUnavailable, match="model_configuration_in_use"):
            service.run_model_control_service(store=ModelProfileStore(state))


def test_periodic_sync_uses_host_profile_path_not_second_environment_directory(tmp_path, monkeypatch):
    actual = tmp_path / "actual"
    divergent = tmp_path / "divergent"
    divergent.mkdir()
    monkeypatch.setenv("REVERSE_AGENT_TASK_DB_DIR", str(divergent))
    one = _host(actual / "tasks.sqlite3")
    one.start(coordinator_paused=True)
    seen = []
    def capture(path, **kwargs):
        seen.append((path, kwargs["store"]))
        return False, {}
    monkeypatch.setattr(group_sync, "maybe_periodic_group_sync", capture)
    try:
        assert _update(one, "actual")["account_ref"] == "actual"
        one._coordinator._maybe_periodic_group_sync()
        assert seen == [(actual / "model_setup_state.json", one._store)]
        assert not (divergent / "model_routing_overrides.json").exists()
        monkeypatch.delenv("REVERSE_AGENT_TASK_DB_DIR")
        one._coordinator._maybe_periodic_group_sync()
        assert len(seen) == 1
    finally:
        one.stop()


@pytest.mark.skipif(os.name == "nt", reason="POSIX marker mode and symlink checks")
def test_unsafe_marker_is_refused_without_opening_another_database(tmp_path):
    marker = tmp_path / ".model-setup-writer.lock"
    sentinel = tmp_path / "fixture-target"
    sentinel.write_text("untouched")
    marker.symlink_to(sentinel)
    with pytest.raises(ProfileWriterUnavailable, match="model_configuration_lock_unsafe"):
        _host(tmp_path / "unsafe.sqlite3")
    assert sentinel.read_text() == "untouched"
    marker.unlink()
    marker.write_bytes(b"")
    marker.chmod(0o666)
    with pytest.raises(ProfileWriterUnavailable, match="model_configuration_lock_unsafe"):
        _host(tmp_path / "unsafe.sqlite3")
    assert marker.stat().st_mode & 0o777 == 0o666
    assert not (tmp_path / "unsafe.sqlite3").exists()


def test_standalone_apply_is_rejected_before_planning_but_dry_run_can_proceed(tmp_path, monkeypatch, capsys):
    state = tmp_path / "model_setup_state.json"
    calls = []
    def read_plan(**kwargs):
        calls.append(kwargs["state_path"])
        return {"groups": {}, "diff": {"added": [], "updated": [], "unchanged": [],
                                        "removed_unhealthy": [], "excluded_paid_subscription": []}}
    monkeypatch.setattr(group_sync, "run_group_sync", read_plan)
    with ProfileDirectoryWriter(state):
        assert group_sync.main(["--dry-run", "--json", "--state-path", str(state)]) == 0
        with pytest.raises(SystemExit) as error:
            group_sync.main(["--apply", "--json", "--state-path", str(state)])
        assert error.value.code == 2
        assert "model_configuration_in_use" in capsys.readouterr().err
        assert calls == [state]
    assert group_sync.main(["--apply", "--json", "--state-path", str(state)]) == 0
    assert calls == [state, state]


@pytest.mark.parametrize("mutation", ["repeat_connection_edit", "unlink_account"])
def test_standalone_native_listing_and_connection_writer_both_make_progress(tmp_path, monkeypatch, mutation):
    from contextlib import contextmanager
    from threading import Thread, current_thread
    from reverse_agent.model_access.service import discover_connection_models

    profiles = ModelProfileStore(tmp_path / "model_setup_state.json")
    connection = dict(_NATIVE, connection_id="native", account_ref="before")
    profiles.upsert_connection(connection)

    reader_in_listing, writer_at_gate, reader_at_gate, release_writer = (Event() for _ in range(4))
    written, listed, errors = [], [], []
    configuration_write = profiles.configuration_write

    @contextmanager
    def order():
        name = current_thread().name
        if name == "profile-listing-fixture":
            reader_at_gate.set()
        with configuration_write():
            if name == "profile-writing-fixture":
                writer_at_gate.set()
                assert release_writer.wait(5)
            yield

    def fixture_listing():
        reader_in_listing.set()
        assert writer_at_gate.wait(5)
        return ["gpt-6.3-astra"]

    def read():
        return discover_connection_models(store=profiles, connection_id="native", live_enabled=True,
                                          native_codex_listing=fixture_listing)

    def write():
        if mutation == "unlink_account":
            return profiles.set_native_account_link("native", None, {})
        return profiles.upsert_connection(connection)

    def run(action, output):
        try:
            output.append(action())
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(profiles, "configuration_write", order)
    reader = Thread(target=run, args=(read, listed), name="profile-listing-fixture", daemon=True)
    writer = Thread(target=run, args=(write, written), name="profile-writing-fixture", daemon=True)
    reader.start()
    assert reader_in_listing.wait(3)  # The managed listing itself holds neither lock.
    writer.start()
    try:
        assert writer_at_gate.wait(3)
        assert reader_at_gate.wait(3)  # Before the fix this reader already holds the profile lock.
    finally:
        release_writer.set()
    writer.join(timeout=3)
    reader.join(timeout=3)
    assert not (writer.is_alive() or reader.is_alive()), "profile configuration lock order deadlocked"
    assert errors == []
    assert len(written) == len(listed) == 1
    if mutation == "unlink_account":
        assert written[0].get("account_ref") is None
        assert listed[0]["status"] == "native_account_ambiguous"
    else:
        assert written[0]["account_ref"] == "before"
        assert listed[0]["status"] == "discovered"


def test_standalone_durable_model_control_reenters_with_same_clean_store(tmp_path, monkeypatch):
    from queue import Empty, Queue
    from reverse_agent.model_access import service

    profiles = ModelProfileStore(tmp_path / "model_setup_state.json")
    listeners = Queue()
    forbid_second_bind = Event()
    base_server = service.ExclusiveThreadingHTTPServer

    class LoopbackFixture(base_server):
        def __init__(self, addr, handler):
            assert not forbid_second_bind.is_set(), "conflicting service opened a socket"
            super().__init__((addr[0], 0), handler)
            listeners.put(self)

    monkeypatch.setattr(service, "ExclusiveThreadingHTTPServer", LoopbackFixture)
    with ThreadPoolExecutor(max_workers=1) as pool:
        for account in ("first", "after-restart"):
            serving = pool.submit(service.run_model_control_service, host="127.0.0.1", store=profiles)
            try:
                listener = listeners.get(timeout=5)
            except Empty:
                serving.result(timeout=1)  # Report startup error, not a queue timeout.
                raise
            try:
                port = listener.server_address[1]
                req = Request(f"http://127.0.0.1:{port}/api/connections/native",
                              method="PUT", data=json.dumps(dict(_NATIVE, account_ref=account)).encode(),
                              headers={"Content-Type": "application/json"})
                with urlopen(req, timeout=5) as response:
                    assert json.load(response)["account_ref"] == account
                forbid_second_bind.set()
                try:
                    with pytest.raises(ProfileWriterUnavailable, match="model_configuration_in_use"):
                        service.run_model_control_service(host="127.0.0.1", store=profiles)
                finally:
                    forbid_second_bind.clear()
            finally:
                listener.shutdown()
            serving.result(timeout=8)
    assert ModelProfileStore(profiles._state_path).get_connection_public("native")["account_ref"] == "after-restart"


def test_durable_partial_startup_releases_directory_without_disrupting_port_owner(tmp_path):
    import socket

    rejected = _host(tmp_path / "rejected.sqlite3")
    with socket.socket() as port_owner:
        port_owner.bind(("127.0.0.1", 0))
        port_owner.listen()
        port = port_owner.getsockname()[1]
        with pytest.raises(OSError):
            rejected.start(coordinator_paused=True, task_api_port=port)
        assert not rejected._started_servers
        assert rejected._profile_writer.drained
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass

        replacement = _host(tmp_path / "replacement.sqlite3")
        replacement.start(coordinator_paused=True)
        try:
            assert _update(replacement, "after-start-failure")["account_ref"] == "after-start-failure"
        finally:
            replacement.stop()


def test_attached_store_restart_after_overlapping_stamp_refresh(tmp_path, monkeypatch):
    state = tmp_path / "model_setup_state.json"
    captured, resume = Event(), Event()
    with ProfileDirectoryWriter(state) as first:
        store = ModelProfileStore(state, profile_writer=first)
        stamp = store._configuration_stamp

        def pause_first_snapshot():
            value = stamp()
            if not captured.is_set():
                captured.set()
                assert resume.wait(10)
            return value

        def edit(name):
            store.upsert_connection(dict(_NATIVE, connection_id=name, account_ref=name))

        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
            patch.setattr(store, "_configuration_stamp", pause_first_snapshot)
            earlier = pool.submit(edit, "first")
            try:
                assert captured.wait(5)
                # If the stamp is outside the mutation lock, force the newer
                # edit to finish before allowing the older stamp to publish.
                unlocked = store._lock.acquire(blocking=False)
                if unlocked:
                    store._lock.release()
                later = pool.submit(edit, "second")
                if unlocked:
                    later.result(timeout=5)
            finally:
                resume.set()
            earlier.result(timeout=5)
            later.result(timeout=5)

    with ProfileDirectoryWriter(state) as successor:
        store.attach_profile_writer(successor, previous=first)
        for name in ("first", "second"):
            assert store.get_connection_public(name)["account_ref"] == name
            assert ModelProfileStore(state).get_connection_public(name)["account_ref"] == name
