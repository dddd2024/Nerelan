"""Tests for #1551: native CLI runaway cap + meaningful-progress stall guard."""

from __future__ import annotations

import io
import json
import time
from pathlib import Path

import pytest

from reverse_agent.platform_v1.claude_executor import ClaudeCodeExecutor
from reverse_agent.platform_v1.claude_protocol import ClaudeStreamJson
from reverse_agent.platform_v1.codex_executor import CodexExecutor, CodexPreparedContext
from reverse_agent.platform_v1.codex_protocol import CodexJsonl, CodexProtocolError
from reverse_agent.platform_v1.task_runtime import ExecutorRuntimeError


def test_native_executors_allow_runaway_timeout_only_with_stall_guard():
    ex = CodexExecutor(model_id="gpt-5", timeout=24 * 3600, stall_seconds=600)
    assert ex._timeout == 24 * 3600
    assert ex._stall_seconds == 600.0

    cl = ClaudeCodeExecutor(model_id="sonnet", timeout=24 * 3600, stall_seconds=600)
    assert cl._timeout == 24 * 3600

    with pytest.raises(ExecutorRuntimeError, match="codex_timeout_invalid"):
        CodexExecutor(model_id="gpt-5", timeout=3601, stall_seconds=None)

    with pytest.raises(ExecutorRuntimeError, match="claude_code_timeout_invalid"):
        ClaudeCodeExecutor(model_id="sonnet", timeout=3601, stall_seconds=0)

    with pytest.raises(ExecutorRuntimeError, match="codex_timeout_invalid"):
        CodexExecutor(model_id="gpt-5", timeout=24 * 3600 + 1, stall_seconds=600)


def test_codex_and_claude_progress_seq_ignores_non_progress_noise():
    cp = CodexJsonl()
    assert cp.progress_seq == 0
    cp.feed(b"\n")
    assert cp.progress_seq == 0
    cp.feed(json.dumps({"type": "thread.started", "thread_id": "t-1"}).encode() + b"\n")
    assert cp.progress_seq == 1
    cp.feed(json.dumps({"type": "turn.started"}).encode() + b"\n")
    assert cp.progress_seq == 2
    # Reconnect diagnostic error does NOT count as forward progress.
    cp.feed(json.dumps({"type": "error", "message": "Reconnecting... 1/5"}).encode() + b"\n")
    assert cp.progress_seq == 2
    # Real item progress DOES advance progress_seq.
    cp.feed(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}}).encode() + b"\n")
    assert cp.progress_seq == 3

    clp = ClaudeStreamJson()
    assert clp.progress_seq == 0
    clp.feed(b"\n")
    assert clp.progress_seq == 0
    clp.feed(json.dumps({"type": "system", "subtype": "init", "session_id": "s-1"}).encode() + b"\n")
    assert clp.progress_seq == 1
    # Rate limit notices do NOT count as forward progress.
    clp.feed(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "rateLimitType": "five_hour"}}).encode() + b"\n")
    assert clp.progress_seq == 1
    clp.feed(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}}).encode() + b"\n")
    assert clp.progress_seq == 2


class _FakePipe:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    def read1(self, _n=4096):
        if not self._chunks:
            return b""
        delay, data = self._chunks.pop(0)
        if delay:
            time.sleep(delay)
        return data

    def close(self):
        pass


class _FakeProc:
    def __init__(self, out_chunks, err_chunks=()):
        self.pid = 99999
        self.stdin = io.BytesIO()
        self.stdout = _FakePipe(out_chunks)
        self.stderr = _FakePipe(err_chunks)
        self._killed = False

    def poll(self):
        return 0 if self._killed else None

    def kill(self):
        self._killed = True

    def wait(self, timeout=None):
        return 0


def test_stream_stalls_when_only_reconnect_errors_or_stderr_arrive(tmp_path, monkeypatch):
    monkeypatch.setattr("reverse_agent.platform_v1.functional_validation._terminate", lambda proc, job: proc.kill())
    monkeypatch.setattr("reverse_agent.platform_v1.codex_executor.os.name", "posix")

    # Emit thread.started + turn.started, then only reconnect error noise every 0.05s
    err_ev = json.dumps({"type": "error", "message": "Reconnecting..."}).encode() + b"\n"
    out_chunks = [
        (0.0, json.dumps({"type": "thread.started", "thread_id": "t-1"}).encode() + b"\n"),
        (0.0, json.dumps({"type": "turn.started"}).encode() + b"\n"),
        (0.05, err_ev),
        (0.05, err_ev),
        (0.05, err_ev),
        (0.05, err_ev),
        (0.5, b""),
    ]
    err_chunks = [(0.04, b"noisy stderr\n")] * 8
    proc = _FakeProc(out_chunks, err_chunks)
    ex = CodexExecutor(model_id="gpt-5", timeout=10.0, stall_seconds=0.15,
                       process_factory=lambda *a, **kw: proc)
    prepared = CodexPreparedContext(worktree=tmp_path, base_sha="a" * 40,
                                    execution_id="exec-1", cli_path="codex")
    parser = CodexJsonl()
    with pytest.raises(CodexProtocolError, match="executor_stalled"):
        ex._stream(prepared, "hello", parser)


def test_stream_survives_past_stall_window_when_real_progress_continues(tmp_path, monkeypatch):
    monkeypatch.setattr("reverse_agent.platform_v1.functional_validation._terminate", lambda proc, job: proc.kill())
    monkeypatch.setattr("reverse_agent.platform_v1.codex_executor.os.name", "posix")

    # Total runtime ~0.35s > stall_seconds=0.20s, but real item progress arrives every 0.08s
    item_ev = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "step"}}).encode() + b"\n"
    out_chunks = [
        (0.0, json.dumps({"type": "thread.started", "thread_id": "t-1"}).encode() + b"\n"),
        (0.05, json.dumps({"type": "turn.started"}).encode() + b"\n"),
        (0.08, item_ev),
        (0.08, item_ev),
        (0.08, item_ev),
        (0.08, json.dumps({"type": "turn.completed"}).encode() + b"\n"),
    ]
    proc = _FakeProc(out_chunks)
    ex = CodexExecutor(model_id="gpt-5", timeout=10.0, stall_seconds=0.20,
                       process_factory=lambda *a, **kw: proc)
    prepared = CodexPreparedContext(worktree=tmp_path, base_sha="a" * 40,
                                    execution_id="exec-1", cli_path="codex")
    parser = CodexJsonl()
    rc = ex._stream(prepared, "hello", parser)
    assert rc == 0
    assert parser.finish().completed is True


def test_build_executor_kwargs_grants_runaway_timeout_to_continuous_native_task(monkeypatch):
    from types import SimpleNamespace
    from reverse_agent.platform_v1 import durable_execution as de

    svc = de.DurableExecutionService.__new__(de.DurableExecutionService)
    svc.store = SimpleNamespace(get_task=lambda tid: SimpleNamespace(id=tid, branch="a" * 40))
    svc.binding_resolver = object()
    svc.lease_provider = None

    task = SimpleNamespace(id="t-1", executor_kind="codex", binding_ref="b1", branch="a" * 40)
    monkeypatch.setattr(de, "load_input_binding", lambda _t: None)
    monkeypatch.setattr("reverse_agent.platform_v1.model_profiles.recommended_timeout_seconds", lambda _s, _b: None)
    monkeypatch.setattr("reverse_agent.platform_v1.codex_executor.codex_executor_kwargs",
                        lambda *a, **kw: {"binding_resolution": object(), "repo_dir": "F:/r", "base_ref": "a" * 40})
    monkeypatch.setattr(de, "_require_native_owner_execution_binding", lambda *a, **kw: None)

    # Continuous Owner window + active stall guard -> 24 h runaway timeout
    monkeypatch.setattr(de, "_continuous_owner_task", lambda _s, _tid: True)
    monkeypatch.setattr("reverse_agent.platform_v1.opencode_executor.executor_stall_seconds", lambda: 900.0)
    kw_cont = svc._build_executor_kwargs(task)
    assert kw_cont["timeout"] == de.executor_runaway_seconds()

    # Non-continuous window -> ordinary bounded timeout (<= 3600)
    monkeypatch.setattr(de, "_continuous_owner_task", lambda _s, _tid: False)
    kw_ord = svc._build_executor_kwargs(task)
    assert kw_ord["timeout"] == de.executor_timeout_seconds()

    # Continuous window with stall guard disabled -> stays on ordinary bounded timeout
    monkeypatch.setattr(de, "_continuous_owner_task", lambda _s, _tid: True)
    monkeypatch.setattr("reverse_agent.platform_v1.opencode_executor.executor_stall_seconds", lambda: None)
    kw_nostall = svc._build_executor_kwargs(task)
    assert kw_nostall["timeout"] == de.executor_timeout_seconds()
