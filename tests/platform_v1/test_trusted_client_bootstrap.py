"""Native Node transport and private launcher boundaries; no actual browser."""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1.trusted_client import TrustedClient, client_environment

ROOT = Path(__file__).resolve().parents[2]
TOKEN = "a" * 64


def test_reopen_needs_signal_dead_child_and_live_private_session(monkeypatch):
    from reverse_agent.platform_v1.local_client_session import LocalClientSession

    clock = [0.0]
    session = LocalClientSession(ttl_seconds=10, clock=lambda: clock[0], token_factory=lambda: TOKEN)
    session.rotate()
    client = TrustedClient(node_executable="node", frontend_url="http://127.0.0.1:4173",
                           task_api_url="http://127.0.0.1:8766")
    pending = threading.Event()
    closed = []
    def consume(handle, timeout):
        assert handle == 70 and timeout == 0
        if pending.is_set():
            pending.clear()
            return 0
        return 258

    monkeypatch.setitem(sys.modules, "_winapi", SimpleNamespace(
        WaitForSingleObject=consume, WAIT_OBJECT_0=0, CloseHandle=closed.append))
    client._reopen_event = 70
    emitted = []

    class Process:
        def __init__(self, *args, **kwargs):
            self.stdin = io.BytesIO()
            self.pid = 1000 + len(emitted)
            self.exited = threading.Event()
            self.stdout = io.BytesIO(json.dumps({"state": "ready", "pid": self.pid}).encode() + b"\n")
            emitted.append(self)

        def poll(self):
            return 0 if self.exited.is_set() else None

        def wait(self, timeout=None):
            assert self.exited.wait(5)
            return 0

    monkeypatch.setattr(subprocess, "Popen", Process)
    # A Win32 process start timestamp is irrelevant to this in-memory test.
    monkeypatch.setattr("reverse_agent.platform_v1.trusted_client._start_filetime", lambda p: "123")
    try:
        session.deliver(client.start)
        assert client._ready.wait(2)
        pending.set()
        client.poll_reopen(session)
        assert len(emitted) == 1
        emitted[0].exited.set()
        client._reader.join(2)
        client.poll_reopen(session)
        assert client.pid is None and not client.ready
        assert len(emitted) == 1  # closing is not a request to restart
        pending.set()
        client.poll_reopen(session)
        assert client._ready.wait(2) and client.pid == 1001
        assert json.loads(emitted[1].stdin.getvalue())["capability"] == TOKEN
        emitted[1].exited.set()
        client._reader.join(2)
        clock[0] = 11
        pending.set()
        client.poll_reopen(session)
        assert len(emitted) == 2 and not client.ready and not session.accepts(TOKEN)
    finally:
        for process in emitted:
            process.exited.set()
        client.stop()
    assert closed == [70]


def test_native_node_transport_suite_is_blocking_and_provider_free():
    node = shutil.which("node")
    assert node, "required native Node capability unavailable"
    result = subprocess.run([node, "--test", "--test-reporter=tap", str(ROOT / "frontend/trusted-client.node-test.mjs")],
                            capture_output=True, timeout=90, cwd=ROOT / "frontend", env=client_environment())
    print(result.stdout.decode("utf-8", errors="replace"))
    assert result.returncode == 0, result.stdout.decode("utf-8", errors="replace") + result.stderr.decode("utf-8", errors="replace")
    assert b"# fail 0" in result.stdout


def test_production_dependency_is_exact_and_existing_lock_is_consistent():
    package = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "frontend/package-lock.json").read_text(encoding="utf-8"))
    assert package["dependencies"]["playwright-core"] == "1.62.1"
    assert lock["packages"][""]["dependencies"]["playwright-core"] == "1.62.1"
    installed = lock["packages"]["node_modules/playwright-core"]
    assert installed["version"] == "1.62.1" and not installed.get("dev", False)


@pytest.mark.parametrize("key", ["NODE_OPTIONS", "DEBUG", "PWDEBUG", "HTTP_PROXY", "OPENAI_API_KEY", "X_NERELAN_CLIENT_CAPABILITY"])
def test_native_child_environment_excludes_credentials_and_debug_loaders(monkeypatch, key):
    monkeypatch.setenv(key, TOKEN)
    environment = client_environment()
    assert key not in environment and TOKEN not in environment.values()


@pytest.mark.parametrize("daily", [None, "b" * 40])
def test_only_private_stdin_receives_client_capability(monkeypatch, daily):
    if daily:
        monkeypatch.setenv("VITE_NERELAN_DAILY_SHA", daily)
    else:
        monkeypatch.delenv("VITE_NERELAN_DAILY_SHA", raising=False)
    captured = {}
    finished = threading.Event()
    class FakeProcess:
        pid = 12345
        def __init__(self):
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO(b'{"state":"ready","pid":12345}\n')
        def poll(self): return 0 if finished.is_set() else None
        def wait(self, timeout=None):
            if timeout is not None: finished.set()
            else: finished.wait(timeout=3)
            return 0
    process = FakeProcess()
    def popen(argv, **kwargs):
        captured.update(argv=argv, options=kwargs)
        return process
    monkeypatch.setattr(subprocess, "Popen", popen)
    client = TrustedClient(node_executable="node", frontend_url="http://127.0.0.1:4173", task_api_url="http://127.0.0.1:8766")
    try:
        client.start(TOKEN)
        packet = json.loads(process.stdin.getvalue())
        assert packet.get("daily_sha") == daily
        assert packet["capability"] == TOKEN
        assert TOKEN not in json.dumps(captured) and TOKEN not in repr(client)
        assert captured["options"]["close_fds"] is True
        assert captured["options"]["stderr"] == subprocess.DEVNULL
    finally:
        client.stop()
        finished.set()
    assert client.pid is None and not client.ready


def test_bootstrap_failure_revokes_delivery_without_sensitive_exception_context(monkeypatch):
    def fail(*args, **kwargs): raise OSError(TOKEN)
    monkeypatch.setattr(subprocess, "Popen", fail)
    client = TrustedClient(node_executable="node", frontend_url="http://127.0.0.1:4173", task_api_url="http://127.0.0.1:8766")
    with pytest.raises(RuntimeError) as error:
        client.start(TOKEN)
    assert str(error.value) == "trusted_client_bootstrap_failed"
    assert error.value.__context__ is None


@pytest.mark.parametrize("url", ["https://127.0.0.1:4173", "http://evil.example:4173", "http://u:p@127.0.0.1:4173", "http://127.0.0.1:4173/?cap=" + TOKEN])
def test_invalid_bootstrap_target_is_rejected_without_echo(url):
    with pytest.raises(ValueError) as error:
        TrustedClient(node_executable="node", frontend_url=url, task_api_url="http://127.0.0.1:8766")
    assert str(error.value) == "trusted_client_configuration_invalid"
