from __future__ import annotations

import base64
from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
from threading import Event, Thread
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from reverse_agent.platform_v1.opencode_server_transport import (
    _DeadlineReader,
    _DeadlineSSEStream,
    OpenCodeServerClient,
    OpenCodeServerTransportError,
    ServerToolMilestone,
    ServerTransportResult,
    run_managed_server_role,
)


PASSWORD = "test-only-password"
AUTH = "Basic " + base64.b64encode(
    f"reverse-agent:{PASSWORD}".encode("utf-8")
).decode("ascii")


class _State:
    def __init__(self, directory: str, *, abort_result: bool = True) -> None:
        self.directory = directory
        self.abort_result = abort_result
        self.prompted = Event()
        self.calls: list[tuple[str, str]] = []
        self.prompt_body: dict[str, Any] = {}
        self.events: list[dict[str, Any]] = []
        self.auth_methods: Any = {
            "openai": [
                {"type": "api", "label": "API key"},
                {"type": "oauth", "label": "ChatGPT Plus/Pro"},
            ]
        }
        self.oauth_authorization: Any = {
            "url": "https://auth.example.test/authorize?state=opaque",
            "method": "code",
            "instructions": "Paste the returned code.",
        }
        self.oauth_callback_result: Any = True
        self.oauth_bodies: list[dict[str, Any]] = []


def _handler(state: _State):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            return

        def _auth(self) -> bool:
            assert self.headers.get("Authorization") == AUTH
            return True

        def _json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            self._auth()
            parsed = urlsplit(self.path)
            state.calls.append(("GET", parsed.path))
            if parsed.path == "/global/health":
                self._json(200, {"healthy": True, "version": "test-1"})
                return
            if parsed.path == "/provider/auth":
                assert parse_qs(parsed.query)["directory"] == [state.directory]
                self._json(200, state.auth_methods)
                return
            if parsed.path == "/event":
                assert parse_qs(parsed.query)["directory"] == [state.directory]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(
                    b'data: {"type":"server.connected","properties":{}}\n\n'
                )
                self.wfile.flush()
                assert state.prompted.wait(2.0)
                for event in state.events:
                    raw = json.dumps(event, separators=(",", ":")).encode("utf-8")
                    self.wfile.write(b"data: " + raw + b"\n\n")
                    self.wfile.flush()
                self.close_connection = True
                return
            self._json(404, {"error": "not-found"})

        def do_POST(self) -> None:  # noqa: N802
            self._auth()
            parsed = urlsplit(self.path)
            state.calls.append(("POST", parsed.path))
            query = parse_qs(parsed.query)
            if parsed.path != "/instance/dispose":
                assert query["directory"] == [state.directory]
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length)) if length else None
            if parsed.path == "/session":
                self._json(
                    200,
                    {
                        "id": "session-exact",
                        "directory": state.directory,
                        "title": body["title"],
                    },
                )
                return
            if parsed.path == "/session/session-exact/prompt_async":
                state.prompt_body = body
                state.prompted.set()
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if parsed.path == "/session/session-exact/abort":
                self._json(200, state.abort_result)
                return
            if parsed.path == "/instance/dispose":
                self._json(200, True)
                return
            if parsed.path == "/provider/openai/oauth/authorize":
                state.oauth_bodies.append(body)
                self._json(200, state.oauth_authorization)
                return
            if parsed.path == "/provider/openai/oauth/callback":
                state.oauth_bodies.append(body)
                self._json(200, state.oauth_callback_result)
                return
            self._json(404, {"error": "not-found"})

    return Handler


@contextmanager
def _fake_server(state: _State):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _usage_event(session_id: str = "session-exact") -> dict[str, Any]:
    return {
        "type": "message.updated",
        "properties": {
            "info": {
                "id": "message-one",
                "sessionID": session_id,
                "role": "assistant",
                "time": {"completed": 123},
                "cost": 0.125,
                "tokens": {
                    "input": 2,
                    "output": 3,
                    "reasoning": 4,
                    "cache": {"read": 5, "write": 6, "secret": "CACHE_SENTINEL"},
                },
                "password": "TOP_LEVEL_SENTINEL",
                "response": "must never cross the usage callback",
            }
        },
    }


def _client(base_url: str) -> OpenCodeServerClient:
    return OpenCodeServerClient(
        base_url=base_url,
        username="reverse-agent",
        password=PASSWORD,
        timeout=3.0,
    )


def _timed_role(monkeypatch, chunks, *, timeout=100, idle_timeout=5, abort_result=True,
                usage_observer=None, progress_observer=None):
    """A fake clock and one-read response exercise the production SSE reader."""
    from types import SimpleNamespace
    import reverse_agent.platform_v1.opencode_server_transport as transport
    clock = [0.0]
    monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    class Response:
        def __init__(self):
            self.chunks = list(chunks)
            self.timeouts = []
            self.closed = False
            self.fp = SimpleNamespace(raw=SimpleNamespace(_sock=self))
        def settimeout(self, value):
            self.timeouts.append(value)
        def read1(self, limit):
            if not self.chunks:
                clock[0] += self.timeouts[-1]
                raise TimeoutError
            delay, content = self.chunks.pop(0)
            if delay >= self.timeouts[-1]:
                clock[0] += self.timeouts[-1]
                raise TimeoutError
            clock[0] += delay
            if len(content) > limit:
                self.chunks.insert(0, (0, content[limit:]))
            return content[:limit]
        def close(self):
            self.closed = True
    response = Response()
    client = OpenCodeServerClient(base_url="http://127.0.0.1:12345", username="test", password=PASSWORD,
                                  timeout=timeout, idle_timeout=idle_timeout)
    monkeypatch.setattr(client, "health", lambda **kw: "test")
    monkeypatch.setattr(client, "_open_sse", lambda **kw: response)
    monkeypatch.setattr(client, "create_session", lambda **kw: "session-exact")
    monkeypatch.setattr(client, "prompt_async", lambda **kw: None)
    calls = []
    def abort(**kwargs):
        calls.append(kwargs)
        if abort_result is None:
            raise OpenCodeServerTransportError("server_http_request_failed")
        return abort_result
    monkeypatch.setattr(client, "abort", abort)
    def run():
        return client.run_role(directory=".", title="test", prompt="PROMPT_SENTINEL", provider_id="p",
                               model_id="m", agent="", usage_observer=usage_observer or (lambda _: False),
                               progress_observer=progress_observer)
    run.client = client
    return run, response, calls, clock


def _event(kind, properties=None):
    return b"data: " + json.dumps({"type": kind, "properties": properties or {}}).encode() + b"\n\n"


@pytest.mark.parametrize("abort_result", [True, False, None])
@pytest.mark.parametrize("status", [
    {"message": "Too Many Requests PROVIDER_SENTINEL"},
    {"message": "PROVIDER_SENTINEL", "action": {"reason": "account_rate_limit"}},
    {"message": "PROVIDER_SENTINEL: rpm exhausted (429: you can retry your request)"},
    {"message": "PROVIDER_SENTINEL: OpenCode Zen Free: Free usage limit reached. Free models work in OpenCode; subscribe to OpenCode Go (out of its allowance: not asked again before 07:06 UTC-4)"},
    {"message": "PROVIDER_SENTINEL (out of its allowance: not asked again before 07:06 UTC-4)"},
    {"message": "PROVIDER_SENTINEL: Trae CN: Your requests have exceeded the quota. (HTTP 429, rate_limit_error)"},
])
def test_session_retry_rate_limit_exits_before_idle_timeout(monkeypatch, status, abort_result):
    retry = {"type": "retry", "attempt": 1, "next": 1_800_000_000_000, **status}
    run, stream, calls, clock = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, _event("session.status", {"sessionID": "session-exact", "status": retry})),
        (6, _event("session.idle", {"sessionID": "session-exact"})),
    ], abort_result=abort_result)
    result = run()
    assert not result.success
    assert result.failure_classification == "api_error_429"
    assert result.abort_state == ("STREAM_ABORT_CONFIRMED" if abort_result else "STREAM_ABORT_UNKNOWN")
    assert clock[0] == 1
    assert len(calls) == 1 and calls[0]["session_id"] == "session-exact"
    assert stream.closed
    assert "PROVIDER_SENTINEL" not in repr(result)


@pytest.mark.parametrize("message", ["connection reset"])
def test_unrecognized_retry_and_other_sessions_do_not_abort(monkeypatch, message):
    run, _, calls, _ = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, _event("session.status", {
            "sessionID": "foreign", "status": {"type": "retry", "message": "Too Many Requests"},
        })),
        (1, _event("session.status", {
            "sessionID": "session-exact", "status": {"type": "retry", "message": message},
        })),
        (1, _event("session.idle", {"sessionID": "session-exact"})),
    ])
    assert run().success
    assert calls == []


@pytest.mark.parametrize("abort_result", [True, False])
def test_session_retry_no_credits_aborts_immediately(monkeypatch, abort_result):
    retry = {"type": "retry", "attempt": 1, "message": "HTTP 429 Credits exhausted"}
    run, stream, calls, clock = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, _event("session.status", {"sessionID": "session-exact", "status": retry})),
        (6, _event("session.idle", {"sessionID": "session-exact"})),
    ], abort_result=abort_result)
    result = run()
    assert not result.success
    assert result.failure_classification == "provider_no_credits"
    assert result.abort_state == ("STREAM_ABORT_CONFIRMED" if abort_result else "STREAM_ABORT_UNKNOWN")
    assert clock[0] == 1
    assert len(calls) == 1 and calls[0]["session_id"] == "session-exact"
    assert stream.closed


@pytest.mark.parametrize("error_payload,expected", [
    ({"name": "APIError", "data": {"message": "OpenCode Zen Free: Free usage limit reached (out of its allowance: not asked again before 07:06 UTC-4)"}}, "api_error_429"),
    ({"message": "Too Many Requests"}, "api_error_429"),
    ("out of its allowance", "api_error_429"),
    ({"name": "APIError", "data": {"message": "HTTP 429 Credits exhausted"}}, "provider_no_credits"),
    ({"message": "Internal model execution failed"}, "server_session_error"),
])
def test_session_error_classifies_rate_limit_without_masking_billing_or_generic_errors(monkeypatch, error_payload, expected):
    run, stream, _, _ = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, _event("session.error", {"sessionID": "session-exact", "error": error_payload})),
    ])
    result = run()
    assert not result.success
    assert result.failure_classification == expected
    assert stream.closed


def test_rate_limit_results_extract_validated_reset_timestamp(monkeypatch):
    from datetime import datetime
    from reverse_agent.platform_v1 import codex_protocol

    fixed_now = datetime.fromisoformat("2026-11-22T06:00:00-04:00")
    monkeypatch.setattr(codex_protocol, "local_now", lambda: fixed_now)
    magpie_msg = (
        "OpenCode Zen Free: Free usage limit reached "
        "(out of its allowance: not asked again before 07:06 UTC-4)"
    )

    run_retry, _, _, _ = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, _event("session.status", {
            "sessionID": "session-exact",
            "status": {"type": "retry", "attempt": 1, "message": magpie_msg},
        })),
    ])
    retry_res = run_retry()
    assert retry_res.failure_classification == "api_error_429"
    assert retry_res.failure_reset_at == "2026-11-22T11:06:00Z"

    run_err, _, _, _ = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, _event("session.error", {
            "sessionID": "session-exact",
            "error": {"name": "APIError", "data": {"message": magpie_msg}},
        })),
    ])
    err_res = run_err()
    assert err_res.failure_classification == "api_error_429"
    assert err_res.failure_reset_at == "2026-11-22T11:06:00Z"

    run_no_reset, _, _, _ = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, _event("session.error", {
            "sessionID": "session-exact",
            "error": {"message": "Too Many Requests"},
        })),
    ])
    assert run_no_reset().failure_reset_at == ""

    run_non_429, _, _, _ = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, _event("session.error", {
            "sessionID": "session-exact",
            "error": {"message": "Internal model execution failed (try again at 07:06 UTC-4)"},
        })),
    ])
    non_429_res = run_non_429()
    assert non_429_res.failure_classification == "server_session_error"
    assert non_429_res.failure_reset_at == ""


@pytest.mark.parametrize("oversized_event", [
    {
        "type": "message.updated",
        "properties": {
            "info": {
                "id": "msg-user-380k",
                "sessionID": "session-exact",
                "role": "user",
                "summary": {"diffs": [{"file": "a.py", "patch": "x" * 380_000}]},
            }
        },
    },
    {
        "type": "message.updated",
        "properties": {
            "info": {
                "id": "msg-user-1m5",
                "sessionID": "session-exact",
                "role": "user",
                "summary": {"diffs": [{"file": "a.py", "patch": "x" * 1_500_000}]},
            }
        },
    },
    {
        "type": "message.part.updated",
        "properties": {
            "part": {
                "id": "prt-read-1m5",
                "sessionID": "session-exact",
                "type": "tool",
                "state": {"status": "completed", "output": "y" * 1_500_000},
            }
        },
    },
])
def test_oversized_non_accounting_sse_events_are_tolerated_without_losing_usage(monkeypatch, oversized_event):
    observed = []
    run, stream, calls, _ = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, _event(oversized_event["type"], oversized_event["properties"])),
        (1, _event("message.updated", _usage_event()["properties"])),
        (1, _event("session.idle", {"sessionID": "session-exact"})),
    ], usage_observer=lambda info: observed.append(dict(info)) or False)
    result = run()
    assert result.success
    assert result.usage_event_count == 1
    assert len(observed) == 1
    assert calls == []
    assert stream.closed


@pytest.mark.parametrize("oversized_event", [
    {
        "type": "message.updated",
        "properties": {
            "info": {
                "id": "msg-assistant-1m5",
                "sessionID": "session-exact",
                "role": "assistant",
                "time": {"completed": 123},
                "padding": "z" * 1_500_000,
            }
        },
    },
    {
        "type": "session.status",
        "properties": {
            "sessionID": "session-exact",
            "status": {"type": "retry", "message": "x" * 1_500_000},
        },
    },
])
def test_oversized_accounting_or_control_sse_events_fail_closed(monkeypatch, oversized_event):
    run, stream, _, _ = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, _event(oversized_event["type"], oversized_event["properties"])),
    ])
    with pytest.raises(OpenCodeServerTransportError, match="server_event_too_large"):
        run()
    assert stream.closed


@pytest.mark.parametrize("abort_result", [True, False, None])
def test_idle_deadline_ignores_keepalives_and_foreign_session(monkeypatch, abort_result):
    run, stream, calls, clock = _timed_role(monkeypatch, [
        (0, _event("server.connected")), (2, b": keepalive\n\n"),
        (2, _event("message.part.delta", {"sessionID": "foreign", "field": "text", "delta": "SECRET"})),
        (2, _event("session.idle", {"sessionID": "session-exact"})),
    ], abort_result=abort_result)
    result = run()
    assert result.failure_classification == "server_stream_stalled" and clock[0] == 5
    assert result.abort_state == ("STREAM_ABORT_CONFIRMED" if abort_result else "STREAM_ABORT_UNKNOWN")
    assert len(calls) == 1 and calls[0]["session_id"] == "session-exact"
    assert stream.closed
    assert "SECRET" not in repr(result) and "PROMPT_SENTINEL" not in repr(result) and PASSWORD not in repr(result)


def test_session_progress_refreshes_idle_without_extending_total_deadline(monkeypatch):
    events = [(0, _event("server.connected")),
              (4, _event("message.part.delta", {"sessionID": "session-exact", "field": "text", "delta": "progress"})),
              (4, _event("session.idle", {"sessionID": "session-exact"}))]
    run, stream, calls, clock = _timed_role(monkeypatch, events)
    assert run().success and clock[0] == 8 and calls == [] and stream.closed
    run, stream, calls, clock = _timed_role(monkeypatch, events, timeout=7)
    result = run()
    assert result.failure_classification == "server_role_deadline_exceeded" and clock[0] == 7
    assert len(calls) == 1 and stream.closed


def test_session_progress_breadcrumbs_are_sparse_and_session_bound(monkeypatch):
    delta = {"sessionID": "session-exact", "field": "text", "delta": "CONTENT_SENTINEL"}
    tool = {"id": "prt_tool", "sessionID": "session-exact", "messageID": "msg_fixture",
            "type": "tool", "state": {"status": "running", "input": "INPUT_SENTINEL"}}
    first_tool = _event("message.part.updated", {"part": tool})
    updated_tool = _event("message.part.updated", {"part": {**tool, "state": {"status": "completed"}}})
    observed = []
    received = Event()

    def observe(kind, observed_at):
        assert observed_at.endswith('Z')
        observed.append(kind)
        if len(observed) == 4:
            received.set()

    run, stream, calls, _ = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, b": keepalive\n\n"),
        (1, _event("message.part.delta", {**delta, "sessionID": "foreign"})),
        (1, _event("message.part.delta", {**delta, "delta": ""})),
        (1, _event("message.part.delta", delta)),
        (1, first_tool),
        (60, _event("message.part.delta", {**delta, "sessionID": "foreign"})),
        (1, first_tool),
        (1, _event("message.updated", _usage_event()["properties"])),
        (60, updated_tool),
        (1, _event("session.idle", {"sessionID": "session-exact"})),
    ], timeout=180, idle_timeout=90, progress_observer=observe)
    assert run().success
    assert received.wait(2)
    assert observed[::2] == ["message.part.delta", "message.updated"]
    start, terminal = observed[1], observed[3]
    assert isinstance(start, ServerToolMilestone) and isinstance(terminal, ServerToolMilestone)
    assert (start.phase, terminal.phase) == ("START_REPORTED", "TERMINAL_REPORTED")
    assert start.observation_id == terminal.observation_id
    assert stream.closed and calls == []


@pytest.mark.parametrize("waits", [False, True])
def test_progress_observer_cannot_block_idle_or_fail_a_role(monkeypatch, waits):
    started, release, finished = Event(), Event(), Event()

    def observer(_, _observed_at):
        started.set()
        try:
            if waits:
                release.wait(5)
            raise RuntimeError("diagnostic sink failed")
        finally:
            finished.set()

    run, stream, calls, clock = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, _event("message.part.delta", {"sessionID": "session-exact", "field": "text", "delta": "progress"})),
        (1, _event("session.idle", {"sessionID": "session-exact"})),
    ], progress_observer=observer)
    try:
        assert run().success and clock[0] == 2
        assert stream.closed and calls == []
        assert started.wait(2)
        if waits:
            assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(2)


@pytest.mark.parametrize("advances", [False, True])
def test_deferred_server_breadcrumb_preserves_observation_time_and_durable_role(tmp_path, monkeypatch, advances):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    import reverse_agent.platform_v1.opencode_server_transport as transport
    from reverse_agent.platform_v1 import run_store
    from reverse_agent.platform_v1.durable_execution import _DurableFencedCallback
    from reverse_agent.platform_v1.run_read_model import _liveness

    receive_time = datetime(2026, 1, 1, 0, 0, 0, 125000, tzinfo=timezone.utc)
    check_time = receive_time.replace(minute=2)
    monkeypatch.setattr(transport, "datetime", SimpleNamespace(now=lambda _: receive_time))
    monkeypatch.setattr(run_store, "_utc_now", lambda: receive_time.isoformat())
    store = run_store.TaskStore(str(tmp_path / "events.sqlite3"))
    task = store.create_task(title="durable server", executor_kind="opencode", model_profile_ref="p/m")
    lease = store._acquire_durable_lease(task_id=task.id, execution_id=task.execution_id, lease_owner="worker")
    store._fenced_transition_to(lease.run_id, task.id, "RUNNING", lease.owner, lease.epoch)
    store._set_role_attempt(lease.run_id, "executor", 1, lease.owner, lease.epoch)
    store._conn.execute("UPDATE durable_runs SET heartbeat_at_ms = 0 WHERE run_id = ?", (lease.run_id,))
    callback = _DurableFencedCallback(store, lease.run_id, task.id, lease.owner, lease.epoch)
    persist = callback.bind_server_progress()
    started, release, finished = Event(), Event(), Event()

    def observer(kind, observed_at):
        started.set()
        try:
            if release.wait(5):
                persist(task.id, {
                    "type": "EXECUTOR_PROGRESS", "title": "OpenCode Server", "description": "Stream progress",
                    "observed_at": observed_at, "metadata": {
                        "transport_kind": "server", "progress_kind": "stream",
                        "execution_id": task.execution_id, "stream_event": kind,
                    },
                })
        finally:
            finished.set()

    run, _, _, _ = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, _event("message.part.delta", {"sessionID": "session-exact", "field": "text", "delta": "progress"})),
        (1, _event("session.idle", {"sessionID": "session-exact"})),
    ], progress_observer=observer)
    def liveness():
        events, _ = store.public_events(task.id)
        durable = store.get_latest_durable_run_observation(task.id)
        return _liveness(store.get_task(task.id), events, durable, check_time, stale_after=60)

    try:
        assert run().success and started.wait(2)
        assert liveness()["state"] == "STALE"
        if advances:
            store._set_role_attempt(lease.run_id, "reviewer", 2, lease.owner, lease.epoch)
        monkeypatch.setattr(run_store, "_utc_now", lambda: check_time.isoformat())
        release.set()
        assert finished.wait(2)
        events = [e for e in store.get_events(task.id) if e.type == "EXECUTOR_PROGRESS"]
        assert [e.timestamp for e in events] == ([] if advances else ["2026-01-01T00:00:00.125Z"])
        assert (liveness()["state"], liveness()["seconds_since_activity"]) == ("STALE", 120)
    finally:
        release.set()
        finished.wait(2)
        store._conn.close()


def test_repeated_identical_tool_update_is_not_fresh_progress(monkeypatch):
    tool = {"part": {"id": "tool", "sessionID": "session-exact", "type": "tool", "state": {"status": "running"}}}
    run, stream, calls, clock = _timed_role(monkeypatch, [
        (0, _event("server.connected")), (4, _event("message.part.updated", tool)),
        (4, _event("message.part.updated", tool)), (3, b": keepalive\n\n")])
    assert run().failure_classification == "server_stream_stalled" and clock[0] == 9
    assert stream.closed and len(calls) == 1


@pytest.mark.parametrize("kind", ["part", "message"])
def test_replay_beyond_recent_identity_capacity_cannot_extend_idle(monkeypatch, kind):
    def event(index):
        if kind == "part":
            return _event("message.part.updated", {"part": {
                "id": f"tool-{index}", "sessionID": "session-exact", "type": "tool",
                "state": {"status": "running"}}})
        properties = _usage_event()["properties"]
        properties["info"]["id"] = f"message-{index}"
        return _event("message.updated", properties)

    events = [event(index) for index in range(513)]
    chunks = [(0, _event("server.connected"))]
    chunks += [(0.001, data) for data in events] + [(0.05, data) for data in events]
    chunks.append((0.01, _event("session.idle", {"sessionID": "session-exact"})))
    run, stream, calls, clock = _timed_role(monkeypatch, chunks, idle_timeout=0.1)
    result = run()
    assert result.failure_classification == "server_stream_stalled"
    assert clock[0] == pytest.approx(0.613)
    assert stream.closed and len(calls) == 1


def test_new_and_updated_tools_keep_progress_beyond_recent_identity_capacity(monkeypatch):
    def update(index, state):
        return _event("message.part.updated", {"part": {
            "id": f"tool-{index}", "sessionID": "session-exact", "type": "tool",
            "state": {"status": state}}})

    chunks = [(0, _event("server.connected"))]
    chunks += [(0.04, update(index, "running")) for index in range(1024)]
    chunks += [(0.04, update(index, "completed")) for index in range(1024)]
    chunks.append((0.04, _event("session.idle", {"sessionID": "session-exact"})))
    run, stream, calls, _ = _timed_role(monkeypatch, chunks, idle_timeout=0.1)
    assert run().success
    assert stream.closed and calls == []


@pytest.mark.parametrize("stop", [False, True])
def test_saturated_progress_filter_stays_bounded_without_losing_usage(monkeypatch, stop):
    import reverse_agent.platform_v1.opencode_server_transport as transport

    progress = transport._ProgressFilter()
    size = len(progress.bits)
    progress.bits[:] = b"\xff" * size  # worst-case false positives are conservative
    monkeypatch.setattr(transport, "_ProgressFilter", lambda: progress)
    observed = []
    run, stream, calls, clock = _timed_role(monkeypatch, [
        (0, _event("server.connected")), (4, _event("message.updated", _usage_event()["properties"])),
        (4, _event("session.idle", {"sessionID": "session-exact"})),
    ], usage_observer=lambda info: observed.append(info) or stop)
    result = run()
    assert result.failure_classification == ("stream_budget_abort_confirmed" if stop else "server_stream_stalled")
    assert clock[0] == (4 if stop else 5)
    assert result.usage_event_count == len(observed) == 1
    assert stream.closed and len(calls) == 1
    assert len(progress.bits) == size == transport.PROGRESS_FILTER_BYTES


def test_dribbled_partial_sse_line_cannot_extend_idle_deadline(monkeypatch):
    run, stream, calls, clock = _timed_role(monkeypatch, [
        (0, _event("server.connected")), (2, b"data: {"), (2, b'"type":'), (2, b'"session.idle"}')])
    assert run().failure_classification == "server_stream_stalled" and clock[0] == 5
    assert stream.closed and len(calls) == 1


def test_alternating_identical_part_updates_do_not_refresh_idle(monkeypatch):
    tool_a = {
        "part": {
            "id": "tool-a",
            "sessionID": "session-exact",
            "type": "tool",
            "state": {"status": "running"},
        }
    }
    tool_b = {
        "part": {
            "id": "tool-b",
            "sessionID": "session-exact",
            "type": "tool",
            "state": {"status": "running"},
        }
    }
    run, stream, calls, clock = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (4, _event("message.part.updated", tool_a)),
        (4, _event("message.part.updated", tool_b)),
        (4, _event("message.part.updated", tool_a)),
        (4, _event("message.part.updated", tool_b)),
        (4, _event("session.idle", {"sessionID": "session-exact"})),
    ])
    result = run()
    assert result.failure_classification == "server_stream_stalled"
    assert clock[0] == 13
    assert result.abort_state == "STREAM_ABORT_CONFIRMED"
    assert stream.closed and len(calls) == 1


def test_replayed_completed_message_does_not_refresh_idle(monkeypatch):
    properties = _usage_event()["properties"]
    run, stream, calls, clock = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (4, _event("message.updated", properties)),
        (1, _event("message.updated", properties)),
        (4, b": keepalive\n\n"),
    ])
    result = run()
    assert result.failure_classification == "server_stream_stalled"
    assert clock[0] == 9
    assert result.usage_event_count == 1
    assert stream.closed and len(calls) == 1


def test_absolute_deadline_holds_below_real_chunked_framing() -> None:
    client_sock, peer_sock = socket.socketpair()
    stop = Event()

    def dribble() -> None:
        try:
            peer_sock.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
            )
            # HTTPResponse parses the chunk-size/extension line through a
            # buffered readline; dribbling bytes keeps that readline alive.
            for _ in range(200):
                if stop.is_set():
                    break
                peer_sock.sendall(b"a")
                time.sleep(0.02)
        except OSError:
            pass
        finally:
            peer_sock.close()

    responder = Thread(target=dribble, daemon=True)
    responder.start()
    response = http.client.HTTPResponse(client_sock, method="GET")
    try:
        response.begin()
        stream = _DeadlineSSEStream(response)
        stream.deadline = time.monotonic() + 0.1
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            stream.readline(1024)
        assert time.monotonic() - started < 0.5
    finally:
        stop.set()
        try:
            response.close()
        finally:
            client_sock.close()
        responder.join(timeout=2.0)


def test_dribbled_chunk_extension_times_out_near_absolute_deadline() -> None:
    """#1548/#1549 counterexample: one chunk-extension byte every 0.03 s.

    Before the fix a per-read relative timeout let this peer hold a 0.1 s
    absolute deadline open for about 0.366 s.  Each underlying read is now
    armed with the remaining absolute budget, so the read stops near 0.1 s.
    """

    client_sock, peer_sock = socket.socketpair()
    stop = Event()

    def dribble() -> None:
        try:
            peer_sock.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
                b"40;ext="
            )
            for _ in range(100):
                if stop.is_set():
                    break
                peer_sock.sendall(b"x")
                time.sleep(0.03)
        except OSError:
            pass
        finally:
            peer_sock.close()

    responder = Thread(target=dribble, daemon=True)
    responder.start()
    response = http.client.HTTPResponse(client_sock, method="GET")
    try:
        response.begin()
        stream = _DeadlineSSEStream(response)
        started = time.monotonic()
        stream.deadline = started + 0.1
        with pytest.raises(TimeoutError):
            stream.readline(1024)
        elapsed = time.monotonic() - started
        assert 0.09 <= elapsed < 0.25, elapsed
    finally:
        stop.set()
        try:
            response.close()
        finally:
            client_sock.close()
        responder.join(timeout=2.0)


def _chunked_socketpair(
    *, split_chunk_header: bool = False, chunk_extension: bool = False
) -> tuple[socket.socket, socket.socket, Thread]:
    """Open a real socketpair that serves one complete chunked SSE body."""

    client_sock, peer_sock = socket.socketpair()
    body = b'data: {"type":"server.connected","properties":{}}\n\n'

    def serve() -> None:
        try:
            peer_sock.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
            )
            size = b"%x" % len(body)
            if chunk_extension:
                size += b";chunk-ext=1"
            if split_chunk_header:
                # Deliver the chunk-size line across two reads so the
                # framing line is only complete after a second read.
                peer_sock.sendall(size[:1])
                time.sleep(0.05)
                peer_sock.sendall(size[1:] + b"\r\n")
            else:
                peer_sock.sendall(size + b"\r\n")
            peer_sock.sendall(body + b"\r\n")
            peer_sock.sendall(b"0\r\n\r\n")
        except OSError:
            pass
        finally:
            peer_sock.close()

    thread = Thread(target=serve, daemon=True)
    thread.start()
    return client_sock, peer_sock, thread


def _read_chunked_line(client_sock: socket.socket, peer_sock: socket.socket) -> bytes:
    response = http.client.HTTPResponse(client_sock, method="GET")
    try:
        response.begin()
        stream = _DeadlineSSEStream(response)
        stream.deadline = time.monotonic() + 5.0
        return stream.readline(1024)
    finally:
        response.close()
        client_sock.close()


def test_healthy_chunked_response_is_not_reported_as_incomplete_read() -> None:
    """A complete chunked session must not fail as IncompleteRead(0 bytes)."""

    client_sock, peer_sock, thread = _chunked_socketpair()
    try:
        line = _read_chunked_line(client_sock, peer_sock)
    finally:
        peer_sock.close()
        thread.join(timeout=2.0)

    assert line.startswith(b'data: {"type":"server.connected"')


def test_chunk_size_line_split_across_reads_is_reassembled() -> None:
    """A chunk-size line delivered in two reads must still frame the body."""

    client_sock, peer_sock, thread = _chunked_socketpair(split_chunk_header=True)
    try:
        line = _read_chunked_line(client_sock, peer_sock)
    finally:
        peer_sock.close()
        thread.join(timeout=2.0)

    assert line.startswith(b'data: {"type":"server.connected"')


def test_chunk_extension_line_does_not_break_framing() -> None:
    """A chunk-extension line must be stripped, not treated as payload."""

    client_sock, peer_sock, thread = _chunked_socketpair(chunk_extension=True)
    try:
        line = _read_chunked_line(client_sock, peer_sock)
    finally:
        peer_sock.close()
        thread.join(timeout=2.0)

    assert line.startswith(b'data: {"type":"server.connected"')


def test_peek_with_partial_pending_reads_forward_and_arms_deadline() -> None:
    """peek() must not spin on the bytes it already holds."""

    class FakeStream:
        def __init__(self) -> None:
            self.calls = 0

        def read1(self, size: int) -> bytes:
            self.calls += 1
            if self.calls > 2:
                raise TimeoutError("no more data")
            return b"ab"

    class FakeSocket:
        def __init__(self) -> None:
            self.timeouts: list[float] = []

        def settimeout(self, value: float) -> None:
            self.timeouts.append(value)

    stream = FakeStream()
    sock = FakeSocket()
    reader = _DeadlineReader(stream, sock, lambda: time.monotonic() + 5.0)
    reader.pending.extend(b"xy")

    with pytest.raises(TimeoutError):
        reader.peek(4096)

    # The held bytes survive, the underlying stream was actually read and
    # the loop terminated instead of re-inserting the same bytes forever.
    assert bytes(reader.pending[:2]) == b"xy"
    assert stream.calls > 1
    # Every read below the deadline armed the socket with the remaining
    # absolute budget instead of extending it.
    assert sock.timeouts
    assert all(0 < value <= 5.0 for value in sock.timeouts)


def test_peek_raises_when_the_absolute_deadline_has_passed() -> None:
    class EmptyStream:
        def read1(self, size: int) -> bytes:
            raise AssertionError("an expired deadline must not reach the socket")

    reader = _DeadlineReader(EmptyStream(), None, lambda: time.monotonic() - 1.0)
    reader.pending.extend(b"partial")

    with pytest.raises(TimeoutError):
        reader.peek(4096)


def test_peek_returns_pending_bytes_when_the_stream_is_exhausted() -> None:
    class EmptyStream:
        def read1(self, size: int) -> bytes:
            return b""

    reader = _DeadlineReader(EmptyStream(), None, lambda: time.monotonic() + 5.0)
    reader.pending.extend(b"partial")

    assert reader.peek(4096) == b"partial"
    assert bytes(reader.pending) == b"partial"


def test_server_client_runs_exact_session_and_projects_usage(tmp_path) -> None:
    state = _State(str(tmp_path.resolve()))
    state.events = [
        _usage_event("foreign-session"),
        _usage_event(),
        {"type": "session.idle", "properties": {"sessionID": "foreign-session"}},
        {"type": "session.idle", "properties": {"sessionID": "session-exact"}},
    ]
    observed: list[dict[str, Any]] = []
    with _fake_server(state) as base_url:
        result = _client(base_url).run_role(
            directory=state.directory,
            title="bounded",
            prompt="PROMPT_SENTINEL",
            provider_id="provider",
            model_id="model",
            agent="",
            usage_observer=lambda value: observed.append(dict(value)) or False,
        )

    assert result.success is True
    assert result.abort_state == "NOT_REQUESTED"
    assert result.usage_event_count == 1
    assert result.session_digest.startswith("session-")
    assert len(observed) == 1
    serialized = json.dumps(observed)
    assert "TOP_LEVEL_SENTINEL" not in serialized
    assert "CACHE_SENTINEL" not in serialized
    assert "response" not in serialized
    assert observed[0]["tokens"]["reasoning"] == 4
    assert state.prompt_body["parts"] == [
        {"type": "text", "text": "PROMPT_SENTINEL"}
    ]
    assert state.prompt_body["model"] == {
        "providerID": "provider",
        "modelID": "model",
    }


def test_provider_oauth_surface_is_bounded_and_sanitized(tmp_path) -> None:
    state = _State(str(tmp_path.resolve()))
    with _fake_server(state) as base_url:
        client = _client(base_url)
        methods = client.provider_auth_methods(
            directory=state.directory, provider_id="openai"
        )
        authorization = client.provider_oauth_authorize(
            directory=state.directory,
            provider_id="openai",
            method_index=methods[1].index,
        )
        completed = client.provider_oauth_callback(
            directory=state.directory,
            provider_id="openai",
            method_index=methods[1].index,
            code="TRANSIENT_CODE_SENTINEL",
        )

    assert [(method.index, method.type, method.label) for method in methods] == [
        (0, "api", "API key"),
        (1, "oauth", "ChatGPT Plus/Pro"),
    ]
    assert authorization.url.startswith("https://auth.example.test/")
    assert authorization.method == "code"
    assert completed is True
    assert state.oauth_bodies == [
        {"method": 1},
        {"method": 1, "code": "TRANSIENT_CODE_SENTINEL"},
    ]


@pytest.mark.parametrize(
    ("provider_id", "method_index"),
    [("../openai", 0), ("openai/other", 0), ("openai", -1), ("openai", True)],
)
def test_provider_oauth_rejects_unadvertised_path_inputs(
    tmp_path, provider_id: str, method_index: Any
) -> None:
    state = _State(str(tmp_path.resolve()))
    with _fake_server(state) as base_url:
        with pytest.raises(OpenCodeServerTransportError):
            _client(base_url).provider_oauth_authorize(
                directory=state.directory,
                provider_id=provider_id,
                method_index=method_index,
            )


@pytest.mark.parametrize(
    "authorization",
    [
        {"url": "http://auth.example.test", "method": "auto", "instructions": ""},
        {"url": "https://user:pass@auth.example.test", "method": "auto", "instructions": ""},
        {"url": "https://auth.example.test/#token", "method": "auto", "instructions": ""},
        {"url": "https://auth.example.test/", "method": "other", "instructions": ""},
    ],
)
def test_provider_oauth_rejects_invalid_authorization_response(
    tmp_path, authorization: dict[str, Any]
) -> None:
    state = _State(str(tmp_path.resolve()))
    state.oauth_authorization = authorization
    with _fake_server(state) as base_url:
        with pytest.raises(OpenCodeServerTransportError):
            _client(base_url).provider_oauth_authorize(
                directory=state.directory,
                provider_id="openai",
                method_index=1,
            )


@pytest.mark.parametrize(
    ("abort_result", "expected"),
    [(True, "STREAM_ABORT_CONFIRMED"), (False, "STREAM_ABORT_UNKNOWN")],
)
def test_threshold_requests_exactly_one_honest_abort(
    tmp_path, abort_result: bool, expected: str
) -> None:
    state = _State(str(tmp_path.resolve()), abort_result=abort_result)
    state.events = [_usage_event()]
    with _fake_server(state) as base_url:
        result = _client(base_url).run_role(
            directory=state.directory,
            title="bounded",
            prompt="bounded prompt",
            provider_id="provider",
            model_id="model",
            agent="",
            usage_observer=lambda _: True,
        )

    assert result.success is False
    assert result.abort_state == expected
    assert result.failure_classification == (
        "stream_budget_abort_confirmed"
        if abort_result
        else "stream_budget_abort_unknown"
    )
    assert state.calls.count(("POST", "/session/session-exact/abort")) == 1
    assert state.calls.count(("POST", "/session/session-exact/prompt_async")) == 1


def test_disconnect_before_idle_fails_closed(tmp_path) -> None:
    state = _State(str(tmp_path.resolve()))
    state.events = [_usage_event("foreign-session")]
    with _fake_server(state) as base_url:
        with pytest.raises(
            OpenCodeServerTransportError, match="server_event_disconnected"
        ):
            _client(base_url).run_role(
                directory=state.directory,
                title="bounded",
                prompt="bounded prompt",
                provider_id="provider",
                model_id="model",
                agent="",
                usage_observer=lambda _: False,
            )


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:4096",
        "http://example.com:4096",
        "http://user:pass@127.0.0.1:4096",
        "http://127.0.0.1:4096/path",
        "http://127.0.0.1:4096?secret=value",
    ],
)
def test_server_client_rejects_every_noncanonical_endpoint(url: str) -> None:
    with pytest.raises(OpenCodeServerTransportError):
        OpenCodeServerClient(
            base_url=url,
            username="reverse-agent",
            password=PASSWORD,
            timeout=1.0,
        )


def test_managed_process_uses_transient_auth_without_result_exposure(
    tmp_path, monkeypatch
) -> None:
    import reverse_agent.platform_v1.opencode_server_transport as transport

    captured: dict[str, Any] = {}

    class Process:
        def poll(self):
            return None

        def wait(self, timeout):
            return 0

        def terminate(self):
            raise AssertionError("healthy fake child should dispose cleanly")

        def kill(self):
            raise AssertionError("healthy fake child should not be killed")

    def fake_popen(argv, **kwargs):
        captured["argv"] = argv
        captured["env"] = kwargs["env"]
        return Process()

    class Client:
        def __init__(self, **kwargs):
            captured["client_password"] = kwargs["password"]

        def health(self, **kwargs):
            return "test-1"

        def run_role(self, **kwargs):
            return ServerTransportResult(success=True, server_version="test-1")

        def dispose(self, **kwargs):
            return True

    monkeypatch.setattr(transport, "_reserve_loopback_port", lambda: 45678)
    monkeypatch.setattr(transport.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(transport, "OpenCodeServerClient", Client)
    result = run_managed_server_role(
        cli_path="C:/tools/opencode.exe",
        is_cmd=False,
        cwd=str(tmp_path),
        child_env={"PATH": "C:/tools"},
        timeout=2.0,
        title="bounded",
        prompt="PROMPT_SENTINEL",
        provider_id="provider",
        model_id="model",
        agent="",
        usage_observer=lambda _: False,
    )

    password = captured["env"]["OPENCODE_SERVER_PASSWORD"]
    assert password == captured["client_password"]
    assert len(password) >= 32
    assert password not in repr(result)
    assert password not in json.dumps(captured["argv"])
    assert captured["argv"] == [
        "C:/tools/opencode.exe",
        "serve",
        "--hostname",
        "127.0.0.1",
        "--port",
        "45678",
    ]


@pytest.mark.parametrize("abort_result", [True, False])
@pytest.mark.parametrize("needs_kill", [False, True])
def test_stalled_managed_role_aborts_before_bounded_child_cleanup(
    monkeypatch, abort_result, needs_kill
) -> None:
    from subprocess import TimeoutExpired
    from unittest.mock import Mock, call
    import reverse_agent.platform_v1.opencode_server_transport as transport

    run, stream, _, _ = _timed_role(monkeypatch, [(0, _event("server.connected"))])
    trace = Mock()
    # Exercise both real client methods; disposal alone does not stop this child.
    monkeypatch.delattr(run.client, "abort")
    trace.request.side_effect = [abort_result, False]
    monkeypatch.setattr(run.client, "_json_request", trace.request)
    trace.close.side_effect = stream.close
    monkeypatch.setattr(stream, "close", trace.close)
    trace.child.wait.side_effect = [
        TimeoutExpired("opencode", 2.0) for _ in range(2 if needs_kill else 1)
    ] + [0]
    managed = transport.ManagedOpenCodeServer(trace.child, run.client, ".")
    monkeypatch.setattr(transport, "start_managed_server", lambda **kw: managed)

    result = run_managed_server_role(
        cli_path="opencode", is_cmd=False, cwd=".", child_env={}, timeout=100,
        title="test", prompt="test", provider_id="p", model_id="m", agent="",
        usage_observer=lambda _: False,
    )

    assert not result.success and result.failure_classification == "server_stream_stalled"
    assert result.abort_state == ("STREAM_ABORT_CONFIRMED" if abort_result else "STREAM_ABORT_UNKNOWN")
    expected = [
        call.request("POST", "/session/session-exact/abort", query={"directory": "."}, timeout=2.0),
        call.close(),
        call.request("POST", "/instance/dispose", query={"directory": "."}, timeout=2.0),
        call.child.wait(timeout=2.0),
        call.child.terminate(),
        call.child.wait(timeout=2.0),
    ]
    if needs_kill:
        expected.extend([call.child.kill(), call.child.wait(timeout=2.0)])
    assert trace.mock_calls == expected


def test_build_role_child_env_sets_pythondontwritebytecode_on_both_branches() -> None:
    from reverse_agent.platform_v1.opencode_executor import build_role_child_env

    parent = {"PATH": "C:/tools"}
    direct = build_role_child_env(parent, None, "coder")
    binding = build_role_child_env(parent, '{"provider":{}}', "coder")
    assert direct["PYTHONDONTWRITEBYTECODE"] == "1"
    assert binding["PYTHONDONTWRITEBYTECODE"] == "1"


def test_routing_availability_caches_no_credits_on_provider_no_credits(tmp_path) -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    host = CombinedTrustedHost.__new__(CombinedTrustedHost)
    host._store = SimpleNamespace(_state_path=str(tmp_path / "control.sqlite3"))
    binding = {
        "binding_id": "magpie-trae-cn-glm-5.3-max",
        "model_id": "openai-compatible/trae-cn/glm-5.3-max",
        "executor_id": "opencode",
        "native_endpoint": "",
    }
    connection = {
        "connection_id": "magpie",
        "base_url": "http://127.0.0.1:3425/v1",
        "auth_method": "none",
        "executor_provider_id": "openai-compatible",
    }
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    history = [{
        "status": "FAILED",
        "failure_classification": "provider_no_credits",
        "failure_detail": "",
        "updated_at": now_iso,
    }]
    result = host._routing_availability(
        binding,
        connection,
        allow_paid=True,
        cost_class="subscription",
        probe_allowed=False,
        history=history,
    )
    assert result["state"] == "UNAVAILABLE"
    assert result["reason"] == "no_credits"


def test_consecutive_identical_tool_calls_abort_with_executor_tool_loop(monkeypatch):
    chunks = [(0, _event("server.connected"))]
    for i in range(5):
        chunks.append((1, _event("message.part.updated", {
            "part": {
                "id": f"part-{i}",
                "sessionID": "session-exact",
                "type": "tool",
                "tool": "read",
                "state": {"status": "completed", "input": {"path": "same.py"}, "output": "identical"},
            }
        })))
    run, stream, calls, clock = _timed_role(monkeypatch, chunks, abort_result=True)
    result = run()
    assert not result.success
    assert result.failure_classification == "executor_tool_loop"
    assert result.abort_state == "STREAM_ABORT_CONFIRMED"
    assert len(calls) == 1 and calls[0]["session_id"] == "session-exact"
    assert stream.closed
    assert clock[0] == 5


def test_varied_tool_calls_do_not_trigger_executor_tool_loop(monkeypatch):
    chunks = [(0, _event("server.connected"))]
    for i in range(6):
        chunks.append((1, _event("message.part.updated", {
            "part": {
                "id": f"part-{i}",
                "sessionID": "session-exact",
                "type": "tool",
                "tool": "read",
                "state": {"status": "completed", "input": {"path": f"file-{i % 2}.py"}},
            }
        })))
    chunks.append((1, _event("session.idle", {"sessionID": "session-exact"})))
    run, _, calls, _ = _timed_role(monkeypatch, chunks)
    result = run()
    assert result.success
    assert calls == []


def test_a_silent_server_connected_stops_at_the_idle_window_not_the_role_budget(monkeypatch):
    # #1820 review: with a 24 h runaway budget (#1551) the first SSE read used the whole
    # budget, so a silent connection was only noticed after hours.
    run, stream, calls, clock = _timed_role(monkeypatch, [(7200, _event("server.connected"))],
                                            timeout=86400, idle_timeout=900)
    with pytest.raises(OpenCodeServerTransportError, match="server_event_timeout"):
        run()
    assert clock[0] <= 900
    assert stream.timeouts and max(stream.timeouts) <= 900
    assert calls == []  # no session existed, nothing to abort
    assert stream.closed


def test_setup_requests_are_bounded_by_the_idle_window_under_a_runaway_budget(monkeypatch):
    run, stream, _, _ = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, _event("session.idle", {"sessionID": "session-exact"})),
    ], timeout=86400, idle_timeout=900)
    seen = {}
    client = run.client
    def capture(name, value):
        def call(**kw):
            seen[name] = kw["timeout"]
            return value
        return call
    monkeypatch.setattr(client, "health", capture("health", "test"))
    monkeypatch.setattr(client, "create_session", capture("create_session", "session-exact"))
    monkeypatch.setattr(client, "prompt_async", capture("prompt_async", None))
    original_open = client._open_sse
    def open_sse(**kw):
        seen["open_sse"] = kw["timeout"]
        return original_open(**kw)
    monkeypatch.setattr(client, "_open_sse", open_sse)
    assert run().success
    assert set(seen) == {"health", "open_sse", "create_session", "prompt_async"}
    assert all(0 < value <= 900 for value in seen.values()), seen


def test_fork_resume_skips_replayed_historical_usage_events(monkeypatch):
    """POST /session/{id}/fork replays parent assistant message.updated events
    over SSE with their original completed epoch-ms; run_role must skip those
    and only pass new post-fork turn usage to usage_observer."""
    import io
    import time as _time

    now_ms = int(_time.time() * 1000)
    replayed_old = {
        "info": {
            "id": "msg-old-parent",
            "sessionID": "ses-forked",
            "role": "assistant",
            "time": {"completed": now_ms - 30_000},
            "cost": 0.015,
            "tokens": {"input": 12000, "output": 50, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        }
    }
    fresh_new = {
        "info": {
            "id": "msg-new-turn",
            "sessionID": "ses-forked",
            "role": "assistant",
            "time": {"completed": now_ms + 5_000},
            "cost": 0.004,
            "tokens": {"input": 60, "output": 40, "reasoning": 0, "cache": {"read": 12000, "write": 0}},
        }
    }
    events = [
        b'data: {"type":"server.connected","properties":{}}\n\n',
        f'data: {json.dumps({"type": "message.updated", "properties": replayed_old})}\n\n'.encode(),
        f'data: {json.dumps({"type": "message.updated", "properties": fresh_new})}\n\n'.encode(),
        b'data: {"type":"session.idle","properties":{"sessionID":"ses-forked"}}\n\n',
    ]
    client = OpenCodeServerClient(base_url="http://127.0.0.1:4096", username="u", password="p", timeout=30.0)
    monkeypatch.setattr(client, "health", lambda **kw: "1.19.0")
    monkeypatch.setattr(client, "_open_sse", lambda **kw: io.BytesIO(b"".join(events)))
    monkeypatch.setattr(client, "fork_session", lambda **kw: "ses-forked")
    monkeypatch.setattr(client, "prompt_async", lambda **kw: None)

    observed = []
    res = client.run_role(
        directory=".",
        title="fork-dedup",
        prompt="next turn",
        provider_id="magpie",
        model_id="group/test",
        agent="build",
        usage_observer=lambda ev: (observed.append(dict(ev)), False)[1],
        resume_session_id="ses-parent",
        fork_resume=True,
    )
    assert res.success is True
    assert res.resumed is True
    assert res.session_id == "ses-forked"
    assert res.usage_event_count == 1
    assert len(observed) == 1
    assert observed[0]["id"] == "msg-new-turn"
    assert observed[0]["tokens"]["cache"]["read"] == 12000



@pytest.mark.parametrize(("case", "expected"), [
    ("bound_sequence", ["REQUESTED", "START_REPORTED", "TERMINAL_REPORTED"]),
    ("terminal_only", ["TERMINAL_REPORTED"]),
    ("outer_matches", ["START_REPORTED"]),
    ("different_messages", ["START_REPORTED", "TERMINAL_REPORTED"]),
    ("outer_mismatch", []),
    ("outer_null", []),
    ("reused_call_only", []),
    ("part_alias_only", []),
    ("missing_message_id", []),
    ("narration", []),
    ("foreign_session", []),
    ("missing_part_id", []),
    ("unknown_state", []),
    ("disconnect", []),
    ("expired_lease", []),
    ("old_role_attempt", []),
    ("unfenced", []),
])
def test_server_tool_phase_durable_run_projection(tmp_path, monkeypatch, case, expected):
    from reverse_agent.platform_v1 import opencode_executor as executor
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.durable_execution import _DurableFencedCallback
    from reverse_agent.platform_v1.run_read_model import RunReadModel
    from reverse_agent.platform_v1.run_store import TaskStore
    from reverse_agent.platform_v1.task_execution import TaskExecutionService
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    from test_opencode_executor import _GuardedParentEnvironment, _init_git_repo

    workspace = tmp_path / "repo"
    workspace.mkdir()
    _init_git_repo(workspace)
    store = TaskStore(str(tmp_path / "tasks.sqlite3"))
    task = store.create_task(title="Review a synthetic tool trace",
                             executor_kind="opencode", model_profile_ref="p/m")
    lease = store._acquire_durable_lease(task_id=task.id, execution_id=task.execution_id, lease_owner="worker")
    store._fenced_transition_to(lease.run_id, task.id, "RUNNING", lease.owner, lease.epoch)
    store._set_role_attempt(lease.run_id, "executor", 1, lease.owner, lease.epoch)
    cb = _DurableFencedCallback(store, lease.run_id, task.id, lease.owner, lease.epoch)
    if case == "unfenced":
        cb = TaskExecutionService(store=store, router=ExecutorRouter())._store_event_callback

    narration = {"id": "text-part", "sessionID": "session-exact", "type": "text",
                 "text": "PROPOSED_TEXT_SENTINEL"}
    part = {"id": "prt_PART_ID_SENTINEL", "sessionID": "session-exact", "messageID": "msg_MESSAGE_ID_SENTINEL",
            "callID": "CALL_ID_SENTINEL", "type": "tool", "tool": "TOOL_NAME_SENTINEL"}
    prompts = []
    aborts = []
    observer_entered, release = Event(), Event()

    def fixture_server(**kwargs):
        # Do not race the full executor's own SQLite writes: the optional
        # diagnostic writer legitimately drops rows when the database is busy.
        def observe(update, stamp):
            observer_entered.set()
            assert release.wait(5)
            kwargs["progress_observer"](update, stamp)

        events = [(0, _event("server.connected")),
                  (1, _event("message.part.updated", {"part": narration}))]
        if case not in {"narration", "disconnect"}:
            statuses = ("pending", "running", "running", "completed") if case == "bound_sequence" else (
                "completed" if case == "terminal_only" else
                "unknown-value" if case == "unknown_state" else "running",
            )
            if case in {"different_messages", "reused_call_only"}:
                statuses = ("running", "completed")
            for index, status in enumerate(statuses):
                tool = {**part, "state": {
                    "status": status, "input": {"command": "COMMAND_SENTINEL"},
                    "output": "OUTPUT_SENTINEL", "title": "TITLE_SENTINEL",
                }}
                if case == "foreign_session":
                    tool["sessionID"] = "foreign"
                if case in {"different_messages", "reused_call_only"}:
                    tool["messageID"] = f"msg_MESSAGE_ID_SENTINEL_{index}"
                if case in {"missing_part_id", "reused_call_only", "part_alias_only"}:
                    tool.pop("id")
                if case in {"missing_part_id", "part_alias_only"}:
                    tool.pop("callID")
                if case == "part_alias_only":
                    tool["partID"] = "prt_PART_ID_SENTINEL"
                if case == "missing_message_id":
                    tool.pop("messageID")
                properties = {"part": tool}
                if case in {"outer_matches", "outer_mismatch", "outer_null"}:
                    properties.update(sessionID={"outer_matches": "session-exact",
                                                 "outer_mismatch": "foreign", "outer_null": None}[case],
                                      time=1.0)
                events.append((1, _event("message.part.updated", properties)))
        if case != "disconnect":
            events.append((1, _event("session.idle", {"sessionID": "session-exact"})))
        run, _, calls, _ = _timed_role(monkeypatch, events, progress_observer=observe)
        monkeypatch.setattr(run.client, "prompt_async",
                            lambda **kw: prompts.append(kw["session_id"]))
        result = run()
        aborts.extend(calls)
        assert observer_entered.wait(2)
        return result

    monkeypatch.setattr(executor, "run_managed_server_role", fixture_server)
    try:
        runtime = executor.OpenCodeExecutor(
            model_id="p/m", opencode_exe="/fake/opencode", transport_kind="server",
            parent_env=_GuardedParentEnvironment(),
        )
        outcome = runtime._run_executor_core(
            task_id=task.id, store=store, worktree=workspace, base_sha="fixture-base",
            execution_id=task.execution_id, cli_path="/fake/opencode", is_cmd=False,
            event_callback=cb, role_context=executor.RoleContext(
                role="executor", task_id=task.id, workspace=workspace),
        )
        assert outcome.success == (case != "disconnect")
        assert prompts == ["session-exact"]
        assert len(aborts) == (1 if case == "disconnect" else 0)
        if case == "expired_lease":
            store._conn.execute("UPDATE durable_runs SET lease_expiry_ms=1 WHERE run_id=?", (lease.run_id,))
        elif case == "old_role_attempt":
            store._set_role_attempt(lease.run_id, "executor", 2, lease.owner, lease.epoch)
        release.set()
        # Drain the existing bounded observer queue, not a wall-clock sampling delay.
        import reverse_agent.platform_v1.opencode_server_transport as transport
        drained = Event()
        Thread(target=lambda: (transport._PROGRESS_QUEUE.join(), drained.set()), daemon=True).start()
        assert drained.wait(5)

        rows = [e for e in store.get_events(task.id) if e.type == "EXECUTOR_PROGRESS"]
        model = RunReadModel(store=store, control_store=PlatformControlStore(store))
        detail = model.run_detail(task.id)
        projected = [e for e in detail["events"] if e["type"] == "EXECUTOR_PROGRESS"]
        fallback = [e for e in projected if "tool_phase" not in e]
        assert bool(fallback) == (case != "old_role_attempt")
        assert all(e["category"] == "DIAGNOSTIC" for e in projected)
        assert [e["tool_phase"] for e in projected if "tool_phase" in e] == expected
        assert all(e["status"] == "UNKNOWN" and e["command"] is None and e["test"] is None
                   and e["progress_kind"] == "stream" for e in projected)
        raw = json.dumps([e.metadata for e in rows] + [e.description for e in rows] + projected)
        assert not any(s + "_SENTINEL" in raw for s in
                       ("PROPOSED_TEXT", "COMMAND", "OUTPUT", "TITLE", "PART_ID",
                        "MESSAGE_ID", "CALL_ID", "TOOL_NAME"))
        assert all(not e.raw_log for e in rows)
        scoped_ids = [e.metadata["tool_observation_id"] for e in rows if "tool_phase" in e.metadata]
        assert len(scoped_ids) == len(expected)
        assert not scoped_ids or len(set(scoped_ids)) == (2 if case == "different_messages" else 1)
        assert all("tool_observation_id" not in e for e in projected)
    finally:
        release.set()
        store._conn.close()


@pytest.mark.parametrize("confirm", [True, False])
@pytest.mark.parametrize("detail,expected", [
    ("The requested model is not supported.", "MODEL_UNAVAILABLE:model_is_not_supported"),
    ("Not logged in. Please run /login", "auth_provider_route_failure"),
    ("API Error: 401 Authentication failed", "auth_provider_route_failure"),
    ("The 'x' model is not supported when using Codex with a ChatGPT account.", "MODEL_UNAVAILABLE:model_is_not_supported"),
])
def test_access_denial_aborts_only_the_matching_session_on_first_retry(monkeypatch, detail, expected, confirm):
    run, stream, calls, clock = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, _event("session.status", {"sessionID": "foreign", "status": {"type": "retry", "message": detail}})),
        (1, _event("session.status", {"sessionID": "session-exact", "status": {"type": "retry", "message": detail}})),
        (1, _event("session.idle", {"sessionID": "session-exact"})),
    ], abort_result=confirm)
    result = run()
    assert not result.success
    assert result.failure_classification == expected
    assert result.abort_state == ("STREAM_ABORT_CONFIRMED" if confirm else "STREAM_ABORT_UNKNOWN")
    assert clock[0] == 2 and len(calls) == 1 and stream.closed


@pytest.mark.parametrize("error,expected", [
    ({"data": {"code": "model_not_found"}}, "MODEL_UNAVAILABLE:model_not_found"),
    ({"data": {"statusCode": 401}}, "auth_provider_route_failure"),
    ({"message": "Network timeout"}, "server_session_error"),
    ({"message": "permission denied writing model_not_supported.md"}, "server_session_error"),
])
def test_session_error_keeps_access_denial_distinct(monkeypatch, error, expected):
    run, _, calls, _ = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (1, _event("session.error", {"sessionID": "session-exact", "error": error})),
    ])
    assert run().failure_classification == expected
    assert not calls
