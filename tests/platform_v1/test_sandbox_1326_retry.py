"""Tests for bounded retry on transient Windows sandbox 1326 startup failures."""

from __future__ import annotations

import io
import json
from pathlib import Path

from reverse_agent.platform_v1.codex_executor import (
    CodexExecutor,
    CodexPreparedContext,
    _is_transient_sandbox_1326,
)
from reverse_agent.platform_v1.codex_protocol import CodexJsonl


class _FakePipe:
    def __init__(self, data: bytes):
        self._data = data
        self._sent = False

    def read1(self, _n=4096):
        if self._sent:
            return b""
        self._sent = True
        return self._data

    def close(self):
        pass


class _FakeProc:
    def __init__(self, rc: int, stdout: bytes = b"", stderr: bytes = b""):
        self.pid = 99999
        self._rc = rc
        self.stdin = io.BytesIO()
        self.stdout = _FakePipe(stdout)
        self.stderr = _FakePipe(stderr)

    def poll(self):
        return self._rc

    def kill(self):
        pass

    def wait(self, timeout=None):
        return self._rc


def test_is_transient_sandbox_1326_matcher():
    assert _is_transient_sandbox_1326(b"CreateProcessWithLogonW failed: os error 1326\n") is True
    assert _is_transient_sandbox_1326(b"ordinary error exit 1\n") is False
    assert _is_transient_sandbox_1326(b"") is False


def test_stream_retries_sandbox_1326_before_session_start_and_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr("reverse_agent.platform_v1.functional_validation._terminate", lambda proc, job: None)
    monkeypatch.setattr("reverse_agent.platform_v1.codex_executor.os.name", "posix")
    monkeypatch.setattr("reverse_agent.platform_v1.codex_executor._SANDBOX_1326_BACKOFF_SECONDS", (0.0, 0.0))

    ok_stream = (
        json.dumps({"type": "thread.started", "thread_id": "t-1"}).encode() + b"\n"
        + json.dumps({"type": "turn.started"}).encode() + b"\n"
        + json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}).encode() + b"\n"
        + json.dumps({"type": "turn.completed"}).encode() + b"\n"
    )
    procs = [
        _FakeProc(1, stderr=b"CreateProcessWithLogonW failed: os error 1326\n"),
        _FakeProc(0, stdout=ok_stream),
    ]
    calls = []

    def factory(*a, **kw):
        calls.append(1)
        return procs.pop(0)

    ex = CodexExecutor(model_id="gpt-5", timeout=10.0, process_factory=factory)
    prepared = CodexPreparedContext(worktree=tmp_path, base_sha="a" * 40, execution_id="exec-1", cli_path="codex")
    parser = CodexJsonl()
    rc = ex._stream(prepared, "hi", parser)
    assert rc == 0
    assert len(calls) == 2
    assert parser.finish().completed is True


def test_stream_never_retries_after_session_started_or_non_1326(tmp_path, monkeypatch):
    monkeypatch.setattr("reverse_agent.platform_v1.functional_validation._terminate", lambda proc, job: None)
    monkeypatch.setattr("reverse_agent.platform_v1.codex_executor.os.name", "posix")
    monkeypatch.setattr("reverse_agent.platform_v1.codex_executor._SANDBOX_1326_BACKOFF_SECONDS", (0.0, 0.0))

    started = json.dumps({"type": "thread.started", "thread_id": "t-1"}).encode() + b"\n"
    calls = []

    def factory(*a, **kw):
        calls.append(1)
        return _FakeProc(1, stdout=started, stderr=b"CreateProcessWithLogonW failed: os error 1326\n")

    ex = CodexExecutor(model_id="gpt-5", timeout=10.0, process_factory=factory)
    prepared = CodexPreparedContext(worktree=tmp_path, base_sha="a" * 40, execution_id="exec-1", cli_path="codex")
    parser = CodexJsonl()
    rc = ex._stream(prepared, "hi", parser)
    assert rc == 1
    assert len(calls) == 1
