"""HTTP Task API tests: loopback-only, Origin fail-closed, bounded body, no secrets."""

import http.client
import json
import os
import tempfile
import threading
from datetime import datetime, timedelta, timezone

import pytest

from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError
from reverse_agent.platform_v1.task_runtime import ExecutorRouter
from reverse_agent.platform_v1.task_service import (
    TaskService,
    _handler_factory,
    validate_bind_host,
)


from _local_client_fixture import client_session, client_headers


@pytest.fixture(autouse=True)
def _isolated_default_task_store_home(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "user-data"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "user-data"))


def test_stable_task_store_resolver_overrides_and_user_isolation(tmp_path, monkeypatch):
    from reverse_agent.platform_v1.task_service import _default_task_db_path, _ensure_db_path
    from reverse_agent.platform_v1.trusted_host import _make_task_store
    for key in ("REVERSE_AGENT_TASK_DB_PATH", "REVERSE_AGENT_TASK_DB_DIR"):
        monkeypatch.delenv(key, raising=False)
    user_a = tmp_path / "user-a"
    user_b = tmp_path / "user-b"
    monkeypatch.setenv("LOCALAPPDATA", str(user_a)); monkeypatch.setenv("XDG_DATA_HOME", str(user_a))
    first = _make_task_store(None)
    task = first.create_task(title="only user a", executor_kind="deterministic_fixture")
    first._conn.close()
    monkeypatch.setenv("LOCALAPPDATA", str(user_b)); monkeypatch.setenv("XDG_DATA_HOME", str(user_b))
    second = _make_task_store(None)
    try:
        assert str(user_b) in second.db_path
        with pytest.raises(TaskStoreError, match="task_not_found"):
            second.get_task(task.id)
    finally:
        second._conn.close()
    isolated = tmp_path / "override" / "tasks.sqlite3"
    monkeypatch.setenv("REVERSE_AGENT_TASK_DB_DIR", str(isolated.parent))
    assert _default_task_db_path() == str(isolated)
    override = TaskStore(_ensure_db_path(_default_task_db_path()))
    try:
        with pytest.raises(TaskStoreError, match="task_not_found"):
            override.get_task(task.id)
    finally:
        override._conn.close()
    monkeypatch.setenv("REVERSE_AGENT_TASK_DB_PATH", ":memory:")
    assert _default_task_db_path() == ":memory:"


def test_stable_task_store_http_history_survives_worktree_change_and_rotates_private_session(tmp_path, monkeypatch):
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.task_service import _instance_metadata
    from reverse_agent.platform_v1.trusted_host import _make_task_store
    for key in ("REVERSE_AGENT_TASK_DB_PATH", "REVERSE_AGENT_TASK_DB_DIR"):
        monkeypatch.delenv(key, raising=False)
    a, b = tmp_path / "checkout-a", tmp_path / "checkout-b"
    a.mkdir(); b.mkdir()
    monkeypatch.chdir(a)
    first_store = _make_task_store(None)
    task = first_store.create_task(title="recent persisted task", executor_kind="deterministic_fixture")
    goal = PlatformControlStore(first_store).create_goal(title="persisted goal", objective="retain", repository="owner/repo",
                                                        idempotency_key="http-worktree-goal")
    identity = _instance_metadata(first_store)
    first_tokens = []
    first = TaskService(store=first_store, trusted_client_receiver=first_tokens.append)
    server, thread = first.start(host="127.0.0.1", port=0)
    try:
        status, history = _private_wrapper_request(server, capability=first_tokens[0])
        assert status == 200 and task.id in {item["id"] for item in history["tasks"]}
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=5); first_store._conn.close()
    assert not thread.is_alive()
    monkeypatch.chdir(b)
    second_tokens = []
    second = TaskService(trusted_client_receiver=second_tokens.append)
    assert second.store.db_path == first_store.db_path
    assert _instance_metadata(second.store) == identity
    server, thread = second.start(host="127.0.0.1", port=0)
    try:
        assert second_tokens[0] != first_tokens[0]
        status, rejection = _private_wrapper_request(server, capability=first_tokens[0])
        assert status == 401 and rejection["code"] == "local_client_session_required"
        status, history = _private_wrapper_request(server, capability=second_tokens[0])
        assert status == 200 and task.id in {item["id"] for item in history["tasks"]}
        status, detail = _private_wrapper_request(server, capability=second_tokens[0], path="/api/tasks/" + task.id)
        assert status == 200 and detail["id"] == task.id and detail["title"] == "recent persisted task"
        status, detail = _private_wrapper_request(server, capability=second_tokens[0], path="/api/goals/" + goal.id)
        assert status == 200 and detail["id"] == goal.id and detail["title"] == "persisted goal"
        assert str(tmp_path) not in json.dumps(identity)
        assert not (b / ".platform_v1_runtime").exists()
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=5); second.store._conn.close()
    assert not thread.is_alive()


def _legacy_fixture_autonomy(store):
    """Explicit in-process adapter for preexisting fixture-executor HTTP tests."""
    from reverse_agent.platform_v1.autonomy import AutonomyService
    from reverse_agent.platform_v1.capability_registry import CapabilityRegistry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    return AutonomyService(control_store=PlatformControlStore(store), capabilities=CapabilityRegistry())


@pytest.fixture()
def task_server(tmp_path):
    db_path = str(tmp_path / "tasks.sqlite3")
    store = TaskStore(db_path=db_path)
    router = ExecutorRouter()
    handler_cls = _handler_factory(
        store, router,
        autonomy_service=_legacy_fixture_autonomy(store),
        allowed_origin="http://localhost:5173",
        execution_authority_sha="test_authority",
        planning_sha="test_planning",
        local_client_session=client_session(),
    )
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield "http://127.0.0.1:%d" % port, server
    server.shutdown()
    server.server_close()


def _req(base_url: str, method: str, path: str, body=None, origin=None):
    host, port = base_url.replace("http://", "").split(":", 1)
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    headers = {
        "Accept": "application/json",
        "Origin": origin or "http://localhost:5173",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    conn.request(method, path, body=body, headers=client_headers(headers))
    resp = conn.getresponse()
    data = resp.read()
    return resp.status, json.loads(data.decode()) if data else None


@pytest.fixture
def production_policy_server(tmp_path):
    from http.server import ThreadingHTTPServer
    store = TaskStore(str(tmp_path / "production-policy.sqlite3"))
    router = ExecutorRouter()
    handler = _handler_factory(store, router, allowed_origin="http://localhost:5173",
                                          execution_authority_sha="production-policy-fixture-authority",
                                          planning_sha="production-policy-fixture-plan",
                                          local_client_session=client_session())
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store._conn.close()


def test_default_launch_denies_owner_activation_without_human_confirmation(production_policy_server):
    # A launcher-authenticated client is not proof of human Goal approval.
    base, server = production_policy_server
    status, template = _req(base, "GET", "/api/windows/policy")
    assert status == 200 and template == {"available": False, "reason": "trusted_policy_unavailable"}
    for payload in (
        {"owner_identity": "local-owner", "confirmation": "ACTIVATE"},
        {"policy_id": "caller", "policy_revision": 1, "policy": {}},
    ):
        status, body = _req(base, "POST", "/api/windows/activate", payload)
        assert status == 409, body
    assert server.RequestHandlerClass.control_store.active_window() is None
    now = datetime.now(timezone.utc)
    status, window = _req(base, "POST", "/api/windows/activate", {
        "policy_id": "owner-ui-test", "policy_revision": 1, "owner_identity": "local-owner",
        "starts_at": (now - timedelta(seconds=1)).isoformat(),
        "expires_at": (now + timedelta(hours=2)).isoformat(),
        "repositories": ["dddd2024/Nerelan"], "capabilities": ["execute_task", "validate_task"],
        "max_concurrent_tasks": 2, "max_tasks": 20, "max_retries": 1, "confirmation": "ACTIVATE",
    })
    assert status == 409, window
    assert window["error"] == "owner_selection_confirmation_unavailable"
    assert window["error_class"] == "conflict"
    assert window["retryable"] is False
    assert server.RequestHandlerClass.control_store.active_window() is None


def test_owner_activation_partial_body_rejected_before_json_parse(production_policy_server, monkeypatch):
    import time
    base, server = production_policy_server
    handler = server.RequestHandlerClass
    def forbidden(*args, **kwargs):
        pytest.fail("unconfirmed Owner activation must not parse JSON or create a window")
    monkeypatch.setattr(handler, "_read_json", forbidden)
    host, port = base.replace("http://", "").split(":", 1)
    conn = http.client.HTTPConnection(host, int(port), timeout=3)
    before = handler.store._conn.total_changes
    try:
        start = time.monotonic()
        # Advertise more than transmitted. The bounded discard must return
        # an explicit authorization denial rather than waiting for JSON EOF.
        conn.request("POST", "/api/windows/activate", body=b"{", headers=client_headers({
            "Content-Length": "64", "Origin": "http://localhost:5173",
        }))
        response = conn.getresponse()
        assert response.status == 409
        assert json.loads(response.read())["error"] == "owner_selection_confirmation_unavailable"
        assert time.monotonic() - start < 3
        assert handler.store._conn.total_changes == before
        assert handler.control_store.active_window() is None
    finally:
        conn.close()


def test_production_manual_fixture_execution_remains_available_without_delegated_pins(production_policy_server):
    base, server = production_policy_server
    status, created = _req(base, "POST", "/api/tasks", {
        "title": "Ordinary manual fixture", "executor_kind": "deterministic_fixture",
        "permission_profile": "ASK_FOR_APPROVAL"})
    assert status == 201
    status, executed = _req(base, "POST", f"/api/tasks/{created['id']}/execute", {})
    assert status == 200 and executed["status"] == "READY_FOR_REVIEW_FIXTURE", executed
    assert executed["validation_command_id"] == "git_diff_check" and executed["validation_exit_code"] == 0
    assert executed["changed_files"]
    assert server.RequestHandlerClass.control_store.active_window() is None


def test_same_database_reopen_preserves_history_and_instance_without_path_disclosure(tmp_path, monkeypatch):
    from reverse_agent.platform_v1.task_service import _instance_metadata
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    path = str(tmp_path / "persistent.sqlite3")
    first = TaskStore(path)
    control = PlatformControlStore(first)
    task = first.create_task(title="Durable history", executor_kind="deterministic_fixture")
    goal = control.create_goal(title="Persistent goal", objective="Keep history", repository="owner/repo",
                               idempotency_key="persistent-goal")
    identity = _instance_metadata(first)
    first._conn.close()
    reopened = TaskStore(path)
    reopened_control = PlatformControlStore(reopened)
    other = TaskStore(str(tmp_path / "other.sqlite3"))
    try:
        assert reopened.get_task(task.id).title == "Durable history"
        assert reopened_control.get_goal(goal.id).idempotency_key == "persistent-goal"
        assert _instance_metadata(reopened) == identity
        assert _instance_metadata(other)["id"] != identity["id"]
        assert identity["kind"] == "workspace"
        assert str(tmp_path) not in json.dumps(identity)
        assert "persistent.sqlite3" not in json.dumps(identity)
    finally:
        reopened._conn.close()
        other._conn.close()


@pytest.mark.parametrize("kind", ["goals", "runs"])
def test_history_http_traverses_151_records_and_retains_exact_detail(task_server, kind):
    from urllib.parse import urlencode

    base, server = task_server
    store = server.RequestHandlerClass.store
    control = server.RequestHandlerClass.control_store
    original = set()
    for index in range(151):
        record = (
            control.create_goal(title=f"Goal {index}", objective="History", repository="owner/repo", idempotency_key=f"page-{index}")
            if kind == "goals" else store.create_task(title=f"Run {index}")
        )
        original.add(record.id)
    table = "platform_goals" if kind == "goals" else "tasks"
    store._conn.execute(f"UPDATE {table} SET created_at = '2026-09-01T00:00:00Z'")
    key = "id" if kind == "goals" else "task_id"
    status, first = _req(base, "GET", f"/api/{kind}")
    assert status == 200 and first["total"] == 151 and len(first[kind]) == 100
    assert first["next_cursor"]
    query = urlencode({"cursor": first["next_cursor"]})
    status, second = _req(base, "GET", f"/api/{kind}?{query}")
    assert status == 200 and second["total"] == 151 and len(second[kind]) == 51
    assert second["next_cursor"] is None
    ids = [row[key] for row in first[kind] + second[kind]]
    assert len(ids) == len(set(ids)) == 151 and set(ids) == original
    status, detail = _req(base, "GET", f"/api/{kind}/{ids[-1]}")
    assert status == 200 and detail[key] == ids[-1]
    other = "runs" if kind == "goals" else "goals"
    status, error = _req(base, "GET", f"/api/{other}?{query}")
    assert status == 400 and error["error"] == "invalid_history_pagination"


@pytest.mark.parametrize("kind", ["goals", "runs"])
def test_history_http_rejects_invalid_and_ambiguous_pagination(task_server, kind):
    base, _ = task_server
    for query in (
        "limit=0", "limit=101", "limit=-1", "limit=1.5", "limit=", "limit=abc",
        "limit=1&limit=2", "cursor=", "cursor=bad!", "cursor=a&cursor=b",
    ):
        status, error = _req(base, "GET", f"/api/{kind}?{query}")
        assert status == 400 and error["error"] == "invalid_history_pagination"


def _ordered_sqlite_race(first, second):
    """Run two operations on independent SQLite connections in a known order.

    Both workers start together; the second waits only until the first has
    committed or raised.  Separate connections and threads preserve the
    SQLite arbitration boundary while making each winner order deterministic.
    """

    ready = threading.Barrier(2)
    first_done = threading.Event()
    results = {}
    result_lock = threading.Lock()

    def worker(name, operation, wait_for_first):
        ready.wait()
        if wait_for_first:
            first_done.wait(timeout=10)
        try:
            value = operation()
            result = ("ok", value)
        except Exception as exc:  # assert the bounded failure in the caller
            result = ("error", exc)
        with result_lock:
            results[name] = result
        if not wait_for_first:
            first_done.set()

    threads = [
        threading.Thread(target=worker, args=("first", first, False)),
        threading.Thread(target=worker, args=("second", second, True)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert set(results) == {"first", "second"}
    return results


def _simultaneous_sqlite_race(first, second):
    """Run two independent-connection operations after one shared barrier."""

    ready = threading.Barrier(2)
    results = {}
    result_lock = threading.Lock()

    def worker(name, operation):
        ready.wait()
        try:
            result = ("ok", operation())
        except Exception as exc:
            result = ("error", exc)
        with result_lock:
            results[name] = result

    threads = [
        threading.Thread(target=worker, args=("first", first)),
        threading.Thread(target=worker, args=("second", second)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert set(results) == {"first", "second"}
    return results


def _independent_store(server):
    """Open a fresh TaskStore connection to the task-server database."""

    store = TaskStore(db_path=server.RequestHandlerClass.store.db_path)
    return store


def test_create_and_read_task(task_server) -> None:
    base, _ = task_server
    status, body = _req(base, "POST", "/api/tasks", {"title": "t1", "executor_kind": "deterministic_fixture"})
    assert status == 201
    assert body["status"] == "QUEUED"
    assert body["executor_kind"] == "deterministic_fixture"
    assert body["frontend_task"]["executor"] == "fixture/provider-free"
    tid = body["id"]

    status, got = _req(base, "GET", f"/api/tasks/{tid}")
    assert status == 200
    assert got["id"] == tid
    assert got["events"][0]["type"] == "DISCOVERED"
    assert got["usage"]["status"] == "USAGE_UNKNOWN"


def test_platform_accounts_reports_no_source_without_a_monitor(task_server) -> None:
    base, _server = task_server
    status, pool = _req(base, "GET", "/api/platform/accounts")
    assert status == 200
    assert pool["source"] == "none"
    assert pool["accounts"] == [] and pool["alerts"]["active"] == []
    assert pool["monitoring"] is False


def test_platform_status_capabilities_and_goal_window_flow(task_server) -> None:
    base, server = task_server
    status, platform = _req(base, "GET", "/api/platform/status")
    assert status == 200
    assert platform["service"] == "reverse-agent-platform-v2"
    assert platform["coordinator"]["enabled"] is False
    # Account routing ownership is reported, and defaults to Nerelan (local).
    assert platform["multi_account"]["owner"] == "local"
    assert platform["multi_account"]["requested"] in {"local", "magpie", "auto"}
    status, capabilities = _req(base, "GET", "/api/capabilities")
    assert status == 200
    assert capabilities["total"] >= 6

    status, goal = _req(base, "POST", "/api/goals", {
        "objective": "Deliver a provider-free platform check",
        "repository": "dddd2024/reverse-agent",
        "idempotency_key": "http-goal-window-v1",
        "executor_kind": "deterministic_fixture",
        "orchestration_mode": "single",
    })
    assert status == 201
    goal_id = goal["id"]
    status, planned = _req(base, "POST", f"/api/goals/{goal_id}/plan", {
        "expected_revision": 1,
        "tasks": [{"id": "T001", "title": "check", "instruction": "run fixture"}],
    })
    assert status == 200
    assert planned["status"] == "PLANNED"
    status, approved = _req(base, "POST", f"/api/goals/{goal_id}/approve", {
        "expected_revision": 1,
    })
    assert status == 200
    assert approved["status"] == "APPROVED"

    now = datetime.now(timezone.utc)
    status, window = _synthetic_window(server, {
        "policy_id": "http-window-v1", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=1)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"], "capabilities": ["execute_task"],
        "max_concurrent_tasks": 1, "max_tasks": 2, "max_retries": 0,
        "confirmation": "ACTIVATE",
    })
    assert status == 201
    assert window["enforcement_class"] == "POST_RUN_OBSERVED"
    status, launched = _req(base, "POST", f"/api/goals/{goal_id}/launch", {
        "expected_revision": 1, "window_id": window["id"],
    })
    assert status == 200
    assert launched["status"] == "RUNNING"
    assert len(launched["task_links"]) == 1
    status, listed = _req(base, "GET", "/api/goals")
    assert status == 200 and listed["total"] == 1
    status, summary = _req(base, "GET", f"/api/windows/{window['id']}/summary")
    assert status == 200
    assert summary["budget"]["tasks_remaining"] == 2
    task_id = launched["task_links"][0]["task_id"]
    server.RequestHandlerClass.store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task_id,))
    status, done = _req(base, "GET", f"/api/tasks/{task_id}")
    assert status == 200
    assert (done["goal_id"], done["window_id"]) == (goal_id, window["id"])
    status, denied = _req(base, "POST", f"/api/tasks/{task_id}/publish", {"window_id": "other"})
    assert status == 409 and denied["error"] == "publication_window_mismatch"


def test_runs_api_returns_sanitized_numeric_usage_without_raw_event_fields(task_server) -> None:
    base, server = task_server
    status, task = _req(base, "POST", "/api/tasks", {
        "title": "usage api", "executor_kind": "deterministic_fixture",
    })
    assert status == 201
    store = server.RequestHandlerClass.store
    store.append_usage_observation(
        task["id"],
        observation_id="usage-api-visible",
        execution_id="exec-api",
        role="reviewer",
        model_id="provider/model",
        provider_id="provider",
        source_kind="step_finish",
        source_id="msg-api:part-api",
        status="OBSERVED",
        input_units=11,
        output_units=3,
        reasoning_units=2,
        cache_read_units=5,
        cache_write_units=1,
        cost_micro_units=4321,
    )
    status, payload = _req(base, "GET", "/api/runs")
    assert status == 200
    run = next(item for item in payload["runs"] if item["task_id"] == task["id"])
    assert run["usage"]["total_token_units"] == 22
    assert run["usage"]["cost_micro_units"] == 4321
    assert run["usage"]["per_role"][0]["role"] == "reviewer"
    serialized = json.dumps(payload).lower()
    for forbidden in ("prompt", "response", "authorization", "raw_event", "tool_payload"):
        assert forbidden not in serialized


def test_task_api_round_trips_explicit_binding_ref(task_server) -> None:
    base, _store = task_server
    status, created = _req(
        base,
        "POST",
        "/api/tasks",
        {
            "title": "bound task",
            "executor_kind": "opencode",
            "repository": "https://github.com/dddd2024/reverse-agent",
            "binding_ref": "coding-fast",
            "model_profile_ref": "legacy-profile",
        },
    )

    assert status == 201
    assert created["binding_ref"] == "coding-fast"
    assert created["model_profile_ref"] == "legacy-profile"
    status, fetched = _req(base, "GET", f"/api/tasks/{created['id']}")
    assert status == 200
    assert fetched["binding_ref"] == "coding-fast"


def test_task_api_keeps_legacy_empty_binding_compatible(task_server) -> None:
    base, _store = task_server
    status, created = _req(
        base,
        "POST",
        "/api/tasks",
        {
            "title": "legacy opencode",
            "executor_kind": "opencode",
            "repository": "https://github.com/dddd2024/reverse-agent",
            "model_profile_ref": "provider/model",
        },
    )

    assert status == 201
    assert created["binding_ref"] == ""
    assert created["model_profile_ref"] == "provider/model"


def test_list_tasks_and_events(task_server) -> None:
    base, _ = task_server
    _, created = _req(base, "POST", "/api/tasks", {"title": "t", "executor_kind": "deterministic_fixture"})
    tid = created["id"]
    status, listed = _req(base, "GET", "/api/tasks")
    assert status == 200
    assert any(t["id"] == tid for t in listed["tasks"])

    status, events = _req(base, "GET", f"/api/tasks/{tid}/events")
    assert status == 200
    assert events["task_id"] == tid
    assert events["events"][0]["type"] == "DISCOVERED"


def test_task_list_carries_counts_not_event_logs(task_server) -> None:
    """The polled list stays small; a task's page reads its own events."""
    base, _ = task_server
    _, created = _req(base, "POST", "/api/tasks", {"title": "t", "executor_kind": "deterministic_fixture"})
    tid = created["id"]
    _, listed = _req(base, "GET", "/api/tasks")
    row = next(t for t in listed["tasks"] if t["id"] == tid)
    assert row["events"] == [] and row["evidence"] == []
    assert row["frontend_task"]["activity"] == [] and row["frontend_task"]["evidence"] == []
    assert row["event_count"] >= 1
    assert row["status"] == created["status"] and row["frontend_task"]["state"] == created["frontend_task"]["state"]

    _, detail = _req(base, "GET", f"/api/tasks/{tid}")
    assert detail["events"] and detail["frontend_task"]["activity"]
    assert detail["event_count"] == len(detail["events"])


def test_queue_cancel_http_applies_once_and_exposes_run_activity(task_server) -> None:
    base, server = task_server
    status, created = _req(
        base, "POST", "/api/tasks",
        {"title": "queue cancel", "executor_kind": "deterministic_fixture"},
    )
    assert status == 201
    task_id = created["id"]

    status, detail = _req(base, "GET", f"/api/runs/{task_id}")
    assert status == 200
    assert detail["controls"]["cancel"] == {
        "action": "CANCEL",
        "scope": "QUEUE_ONLY",
        "availability": "AVAILABLE",
        "reason_code": "QUEUED_UNCLAIMED",
    }

    status, result = _req(base, "POST", f"/api/runs/{task_id}/cancel")
    assert status == 200
    assert result == {"status": "APPLIED"}
    status, again = _req(base, "POST", f"/api/runs/{task_id}/cancel", {})
    assert status == 200
    assert again == {"status": "ALREADY_APPLIED"}

    status, detail = _req(base, "GET", f"/api/runs/{task_id}")
    assert status == 200
    assert detail["status"] == "CANCELLED"
    assert detail["controls"]["cancel"]["availability"] == "ALREADY_APPLIED"
    assert detail["controls"]["cancel"]["reason_code"] == "ALREADY_CANCELLED"
    assert [event["type"] for event in detail["events"]].count("QUEUE_CANCELLED") == 1
    activity = detail["activity"][-1]
    assert activity["category"] == "CHECKPOINT"
    assert activity["stage"] == "PLAN"
    assert activity["status"] == "COMPLETED"
    assert activity["agent"] is None
    assert activity["description"] == ""
    assert server.RequestHandlerClass.store.get_task(task_id).status == "CANCELLED"


def test_queue_cancel_http_concurrent_duplicates_commit_one_event(task_server) -> None:
    base, server = task_server
    _, created = _req(
        base, "POST", "/api/tasks",
        {"title": "concurrent queue cancel", "executor_kind": "deterministic_fixture"},
    )
    task_id = created["id"]
    barrier = threading.Barrier(2)
    results: list[tuple[int, dict]] = []
    result_lock = threading.Lock()

    def cancel() -> None:
        barrier.wait()
        result = _req(base, "POST", f"/api/runs/{task_id}/cancel")
        with result_lock:
            results.append(result)

    workers = [threading.Thread(target=cancel) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)
    assert all(not worker.is_alive() for worker in workers)
    assert sorted(status for status, _ in results) == [200, 200]
    assert sorted(body["status"] for _, body in results) == [
        "ALREADY_APPLIED", "APPLIED",
    ]
    assert server.RequestHandlerClass.store._conn.execute(
        "SELECT COUNT(*) AS c FROM task_events "
        "WHERE task_id = ? AND type = 'QUEUE_CANCELLED'",
        (task_id,),
    ).fetchone()["c"] == 1


def test_cancel_cancel_independent_sqlite_connections_have_one_winner(task_server) -> None:
    base, server = task_server
    _, created = _req(
        base, "POST", "/api/tasks",
        {"title": "independent cancel race", "executor_kind": "deterministic_fixture"},
    )
    task_id = created["id"]
    db_path = server.RequestHandlerClass.store.db_path
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    first_store = TaskStore(db_path=db_path)
    second_store = TaskStore(db_path=db_path)
    PlatformControlStore(first_store)
    PlatformControlStore(second_store)

    first_order = _ordered_sqlite_race(
        lambda: first_store.cancel_queued_task(task_id).status,
        lambda: second_store.cancel_queued_task(task_id).status,
    )
    assert sorted(value for kind, value in first_order.values() if kind == "ok") == [
        "ALREADY_APPLIED", "APPLIED",
    ]
    store = _independent_store(server)
    assert store.get_task(task_id).status == "CANCELLED"
    assert store._conn.execute(
        "SELECT COUNT(*) AS c FROM task_events "
        "WHERE task_id = ? AND type = 'QUEUE_CANCELLED'", (task_id,)
    ).fetchone()["c"] == 1
    assert store._conn.execute(
        "SELECT COUNT(*) AS c FROM platform_coordinator_claims WHERE task_id = ?",
        (task_id,),
    ).fetchone()["c"] == 0
    assert store._conn.execute(
        "SELECT COUNT(*) AS c FROM platform_budget_reservations WHERE task_id = ?",
        (task_id,),
    ).fetchone()["c"] == 0


def test_claim_cancel_independent_sqlite_connections_both_winner_orders(
    task_server,
) -> None:
    base, server = task_server
    db_path = server.RequestHandlerClass.store.db_path
    from reverse_agent.platform_v1.control_store import PlatformControlStore

    control_store = PlatformControlStore(TaskStore(db_path=db_path))
    now = datetime.now(timezone.utc)
    window = control_store.activate_window(
        {
            "window_id": "window-claim-cancel-race",
            "policy_id": "claim-cancel-race-independent",
            "policy_revision": 1,
            "owner_identity": "owner",
            "starts_at": (now - timedelta(seconds=1)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(),
            "repositories": ["dddd2024/reverse-agent"],
            "capabilities": ["execute_task"],
            "max_concurrent_tasks": 2,
            "max_tasks": 2,
            "max_retries": 0,
        },
        confirmation="ACTIVATE",
    )
    _, claim_first_task = _req(
        base, "POST", "/api/tasks",
        {"title": "claim first independent", "executor_kind": "deterministic_fixture"},
    )
    _, cancel_first_task = _req(
        base, "POST", "/api/tasks",
        {"title": "cancel first independent", "executor_kind": "deterministic_fixture"},
    )

    claim_store = TaskStore(db_path=db_path)
    claim_control = PlatformControlStore(claim_store)
    cancel_store = TaskStore(db_path=db_path)

    def claim(task_id):
        return claim_control.claim_task(
            window_id=window.id, task_id=task_id,
            owner="independent-claim", lease_ms=60_000,
        )

    def cancel(task_id):
        return cancel_store.cancel_queued_task(task_id)

    claim_first = _ordered_sqlite_race(
        lambda: claim(claim_first_task["id"]),
        lambda: cancel(claim_first_task["id"]),
    )
    assert claim_first["first"][0] == "ok"
    assert claim_first["second"][0] == "ok"
    assert claim_first["second"][1].status == "UNAVAILABLE"
    assert claim_first["second"][1].reason_code == "EXECUTION_HISTORY_PRESENT"
    state = _independent_store(server)
    assert state.get_task(claim_first_task["id"]).status == "QUEUED"
    assert state._conn.execute(
        "SELECT COUNT(*) AS c FROM task_events "
        "WHERE task_id = ? AND type = 'QUEUE_CANCELLED'",
        (claim_first_task["id"],),
    ).fetchone()["c"] == 0

    cancel_first = _ordered_sqlite_race(
        lambda: cancel(cancel_first_task["id"]),
        lambda: claim(cancel_first_task["id"]),
    )
    assert cancel_first["first"][0] == "ok"
    assert cancel_first["first"][1].status == "APPLIED"
    assert cancel_first["second"][0] == "error"
    assert isinstance(cancel_first["second"][1], Exception)
    assert "task_not_claimable" in str(cancel_first["second"][1])
    state = _independent_store(server)
    assert state.get_task(cancel_first_task["id"]).status == "CANCELLED"
    assert state._conn.execute(
        "SELECT COUNT(*) AS c FROM task_events "
        "WHERE task_id = ? AND type = 'QUEUE_CANCELLED'",
        (cancel_first_task["id"],),
    ).fetchone()["c"] == 1
    assert state._conn.execute(
        "SELECT COUNT(*) AS c FROM platform_coordinator_claims WHERE task_id = ?",
        (cancel_first_task["id"],),
    ).fetchone()["c"] == 0
    assert state._conn.execute(
        "SELECT COUNT(*) AS c FROM platform_budget_reservations WHERE task_id = ?",
        (cancel_first_task["id"],),
    ).fetchone()["c"] == 0
    assert state._conn.execute(
        "SELECT tasks_started FROM platform_autonomous_windows WHERE id = ?",
        (window.id,),
    ).fetchone()["tasks_started"] == 1


def test_durable_cancel_independent_sqlite_connections_both_winner_orders(
    task_server,
) -> None:
    base, server = task_server
    db_path = server.RequestHandlerClass.store.db_path
    _, durable_first_task = _req(
        base, "POST", "/api/tasks",
        {
            "title": "durable first independent", "executor_kind": "opencode",
            "repository": "repo", "orchestration_mode": "single",
        },
    )
    _, cancel_first_task = _req(
        base, "POST", "/api/tasks",
        {
            "title": "cancel first durable independent", "executor_kind": "opencode",
            "repository": "repo", "orchestration_mode": "single",
        },
    )

    durable_store = TaskStore(db_path=db_path)
    cancel_store = TaskStore(db_path=db_path)

    def acquire(task_id, owner):
        return durable_store._acquire_durable_lease(
            task_id=task_id, execution_id=f"exec-{task_id}",
            lease_owner=owner, expiry_ms=60_000,
        )

    def cancel(task_id):
        return cancel_store.cancel_queued_task(task_id)

    durable_first = _ordered_sqlite_race(
        lambda: acquire(durable_first_task["id"], "durable-first"),
        lambda: cancel(durable_first_task["id"]),
    )
    assert durable_first["first"][0] == "ok"
    assert durable_first["second"][0] == "ok"
    assert durable_first["second"][1].status == "UNAVAILABLE"
    assert durable_first["second"][1].reason_code == "STATUS_NOT_CANCELLABLE"
    state = _independent_store(server)
    assert state.get_task(durable_first_task["id"]).status == "PREPARING_WORKSPACE"
    assert state._conn.execute(
        "SELECT COUNT(*) AS c FROM durable_runs WHERE task_id = ?",
        (durable_first_task["id"],),
    ).fetchone()["c"] == 1
    assert state._conn.execute(
        "SELECT COUNT(*) AS c FROM task_events "
        "WHERE task_id = ? AND type = 'QUEUE_CANCELLED'",
        (durable_first_task["id"],),
    ).fetchone()["c"] == 0

    cancel_first = _ordered_sqlite_race(
        lambda: cancel(cancel_first_task["id"]),
        lambda: acquire(cancel_first_task["id"], "late-durable"),
    )
    assert cancel_first["first"][0] == "ok"
    assert cancel_first["first"][1].status == "APPLIED"
    assert cancel_first["second"][0] == "error"
    assert "durable_claim_" in str(cancel_first["second"][1])
    state = _independent_store(server)
    assert state.get_task(cancel_first_task["id"]).status == "CANCELLED"
    assert state._conn.execute(
        "SELECT COUNT(*) AS c FROM durable_runs WHERE task_id = ?",
        (cancel_first_task["id"],),
    ).fetchone()["c"] == 0
    assert state._conn.execute(
        "SELECT COUNT(*) AS c FROM task_events "
        "WHERE task_id = ? AND type = 'QUEUE_CANCELLED'",
        (cancel_first_task["id"],),
    ).fetchone()["c"] == 1


def test_simultaneous_claim_cancel_independent_connections_preserve_invariants(
    task_server,
) -> None:
    base, server = task_server
    db_path = server.RequestHandlerClass.store.db_path
    from reverse_agent.platform_v1.control_store import PlatformControlStore

    setup_store = TaskStore(db_path=db_path)
    setup_control = PlatformControlStore(setup_store)
    now = datetime.now(timezone.utc)
    window = setup_control.activate_window(
        {
            "window_id": "window-simultaneous-claim-cancel",
            "policy_id": "simultaneous-claim-cancel",
            "policy_revision": 1,
            "owner_identity": "owner",
            "starts_at": (now - timedelta(seconds=1)).isoformat(),
            "expires_at": (now + timedelta(hours=1)).isoformat(),
            "repositories": ["dddd2024/reverse-agent"],
            "capabilities": ["execute_task"],
            "max_concurrent_tasks": 1,
            "max_tasks": 1,
            "max_retries": 0,
        },
        confirmation="ACTIVATE",
    )
    _, created = _req(
        base, "POST", "/api/tasks",
        {"title": "simultaneous claim cancel", "executor_kind": "deterministic_fixture"},
    )
    task_id = created["id"]
    claim_store = TaskStore(db_path=db_path)
    claim_control = PlatformControlStore(claim_store)
    cancel_store = TaskStore(db_path=db_path)
    results = _simultaneous_sqlite_race(
        lambda: claim_control.claim_task(
            window_id=window.id, task_id=task_id,
            owner="simultaneous-claim", lease_ms=60_000,
        ),
        lambda: cancel_store.cancel_queued_task(task_id),
    )
    state = _independent_store(server)
    claim_row = state._conn.execute(
        "SELECT status FROM platform_coordinator_claims WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    reservation_row = state._conn.execute(
        "SELECT state FROM platform_budget_reservations WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    event_count = state._conn.execute(
        "SELECT COUNT(*) AS c FROM task_events "
        "WHERE task_id = ? AND type = 'QUEUE_CANCELLED'", (task_id,)
    ).fetchone()["c"]
    if results["first"][0] == "ok" and isinstance(results["first"][1], tuple):
        assert results["second"][0] == "ok"
        assert results["second"][1].status == "UNAVAILABLE"
        assert state.get_task(task_id).status == "QUEUED"
        assert claim_row is not None and claim_row["status"] == "ACTIVE"
        assert reservation_row is not None and reservation_row["state"] == "ACTIVE"
        assert event_count == 0
    else:
        cancel_result = next(
            value for kind, value in results.values()
            if kind == "ok" and hasattr(value, "status")
        )
        assert cancel_result.status == "APPLIED"
        assert results["first"][0] == "error" or results["second"][0] == "error"
        assert state.get_task(task_id).status == "CANCELLED"
        assert claim_row is None
        assert reservation_row is None
        assert event_count == 1


def test_simultaneous_durable_cancel_independent_connections_preserve_invariants(
    task_server,
) -> None:
    base, server = task_server
    db_path = server.RequestHandlerClass.store.db_path
    _, created = _req(
        base, "POST", "/api/tasks",
        {
            "title": "simultaneous durable cancel", "executor_kind": "opencode",
            "repository": "repo", "orchestration_mode": "single",
        },
    )
    task_id = created["id"]
    durable_store = TaskStore(db_path=db_path)
    cancel_store = TaskStore(db_path=db_path)
    results = _simultaneous_sqlite_race(
        lambda: durable_store._acquire_durable_lease(
            task_id=task_id, execution_id=f"exec-{task_id}",
            lease_owner="simultaneous-durable", expiry_ms=60_000,
        ),
        lambda: cancel_store.cancel_queued_task(task_id),
    )
    state = _independent_store(server)
    run_count = state._conn.execute(
        "SELECT COUNT(*) AS c FROM durable_runs WHERE task_id = ?", (task_id,)
    ).fetchone()["c"]
    event_count = state._conn.execute(
        "SELECT COUNT(*) AS c FROM task_events "
        "WHERE task_id = ? AND type = 'QUEUE_CANCELLED'", (task_id,)
    ).fetchone()["c"]
    if any(kind == "ok" and hasattr(value, "run_id") for kind, value in results.values()):
        assert state.get_task(task_id).status == "PREPARING_WORKSPACE"
        assert run_count == 1
        assert event_count == 0
    else:
        cancel_result = next(
            value for kind, value in results.values()
            if kind == "ok" and hasattr(value, "status")
        )
        assert cancel_result.status == "APPLIED"
        assert state.get_task(task_id).status == "CANCELLED"
        assert run_count == 0
        assert event_count == 1


@pytest.mark.parametrize("body", [{"reason": "stop"}, {"force": True}, ["cancel"], None])
def test_queue_cancel_http_rejects_non_empty_or_non_object_body(task_server, body) -> None:
    base, _ = task_server
    _, created = _req(
        base, "POST", "/api/tasks",
        {"title": "body contract", "executor_kind": "deterministic_fixture"},
    )
    task_id = created["id"]
    if body is None:
        # A literal JSON null is non-empty and must be rejected as well.
        raw_body = b"null"
        host, port = base.replace("http://", "").split(":", 1)
        conn = http.client.HTTPConnection(host, int(port), timeout=10)
        conn.request(
            "POST", f"/api/runs/{task_id}/cancel", body=raw_body,
            headers=client_headers({
                "Accept": "application/json", "Origin": "http://localhost:5173",
                "Content-Type": "application/json",
            }),
        )
        response = conn.getresponse()
        status = response.status
        payload = json.loads(response.read().decode())
    else:
        status, payload = _req(base, "POST", f"/api/runs/{task_id}/cancel", body)
    assert status == 400
    assert payload["error"] == "cancel_request_must_be_empty"


def test_queue_cancel_http_is_fail_closed_for_active_status_and_unknown_run(task_server) -> None:
    base, server = task_server
    _, created = _req(
        base, "POST", "/api/tasks",
        {"title": "active cancel", "executor_kind": "deterministic_fixture"},
    )
    task_id = created["id"]
    server.RequestHandlerClass.store.set_state(task_id, "RUNNING")
    status, payload = _req(base, "POST", f"/api/runs/{task_id}/cancel")
    assert status == 409
    assert payload["error"] == "queue_cancel_unavailable"
    assert payload["reason_code"] == "STATUS_NOT_CANCELLABLE"
    assert server.RequestHandlerClass.store.get_task(task_id).status == "RUNNING"

    status, payload = _req(base, "POST", "/api/runs/missing-run/cancel")
    assert status == 404
    assert payload["error"] == "run_not_found"


@pytest.mark.parametrize(
    "table,columns,values",
    [
        (
            "platform_coordinator_claims",
            "task_id,window_id,owner,epoch,expires_at_ms,status,created_at,updated_at",
            ("{task}", "window-1", "worker", 1, 1, "COMPLETE", "now", "now"),
        ),
        (
            "platform_budget_reservations",
            "task_id,claim_epoch,window_id,reserved_token_units,reserved_cost_micro_units,state,observed_token_units,observed_cost_micro_units,created_at,updated_at,reconciled_at",
            ("{task}", 1, "window-1", 10, 1, "RECONCILED", 10, 1, "now", "now", "now"),
        ),
        (
            "platform_publications",
            "id,task_id,repository,base_branch,branch,status,commit_sha,pr_number,pr_url,request_digest,failure_classification,created_at,updated_at",
            ("publication-1", "{task}", "repo", "main", "branch", "FAILED", "", 0, "", "", "", "now", "now"),
        ),
    ],
)
def test_queue_cancel_rejects_any_historical_execution_evidence(
    task_server, table: str, columns: str, values: tuple
) -> None:
    base, server = task_server
    _, created = _req(
        base, "POST", "/api/tasks",
        {"title": "history evidence", "executor_kind": "deterministic_fixture"},
    )
    task_id = created["id"]
    rendered_values = tuple(task_id if value == "{task}" else value for value in values)
    placeholders = ",".join("?" for _ in rendered_values)
    server.RequestHandlerClass.store._conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
        rendered_values,
    )

    status, payload = _req(base, "POST", f"/api/runs/{task_id}/cancel")
    assert status == 409
    assert payload["error"] == "queue_cancel_unavailable"
    assert payload["reason_code"] == "EXECUTION_HISTORY_PRESENT"
    assert server.RequestHandlerClass.store.get_task(task_id).status == "QUEUED"


def test_queue_cancel_rejects_durable_run_even_with_queued_status(task_server) -> None:
    base, server = task_server
    _, created = _req(
        base, "POST", "/api/tasks",
        {
            "title": "durable history", "executor_kind": "opencode",
            "orchestration_mode": "single", "repository": "repo",
        },
    )
    task_id = created["id"]
    store = server.RequestHandlerClass.store
    lease = store._acquire_durable_lease(
        task_id=task_id, execution_id=created["execution_id"],
        lease_owner="durable-test", expiry_ms=60_000,
    )
    # Deliberately create an inconsistent fixture: history exists while the
    # task is QUEUED.  The history check must still fail closed.
    store._conn.execute(
        "UPDATE tasks SET status = 'QUEUED' WHERE id = ?", (task_id,)
    )
    status, payload = _req(base, "POST", f"/api/runs/{task_id}/cancel")
    assert status == 409
    assert payload["error"] == "queue_cancel_unavailable"
    assert payload["reason_code"] == "EXECUTION_HISTORY_PRESENT"
    assert store._get_durable_run(lease.run_id).run_id == lease.run_id
    assert store.get_task(task_id).status == "QUEUED"


def test_cancel_first_blocks_later_durable_acquisition_without_side_effects(task_server) -> None:
    base, server = task_server
    _, created = _req(
        base, "POST", "/api/tasks",
        {"title": "cancel then durable", "executor_kind": "opencode", "repository": "repo"},
    )
    task_id = created["id"]
    store = server.RequestHandlerClass.store
    status, result = _req(base, "POST", f"/api/runs/{task_id}/cancel")
    assert status == 200 and result == {"status": "APPLIED"}
    with pytest.raises(
        TaskStoreError,
        match="durable_claim_(wrong_task_status|task_not_active)",
    ):
        store._acquire_durable_lease(
            task_id=task_id, execution_id=created["execution_id"],
            lease_owner="late-durable", expiry_ms=60_000,
        )
    assert store.get_task(task_id).status == "CANCELLED"
    assert store._conn.execute(
        "SELECT COUNT(*) AS c FROM durable_runs WHERE task_id = ?", (task_id,)
    ).fetchone()["c"] == 0


def test_durable_first_blocks_cancel_without_representing_stop(task_server) -> None:
    base, server = task_server
    _, created = _req(
        base, "POST", "/api/tasks",
        {"title": "durable then cancel", "executor_kind": "opencode", "repository": "repo"},
    )
    task_id = created["id"]
    store = server.RequestHandlerClass.store
    lease = store._acquire_durable_lease(
        task_id=task_id, execution_id=created["execution_id"],
        lease_owner="early-durable", expiry_ms=60_000,
    )
    status, payload = _req(base, "POST", f"/api/runs/{task_id}/cancel")
    assert status == 409
    assert payload["error"] == "queue_cancel_unavailable"
    assert payload["reason_code"] == "STATUS_NOT_CANCELLABLE"
    assert store.get_task(task_id).status == "PREPARING_WORKSPACE"
    assert store._get_durable_run(lease.run_id).run_id == lease.run_id


def test_claim_cancel_both_winner_orders_fail_closed(task_server) -> None:
    base, server = task_server
    store = server.RequestHandlerClass.store
    control = server.RequestHandlerClass.control_store
    autonomy = server.RequestHandlerClass.autonomy_service
    now = datetime.now(timezone.utc)
    window = autonomy.activate({
        "policy_id": "claim-cancel-race", "policy_revision": 1,
        "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=1)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"],
        "capabilities": ["execute_task"],
        "max_concurrent_tasks": 2, "max_tasks": 2, "max_retries": 0,
        "confirmation": "ACTIVATE",
    })
    _, first = _req(
        base, "POST", "/api/tasks",
        {"title": "claim first", "executor_kind": "deterministic_fixture"},
    )
    _, second = _req(
        base, "POST", "/api/tasks",
        {"title": "cancel first", "executor_kind": "deterministic_fixture"},
    )

    control.claim_task(
        window_id=window.id, task_id=first["id"], owner="race-owner", lease_ms=60_000
    )
    status, payload = _req(base, "POST", f"/api/runs/{first['id']}/cancel")
    assert status == 409
    assert payload["error"] == "queue_cancel_unavailable"
    assert payload["reason_code"] == "EXECUTION_HISTORY_PRESENT"
    first_claim = store._conn.execute(
        "SELECT status FROM platform_coordinator_claims WHERE task_id = ?",
        (first["id"],),
    ).fetchone()
    assert first_claim["status"] == "ACTIVE"

    status, result = _req(base, "POST", f"/api/runs/{second['id']}/cancel")
    assert status == 200 and result == {"status": "APPLIED"}
    with pytest.raises(TaskStoreError, match="task_not_claimable"):
        control.claim_task(
            window_id=window.id, task_id=second["id"], owner="late-owner", lease_ms=60_000
        )
    assert store._conn.execute(
        "SELECT COUNT(*) AS c FROM platform_coordinator_claims WHERE task_id = ?",
        (second["id"],),
    ).fetchone()["c"] == 0
    assert store._conn.execute(
        "SELECT COUNT(*) AS c FROM platform_budget_reservations WHERE task_id = ?",
        (second["id"],),
    ).fetchone()["c"] == 0
    assert control.get_window(window.id).tasks_started == 1


def test_queue_cancel_event_failure_rolls_back_status_and_event(task_server, monkeypatch) -> None:
    base, server = task_server
    _, created = _req(
        base, "POST", "/api/tasks",
        {"title": "atomic cancel", "executor_kind": "deterministic_fixture"},
    )
    task_id = created["id"]
    store = server.RequestHandlerClass.store
    before_events = store._conn.execute(
        "SELECT COUNT(*) AS c FROM task_events WHERE task_id = ?", (task_id,)
    ).fetchone()["c"]

    def fail_event(**_kwargs):
        raise RuntimeError("injected event failure")

    monkeypatch.setattr(store, "_append_event", fail_event)
    status, payload = _req(base, "POST", f"/api/runs/{task_id}/cancel")
    assert status == 500
    assert payload["error"] == "queue_cancel_failed"
    assert store.get_task(task_id).status == "QUEUED"
    after_events = store._conn.execute(
        "SELECT COUNT(*) AS c FROM task_events WHERE task_id = ?", (task_id,)
    ).fetchone()["c"]
    assert after_events == before_events


def test_queue_cancel_conditional_update_loss_does_not_claim_success(task_server, monkeypatch) -> None:
    _, server = task_server
    store = server.RequestHandlerClass.store
    task = store.create_task(title="conditional update loss", executor_kind="deterministic_fixture")
    store.set_state(task.id, "RUNNING")
    monkeypatch.setattr(
        store, "_queue_cancel_reason_locked", lambda *_args: "QUEUED_UNCLAIMED"
    )
    outcome = store.cancel_queued_task(task.id)
    assert outcome.status == "UNAVAILABLE"
    assert outcome.reason_code == "STATUS_NOT_CANCELLABLE"
    assert store.get_task(task.id).status == "RUNNING"
    assert store._conn.execute(
        "SELECT COUNT(*) AS c FROM task_events "
        "WHERE task_id = ? AND type = 'QUEUE_CANCELLED'",
        (task.id,),
    ).fetchone()["c"] == 0


def test_execute_endpoint_runs_fixture_and_persists(task_server) -> None:
    base, _ = task_server
    _, created = _req(base, "POST", "/api/tasks", {"title": "exec", "executor_kind": "deterministic_fixture"})
    tid = created["id"]
    status, executed = _req(base, "POST", f"/api/tasks/{tid}/execute")
    assert status == 200
    assert executed["status"] == "READY_FOR_REVIEW_FIXTURE"
    assert executed["validation_exit_code"] == 0
    assert executed["validation_command_id"] == "git_diff_check"
    assert executed["changed_files"]
    assert any(e["category"] == "Validation" for e in executed["evidence"])


def test_idempotency_key_across_http_creates_once(task_server) -> None:
    base, _ = task_server
    payload = {"title": "id", "executor_kind": "deterministic_fixture", "idempotency_key": "http-k-1"}
    _, first = _req(base, "POST", "/api/tasks", payload)
    _, second = _req(base, "POST", "/api/tasks", payload)
    assert first["id"] == second["id"]
    _, listed = _req(base, "GET", "/api/tasks")
    assert sum(1 for t in listed["tasks"] if t["id"] == first["id"]) == 1


def test_idempotency_conflict_across_http(task_server) -> None:
    base, _ = task_server
    payload = {"title": "idem", "executor_kind": "deterministic_fixture", "idempotency_key": "http-k-conflict"}
    _req(base, "POST", "/api/tasks", payload)
    status, body = _req(base, "POST", "/api/tasks", {"title": "DIFFERENT", "executor_kind": "deterministic_fixture", "idempotency_key": "http-k-conflict"})
    assert status == 409
    assert "idempotency" in body["error"].lower()


def test_origin_fail_closed(task_server) -> None:
    base, _ = task_server
    status, body = _req(base, "GET", "/api/tasks", origin="https://evil.example")
    assert status == 403
    assert body["error"] == "forbidden"
    assert body["error_class"] == "forbidden"
    assert body["retryable"] is False


def test_missing_title_rejected(task_server) -> None:
    base, _ = task_server
    status, body = _req(base, "POST", "/api/tasks", {"executor_kind": "deterministic_fixture"})
    assert status == 409
    assert "title_required" in body["error"]


def test_unsupported_executor_kind_rejected(task_server) -> None:
    base, _ = task_server
    status, body = _req(base, "POST", "/api/tasks", {"title": "t", "executor_kind": "unregistered-executor"})
    assert status == 409
    assert "unsupported_executor_kind" in body["error"]


def test_unknown_task_returns_404(task_server) -> None:
    base, _ = task_server
    status, _ = _req(base, "GET", "/api/tasks/task-nonexistent")
    assert status == 404


def test_validate_bind_host_loopback_only() -> None:
    assert validate_bind_host("127.0.0.1") == "127.0.0.1"
    assert validate_bind_host("localhost") == "localhost"
    assert validate_bind_host("::1") == "::1"
    with pytest.raises(ValueError):
        validate_bind_host("0.0.0.0")
    with pytest.raises(ValueError):
        validate_bind_host("192.168.1.1")


def _private_wrapper_request(server, *, capability=None, origin="http://localhost:4173",
                             method="GET", body=None, path="/api/tasks"):
    headers = {"Origin": origin, "Accept": "application/json"}
    if capability is not None:
        headers["X-Nerelan-Client-Capability"] = capability
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


@pytest.fixture
def private_wrapper(tmp_path):
    from reverse_agent.platform_v1.local_client_session import LocalClientSession
    store = TaskStore(str(tmp_path / "private-wrapper.sqlite3"))
    session = LocalClientSession()
    delivered = []
    service = TaskService(store=store, local_client_session=session,
                          trusted_client_receiver=delivered.append)
    server, thread = service.start(host="127.0.0.1", port=0)
    try:
        yield service, server, session, delivered
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()
        store._conn.close()


def test_task_service_wrapper_starts_and_serves(private_wrapper) -> None:
    _, server, _, delivered = private_wrapper
    status, body = _private_wrapper_request(server, capability=delivered[0])
    assert status == 200
    assert "tasks" in body


@pytest.mark.parametrize("capability", [None, "wrong", "0" * 64])
def test_actual_wrapper_rejects_missing_or_wrong_identity(private_wrapper, capability):
    _, server, _, _ = private_wrapper
    assert _private_wrapper_request(server, capability=capability)[0] == 401
    assert _private_wrapper_request(server, capability=capability, method="POST",
                                    body={"title": "must not create"})[0] == 401


def test_actual_wrapper_identity_does_not_bypass_origin(private_wrapper):
    _, server, _, delivered = private_wrapper
    assert _private_wrapper_request(server, capability=delivered[0],
                                    origin="https://external.example")[0] == 403


def test_actual_wrapper_client_identity_does_not_supply_execution_pins(private_wrapper):
    service, server, _, delivered = private_wrapper
    status, task = _private_wrapper_request(
        server, capability=delivered[0], method="POST",
        body={"title": "no execution authority", "executor_kind": "deterministic_fixture"},
    )
    assert status == 201
    status, rejection = _private_wrapper_request(
        server, capability=delivered[0], method="POST", body={},
        path="/api/tasks/%s/execute" % task["id"],
    )
    assert status == 409 and rejection["error"].startswith("durable_trusted_identity_missing:")
    unchanged = service.store.get_task(task["id"])
    assert unchanged.status == "QUEUED" and not unchanged.changed_files
    assert service.store._conn.execute("SELECT count(*) FROM durable_runs").fetchone()[0] == 0


def test_actual_wrapper_requires_private_receiver_before_database(tmp_path, monkeypatch):
    db = tmp_path / "never-opened" / "tasks.sqlite3"
    monkeypatch.setenv("REVERSE_AGENT_TASK_DB_PATH", str(db))
    with pytest.raises(ValueError, match="^trusted_client_receiver_required$"):
        TaskService()
    with pytest.raises(TypeError, match="^invalid_trusted_client_receiver$"):
        TaskService(trusted_client_receiver="not callable")
    assert not db.parent.exists()


@pytest.mark.parametrize("injected", [False, True])
def test_actual_wrapper_restart_rotates_and_delivers_before_thread(tmp_path, monkeypatch, injected):
    from reverse_agent.platform_v1.local_client_session import LocalClientSession
    store = TaskStore(str(tmp_path / "restart.sqlite3"))
    session = LocalClientSession() if injected else None
    delivered = []
    service = TaskService(store=store, local_client_session=session,
                          trusted_client_receiver=delivered.append)
    original_start = threading.Thread.start

    def checked_start(thread):
        assert delivered
        assert service._local_client_session.accepts(delivered[-1])
        return original_start(thread)

    monkeypatch.setattr(threading.Thread, "start", checked_start)
    # Invalid fallback proves explicit zero was respected, without reserving
    # a shared fixed port or a race-prone find-free-port step.
    monkeypatch.setenv("REVERSE_AGENT_TASK_SERVICE_PORT", "invalid fallback")
    server = thread = None
    try:
        server, thread = service.start(port=0)
        old = delivered[-1]
        with pytest.raises(RuntimeError, match="task_service_already_started"):
            service.start(port=0)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not service._local_client_session.accepts(old)
        server, thread = service.start(port=0)
        assert len(delivered) == 2 and delivered[-1] != old
        assert _private_wrapper_request(server, capability=old)[0] == 401
        assert _private_wrapper_request(server, capability=delivered[-1])[0] == 200
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        store._conn.close()


def test_actual_wrapper_injected_session_needs_delivery_after_each_start(tmp_path):
    from reverse_agent.platform_v1.local_client_session import LocalClientSession
    store = TaskStore(str(tmp_path / "caller-owned.sqlite3"))
    session = LocalClientSession()
    delivered = []
    session.rotate()
    session.deliver(delivered.append)
    service = TaskService(store=store, local_client_session=session)
    server, thread = service.start(port=0)
    try:
        assert _private_wrapper_request(server, capability=delivered[-1])[0] == 401
        session.deliver(delivered.append)
        assert _private_wrapper_request(server, capability=delivered[-1])[0] == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store._conn.close()


@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt])
def test_actual_wrapper_failed_delivery_closes_revokes_and_redacts(tmp_path, monkeypatch, failure):
    import traceback
    from reverse_agent.platform_v1 import task_service as module
    from reverse_agent.platform_v1.local_client_session import LocalClientSession
    store = TaskStore(str(tmp_path / "failed-delivery.sqlite3"))
    session = LocalClientSession()
    delivered, servers, starts = [], [], []
    original_server = module._ClientTaskServer

    def capture_server(*args, **kwargs):
        server = original_server(*args, **kwargs)
        servers.append(server)
        return server

    def reject(value):
        delivered.append(value)
        raise failure(value)

    monkeypatch.setattr(module, "_ClientTaskServer", capture_server)
    monkeypatch.setattr(threading.Thread, "start", lambda thread: starts.append(thread))
    service = TaskService(store=store, local_client_session=session,
                          trusted_client_receiver=reject)
    try:
        with pytest.raises(RuntimeError, match="^client_session_bootstrap_failed$") as error:
            service.start(port=0)
        assert delivered and not session.accepts(delivered[0])
        assert len(servers) == 1 and servers[0].socket.fileno() == -1
        assert not starts and service._server is None
        assert delivered[0] not in "".join(traceback.format_exception(error.value))
    finally:
        store._conn.close()


def test_actual_wrapper_thread_start_failure_closes_and_revokes(tmp_path, monkeypatch):
    from reverse_agent.platform_v1 import task_service as module
    from reverse_agent.platform_v1.local_client_session import LocalClientSession
    store = TaskStore(str(tmp_path / "failed-thread.sqlite3"))
    session = LocalClientSession()
    delivered, servers = [], []
    original_server = module._ClientTaskServer

    def capture_server(*args, **kwargs):
        server = original_server(*args, **kwargs)
        servers.append(server)
        return server

    def reject_start(thread):
        raise RuntimeError("thread_start_failed")

    monkeypatch.setattr(module, "_ClientTaskServer", capture_server)
    monkeypatch.setattr(threading.Thread, "start", reject_start)
    service = TaskService(store=store, local_client_session=session,
                          trusted_client_receiver=delivered.append)
    try:
        with pytest.raises(RuntimeError, match="^thread_start_failed$"):
            service.start(port=0)
        assert delivered and not session.accepts(delivered[0])
        assert servers[0].socket.fileno() == -1 and service._server is None
    finally:
        store._conn.close()


def test_router_injection_http_execute(task_server) -> None:
    from reverse_agent.platform_v1.task_runtime import (
        ExecutorRouter,
        DeterministicFixtureExecutor,
    )

    base, _ = task_server

    dispatched_kinds: list[str] = []

    class _TracingFixtureExecutor:
        def __init__(self, **kwargs):
            self._inner = DeterministicFixtureExecutor(**kwargs)
        def execute(self, task_id, store, **kw):
            dispatched_kinds.append("deterministic_fixture")
            return self._inner.execute(task_id, store, **kw)
        def __getattr__(self, name):
            return getattr(self._inner, name)

    store = TaskStore(":memory:")
    router = ExecutorRouter()
    router.replace("deterministic_fixture", _TracingFixtureExecutor)

    from http.server import ThreadingHTTPServer

    handler_cls = _handler_factory(
        store, router,
        autonomy_service=_legacy_fixture_autonomy(store),
        allowed_origin="http://localhost:5173",
        execution_authority_sha="test_authority",
        planning_sha="test_planning",
        local_client_session=client_session(),
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        trace_base = "http://127.0.0.1:%d" % port
        _, created = _req(trace_base, "POST", "/api/tasks", {"title": "inj", "executor_kind": "deterministic_fixture"})
        tid = created["id"]
        before = len(dispatched_kinds)
        status, executed = _req(trace_base, "POST", f"/api/tasks/{tid}/execute")
        assert status == 200
        assert executed["status"] == "READY_FOR_REVIEW_FIXTURE"
        assert len(dispatched_kinds) > before
        assert dispatched_kinds[-1] == "deterministic_fixture"
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# Timeline regression (v4-F1): executor runs while state == RUNNING, not VALIDATING
# ---------------------------------------------------------------------------

def test_task_service_executor_runs_while_state_is_running_not_validating(tmp_path) -> None:
    from reverse_agent.platform_v1.task_runtime import (
        DeterministicFixtureExecutor,
    )

    db_path = str(tmp_path / "tasks.sqlite3")
    store = TaskStore(db_path=db_path)

    states_at_dispatch: list[str] = []

    class _TimelineFixtureExecutor:
        def __init__(self, **kwargs):
            self._inner = DeterministicFixtureExecutor(**kwargs)
        def execute(self, task_id, store, **kw):
            states_at_dispatch.append(store.get_task(task_id).status)
            return self._inner.execute(task_id, store, **kw)
        def __getattr__(self, name):
            return getattr(self._inner, name)

    router = ExecutorRouter()
    router.replace("deterministic_fixture", _TimelineFixtureExecutor)

    handler_cls = _handler_factory(
        store, router,
        autonomy_service=_legacy_fixture_autonomy(store),
        allowed_origin="http://localhost:5173",
        execution_authority_sha="test_authority",
        planning_sha="test_planning",
        local_client_session=client_session(),
    )
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = "http://127.0.0.1:%d" % port
        _, created = _req(base, "POST", "/api/tasks", {"title": "timeline", "executor_kind": "deterministic_fixture"})
        tid = created["id"]
        status, executed = _req(base, "POST", f"/api/tasks/{tid}/execute")
        assert status == 200
        assert executed["status"] == "READY_FOR_REVIEW_FIXTURE"
        assert states_at_dispatch, "executor must be dispatched"
        for s in states_at_dispatch:
            assert s == "RUNNING", s
            assert s != "VALIDATING", s
            assert s != "READY_FOR_REVIEW", s
    finally:
        server.shutdown()
        server.server_close()


def test_task_service_validator_runs_after_executor(tmp_path) -> None:
    from reverse_agent.platform_v1.task_runtime import (
        ExecutorRouter,
        DeterministicFixtureExecutor,
    )

    db_path = str(tmp_path / "tasks.sqlite3")
    store = TaskStore(db_path=db_path)

    class _StateObserverExecutor:
        def __init__(self, **kwargs):
            self._inner = DeterministicFixtureExecutor(**kwargs)
            self.states: list[tuple[str, str]] = []

        def execute(self, task_id, store, **kw):
            before = store.get_task(task_id).status
            result = self._inner.execute(task_id, store, **kw)
            after = store.get_task(task_id).status
            self.states.append((before, after))
            return result

        def __getattr__(self, name):
            return getattr(self._inner, name)

    router = ExecutorRouter()
    router.replace("deterministic_fixture", _StateObserverExecutor)

    handler_cls = _handler_factory(
        store, router,
        autonomy_service=_legacy_fixture_autonomy(store),
        allowed_origin="http://localhost:5173",
        execution_authority_sha="test_authority",
        planning_sha="test_planning",
        local_client_session=client_session(),
    )
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = "http://127.0.0.1:%d" % port
        _, created = _req(base, "POST", "/api/tasks", {"title": "timeline2", "executor_kind": "deterministic_fixture"})
        tid = created["id"]
        status, executed = _req(base, "POST", f"/api/tasks/{tid}/execute")
        assert status == 200
        assert executed["status"] == "READY_FOR_REVIEW_FIXTURE"
        task = store.get_task(tid)
        assert task.validation_exit_code == 0
        assert task.validation_command_id == "git_diff_check"
    finally:
        server.shutdown()
        server.server_close()


def test_frontend_task_test_status_requires_functional_validation_surface(monkeypatch) -> None:
    import reverse_agent.platform_v1.task_runtime as task_runtime_module
    from reverse_agent.platform_v1.task_service import _map_task_to_frontend

    hygiene = _map_task_to_frontend({
        "id": "t", "title": "t", "status": "READY_FOR_REVIEW",
        "executor_kind": "opencode", "validation_exit_code": 0,
        "validation_command_id": "git_diff_check",
        "failure_classification": "",
    })
    assert hygiene["testStatus"] == "PENDING"

    unknown = _map_task_to_frontend({
        "id": "t", "title": "t", "status": "READY_FOR_REVIEW",
        "executor_kind": "opencode", "validation_exit_code": 0,
        "validation_command_id": "not_approved",
        "failure_classification": "",
    })
    assert unknown["testStatus"] == "PENDING"

    missing = _map_task_to_frontend({
        "id": "t", "title": "t", "status": "READY_FOR_REVIEW",
        "executor_kind": "opencode", "validation_exit_code": 0,
        "failure_classification": "",
    })
    assert missing["testStatus"] == "PENDING"

    fail = _map_task_to_frontend({
        "id": "t", "title": "t", "status": "FAILED",
        "executor_kind": "opencode", "validation_exit_code": 1,
        "validation_command_id": "git_diff_check",
        "failure_classification": "",
    })
    assert fail["testStatus"] == "FAIL"

    stale_success = _map_task_to_frontend({
        "id": "t", "title": "t", "status": "READY_FOR_REVIEW",
        "executor_kind": "opencode", "validation_exit_code": 0,
        "validation_command_id": "git_diff_check",
        "failure_classification": "execution_failed",
    })
    assert stale_success["testStatus"] == "FAIL"

    monkeypatch.setitem(
        task_runtime_module._VALIDATION_COMMAND_SURFACES,
        "functional-fixture",
        task_runtime_module.VALIDATION_SURFACE_FUNCTIONAL,
    )
    functional = _map_task_to_frontend({
        "id": "t", "title": "t", "status": "READY_FOR_REVIEW",
        "executor_kind": "opencode", "validation_exit_code": 0,
        "validation_command_id": "functional-fixture",
        "failure_classification": "",
    })
    # A registered surface and exit zero still lack the frozen, tested artifact.
    assert functional["testStatus"] == "PENDING"
    assert functional["functionalValidation"]["verified"] is False


def test_frontend_task_test_status_is_running_while_validating() -> None:
    from reverse_agent.platform_v1.task_service import _map_task_to_frontend

    val = _map_task_to_frontend({
        "id": "t", "title": "t", "status": "VALIDATING",
        "executor_kind": "opencode",
    })
    assert val["testStatus"] == "RUNNING"

    running = _map_task_to_frontend({
        "id": "t", "title": "t", "status": "RUNNING",
        "executor_kind": "opencode",
    })
    assert running["testStatus"] == "PENDING"


def test_ready_for_human_next_action_is_executor_neutral() -> None:
    from reverse_agent.platform_v1.task_service import _map_task_to_frontend

    ok = _map_task_to_frontend({
        "id": "t", "title": "t", "status": "READY_FOR_REVIEW",
        "executor_kind": "opencode", "validation_exit_code": 0,
        "validation_command_id": "git_diff_check",
        "failure_classification": "",
    })
    assert ok["state"] == "READY_FOR_HUMAN"
    assert ok["testStatus"] == "PENDING"
    assert "functional acceptance evidence" in ok["nextAction"].lower()
    assert "fixture" not in ok["nextAction"].lower()


# ---------------------------------------------------------------------------
# Repository selection / discovery
# ---------------------------------------------------------------------------

class _TestRepoAdapter:
    """Minimal fake GitHub adapter returning configured repositories."""

    def __init__(self, repos=None, fail_with=None):
        from reverse_agent.platform_v1.github_adapter import (
            GitHubAdapterError, Repository,
        )
        self._repos = tuple(repos) if repos else ()
        self._fail_with = fail_with
        self.call_count = 0

    def get_workflow_runs(self, repository, exact_head_sha):
        return ()

    def discover_repositories(self):
        from reverse_agent.platform_v1.github_adapter import GitHubAdapterError
        self.call_count += 1
        if self._fail_with is not None:
            raise self._fail_with
        return self._repos


@pytest.fixture()
def task_server_with_github(tmp_path):
    """Task server with an injected fake GitHub adapter."""
    from reverse_agent.platform_v1.github_adapter import Repository
    from reverse_agent.platform_v1.task_service import _handler_factory

    db_path = str(tmp_path / "tasks.sqlite3")
    store = TaskStore(db_path=db_path)
    router = ExecutorRouter()
    repos = (
        Repository(
            full_name="dddd2024/reverse-agent",
            html_url="https://github.com/dddd2024/reverse-agent",
            is_private=False,
            default_branch="main",
        ),
        Repository(
            full_name="dddd2024/another-repo",
            html_url="https://github.com/dddd2024/another-repo",
            is_private=True,
            default_branch="develop",
        ),
    )
    adapter = _TestRepoAdapter(repos=repos)
    handler_cls = _handler_factory(
        store, router,
        allowed_origin="http://localhost:5173",
        github_adapter=adapter,
        local_client_session=client_session(),
    )
    from http.server import ThreadingHTTPServer
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield "http://127.0.0.1:%d" % port, server, adapter
    server.shutdown()
    server.server_close()


def test_opencode_task_without_repository_rejected(task_server) -> None:
    """R2 v2: opencode executor requires an explicit repository; missing -> 409."""
    base_url, server = task_server
    status, body = _req(base_url, "POST", "/api/tasks", {
        "title": "real opencode task",
        "executor_kind": "opencode",
        "idempotency_key": "repo-test-1",
    })
    assert status == 409
    assert "repository_required" in body["error"]


def test_opencode_task_without_repository_rejected_without_origin(tmp_path) -> None:
    """Raw HTTP regression: opencode executor without explicit repository
    must be rejected even when no Origin header is present."""
    import tempfile as _tmp
    import http.client as _http
    import json as _json
    import threading as _thread

    db_path = str(tmp_path / "tasks_no_origin.sqlite3")
    store = TaskStore(db_path=db_path)
    router = ExecutorRouter()
    handler_cls = _handler_factory(store, router, allowed_origin="http://localhost:5173", local_client_session=client_session(),)
    from http.server import ThreadingHTTPServer as _Srv
    server = _Srv(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = _thread.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        body_bytes = _json.dumps({
            "title": "opencode-no-origin-no-repo",
            "executor_kind": "opencode",
        }).encode("utf-8")
        conn = _http.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(
            "POST",
            "/api/tasks",
            body=body_bytes,
            headers=client_headers({"Content-Type": "application/json"}),
        )
        resp = conn.getresponse()
        data = resp.read().decode("utf-8")
        conn.close()
        assert resp.status == 409
        assert "repository_required_for_opencode" in data
    finally:
        server.shutdown()
        server.server_close()


def test_fixture_task_without_repository_still_works(task_server) -> None:
    """deterministic_fixture remains provider-free; no repository required."""
    base_url, server = task_server
    status, _ = _req(base_url, "POST", "/api/tasks", {
        "title": "fixture task",
        "executor_kind": "deterministic_fixture",
        "idempotency_key": "repo-test-2",
    })
    assert status == 201


def test_opencode_task_with_repository_accepted(task_server) -> None:
    """opencode with explicit repository creates successfully."""
    base_url, server = task_server
    status, body = _req(base_url, "POST", "/api/tasks", {
        "title": "real opencode task",
        "executor_kind": "opencode",
        "repository": "https://github.com/dddd2024/reverse-agent",
        "idempotency_key": "repo-test-3",
    })
    assert status == 201
    assert body["repository"] == "https://github.com/dddd2024/reverse-agent"
    assert body["executor_kind"] == "opencode"


def test_repository_catalog_endpoint_success(task_server_with_github) -> None:
    """GET /api/repositories returns sanitized metadata from injected adapter."""
    base_url, server, adapter = task_server_with_github
    status, body = _req(base_url, "GET", "/api/repositories")
    assert status == 200
    repos = body["repositories"]
    assert len(repos) == 2
    assert repos[0]["full_name"] == "dddd2024/reverse-agent"
    assert repos[0]["html_url"] == "https://github.com/dddd2024/reverse-agent"
    assert repos[0]["is_private"] is False
    assert repos[0]["visibility"] == "public"
    assert repos[1]["full_name"] == "dddd2024/another-repo"
    assert repos[1]["is_private"] is True
    assert repos[1]["visibility"] == "private"
    assert body["total"] == 2
    assert adapter.call_count == 1


def test_repository_catalog_endpoint_adapter_unavailable(task_server) -> None:
    """GET /api/repositories without injected adapter -> 503."""
    base_url, server = task_server
    status, body = _req(base_url, "GET", "/api/repositories")
    assert status == 503
    assert body["error"] == "github_adapter_unavailable"


def test_repository_catalog_endpoint_adapter_error_sanitized(task_server_with_github) -> None:
    """GET /api/repositories with failing adapter -> 500 sanitized error."""
    from reverse_agent.platform_v1.github_adapter import GitHubAdapterError
    from reverse_agent.platform_v1.task_service import _handler_factory

    # Re-create server with failing adapter
    base_url, _, _ = task_server_with_github
    server_used, _ = task_server_with_github[:2]
    # We'll just use the adapter that was already created but force it to fail
    # by creating a new server
    import tempfile
    tmp = tempfile.mkdtemp()
    from reverse_agent.platform_v1.run_store import TaskStore as TS
    store2 = TS(db_path=str(tmp + "/t.db"))
    failing_adapter = _TestRepoAdapter(fail_with=GitHubAdapterError("gh_repo_list_failed", "exit=1"))
    handler_cls2 = _handler_factory(
        store2, ExecutorRouter(),
        allowed_origin="http://localhost:5173",
        github_adapter=failing_adapter,
        local_client_session=client_session(),
    )
    from http.server import ThreadingHTTPServer
    s2 = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls2)
    port2 = s2.server_address[1]
    t2 = threading.Thread(target=s2.serve_forever, daemon=True)
    t2.start()
    try:
        status, body = _req(
            "http://127.0.0.1:%d" % port2, "GET", "/api/repositories"
        )
        assert status == 500
        assert body["error"] == "repository_discovery_failed"
    finally:
        s2.shutdown()
        s2.server_close()


def test_repository_preserved_in_task_create_readback(task_server) -> None:
    """Selected repository is preserved through create and readback."""
    base_url, server = task_server
    repo_url = "https://github.com/dddd2024/reverse-agent"
    status, body = _req(base_url, "POST", "/api/tasks", {
        "title": "repo-preserved",
        "executor_kind": "opencode",
        "repository": repo_url,
        "idempotency_key": "repo-preserved-1",
    })
    assert status == 201
    task_id = body["id"]
    status2, body2 = _req(base_url, "GET", f"/api/tasks/{task_id}")
    assert status2 == 200
    assert body2["repository"] == repo_url


# ---------------------------------------------------------------------------
# Regression: CombinedTrustedHost production wiring supplies LiveGitHubAdapter
# ---------------------------------------------------------------------------

def test_combined_trusted_host_wires_live_github_adapter(tmp_path) -> None:
    """CombinedTrustedHost start() creates a LiveGitHubAdapter and passes it
    to the Task API handler, so GET /api/repositories never returns 503 in
    production when no explicit adapter was injected.
    """
    from reverse_agent.platform_v1.github_adapter import LiveGitHubAdapter
    from reverse_agent.platform_v1.task_service import _handler_factory
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    host = CombinedTrustedHost( local_client_session=client_session(activate=False),)
    assert host.github_adapter is None

    db_path = str(tmp_path / "ctw.db")
    host = CombinedTrustedHost(
        task_db_path=db_path,
        model_control_port=0,
        task_api_port=0,
        allowed_origin="http://localhost:5173",
        local_client_session=client_session(activate=False),
    )
    host.start()
    try:
        base = host.task_api_url
        assert base.startswith("http://127.0.0.1:")
        status, body = _req(base, "GET", "/api/repositories")
        assert status in (200, 500), (
            f"CombinedTrustedHost must not return 503 github_adapter_unavailable; got {status}: {body}"
        )
    finally:
        host.stop()


def test_combined_trusted_host_allows_fake_adapter_injection(tmp_path) -> None:
    """CombinedTrustedHost still accepts an injected fake adapter for tests."""
    from reverse_agent.platform_v1.github_adapter import (
        FakeGitHubAdapter, Repository,
    )
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    fake = FakeGitHubAdapter(
        repositories=(
            Repository(
                full_name="test/repo",
                html_url="https://github.com/test/repo",
                is_private=False,
                default_branch="main",
            ),
        )
    )
    db_path = str(tmp_path / "ctw2.db")
    host = CombinedTrustedHost(
        task_db_path=db_path,
        model_control_port=0,
        task_api_port=0,
        allowed_origin="http://localhost:5173",
        github_adapter=fake,
        local_client_session=client_session(activate=False),
    )
    assert host.github_adapter is fake
    host.start()
    try:
        base = host.task_api_url
        status, body = _req(base, "GET", "/api/repositories")
        assert status == 200, body
        assert len(body["repositories"]) == 1
        assert body["repositories"][0]["full_name"] == "test/repo"
    finally:
        host.stop()


# ---------------------------------------------------------------------------
# Issue #192: orchestration_mode HTTP API and dispatch
# ---------------------------------------------------------------------------

def test_create_task_default_orchestration_mode_is_single(task_server) -> None:
    base, _ = task_server
    status, body = _req(
        base, "POST", "/api/tasks", {"title": "default-mode"}
    )
    assert status == 201
    assert body["orchestration_mode"] == "single"
    tid = body["id"]
    status2, got = _req(base, "GET", f"/api/tasks/{tid}")
    assert status2 == 200
    assert got["orchestration_mode"] == "single"


def test_create_task_sequential_team_persists_and_readback(task_server) -> None:
    base, _ = task_server
    payload = {
        "title": "seq task",
        "executor_kind": "opencode",
        "repository": "https://github.com/dddd2024/reverse-agent",
        "orchestration_mode": "sequential_team",
        "idempotency_key": "issue192-seq-create-1",
    }
    status, created = _req(base, "POST", "/api/tasks", payload)
    assert status == 201
    assert created["orchestration_mode"] == "sequential_team"
    assert created["executor_kind"] == "opencode"
    tid = created["id"]
    status2, got = _req(base, "GET", f"/api/tasks/{tid}")
    assert status2 == 200
    assert got["orchestration_mode"] == "sequential_team"


def test_create_task_invalid_orchestration_mode_fails_closed(task_server) -> None:
    base, _ = task_server
    status, body = _req(
        base,
        "POST",
        "/api/tasks",
        {
            "title": "bad",
            "executor_kind": "opencode",
            "repository": "https://github.com/dddd2024/reverse-agent",
            "orchestration_mode": "parallel",
        },
    )
    assert status == 409
    assert "unsupported_orchestration_mode" in body["error"]


def test_create_task_sequential_team_with_fixture_fails_closed(task_server) -> None:
    base, _ = task_server
    status, body = _req(
        base,
        "POST",
        "/api/tasks",
        {
            "title": "bad",
            "executor_kind": "deterministic_fixture",
            "orchestration_mode": "sequential_team",
        },
    )
    assert status == 409
    assert "sequential_team_requires_opencode_executor" in body["error"]


def test_sequential_task_execute_dispatches_to_sequential_team_method_once(
    tmp_path,
) -> None:
    from reverse_agent.platform_v1.task_execution import TaskExecutionService
    from reverse_agent.platform_v1.task_runtime import (
        ExecutorRuntimeError,
        ExecutorRouter,
    )

    db_path = str(tmp_path / "seq_dispatch.sqlite3")
    store = TaskStore(db_path=db_path)

    class _TracingTaskExecutionService(TaskExecutionService):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.execute_calls = 0
            self.execute_sequential_team_calls = 0

        def execute(self, task_id, **kwargs):
            self.execute_calls += 1
            raise ExecutorRuntimeError("traced", "execute should not be called")

        def execute_sequential_team(self, task_id, **kwargs):
            self.execute_sequential_team_calls += 1
            from reverse_agent.platform_v1.task_execution import TaskExecutionError
            raise TaskExecutionError("traced_sequential")

    router = ExecutorRouter()
    svc = _TracingTaskExecutionService(
        store=store, router=router,
    )

    seq_task = store.create_task(
        title="seq dispatch",
        executor_kind="opencode",
        orchestration_mode="sequential_team",
    )
    store.transition_to(seq_task.id, "QUEUED")

    try:
        svc.execute_sequential_team(
            task_id=seq_task.id,
            workspace_root=str(tmp_path / "ws"),
        )
    except Exception:
        pass

    assert svc.execute_calls == 0
    assert svc.execute_sequential_team_calls == 1


def test_http_resume_sequential_routes_to_durable_recovery_once(
    tmp_path, monkeypatch
) -> None:
    """The public resume route must preserve the sequential durable path.

    This is provider-free: a tracing service replaces durable execution and
    proves that the API dispatches exactly one sequential resume, never the
    single-mode path.
    """
    from http.server import ThreadingHTTPServer
    import reverse_agent.platform_v1.task_service as task_service_module

    store = TaskStore(db_path=str(tmp_path / "resume-route.sqlite3"))
    task = store.create_task(
        title="issue-246-http-resume",
        executor_kind="opencode",
        orchestration_mode="sequential_team",
    )
    store._acquire_durable_lease(
        task_id=task.id,
        execution_id=f"exec-{task.id}",
        lease_owner="expired-worker",
        execution_authority_sha="test_authority",
        planning_sha="test_planning",
    )

    calls = []

    class TracingDurableExecutionService:
        def __init__(self, **kwargs):
            self.store = kwargs["store"]

        def resume_single(self, **kwargs):
            raise AssertionError("single resume must not be selected")

        def resume_sequential_team(self, **kwargs):
            calls.append(kwargs)
            return object()

    monkeypatch.setattr(
        task_service_module,
        "DurableExecutionService",
        TracingDurableExecutionService,
    )
    handler_cls = _handler_factory(
        store,
        ExecutorRouter(),
        autonomy_service=_legacy_fixture_autonomy(store),
        allowed_origin="http://localhost:5173",
        execution_authority_sha="test_authority",
        planning_sha="test_planning",
        local_client_session=client_session(),
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        status, body = _req(base, "POST", f"/api/tasks/{task.id}/resume")
        assert status == 200
        assert body["id"] == task.id
    finally:
        server.shutdown()
        server.server_close()

    assert calls == [{"task_id": task.id, "lease_owner": "task-api-resume"}]


def test_single_task_execute_does_not_call_sequential_team(tmp_path) -> None:
    from reverse_agent.platform_v1.task_execution import TaskExecutionService
    from reverse_agent.platform_v1.task_runtime import (
        ExecutorRuntimeError,
        ExecutorRouter,
    )

    db_path = str(tmp_path / "single_dispatch.sqlite3")
    store = TaskStore(db_path=db_path)

    class _TracingService(TaskExecutionService):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.execute_calls = 0
            self.execute_sequential_team_calls = 0

        def execute(self, task_id, **kwargs):
            self.execute_calls += 1
            raise ExecutorRuntimeError("traced", "execute called")

        def execute_sequential_team(self, task_id, **kwargs):
            self.execute_sequential_team_calls += 1
            raise ExecutorRuntimeError("traced_seq", "seq should not be called")

    router = ExecutorRouter()
    svc = _TracingService(store=store, router=router)

    single_task = store.create_task(
        title="single dispatch",
        executor_kind="deterministic_fixture",
        orchestration_mode="single",
    )

    try:
        svc.execute(
            task_id=single_task.id,
            workspace_root=str(tmp_path / "ws"),
        )
    except Exception:
        pass

    assert svc.execute_calls == 1
    assert svc.execute_sequential_team_calls == 0


def test_http_execute_uses_persisted_mode_not_request_override(tmp_path) -> None:
    from http.server import ThreadingHTTPServer
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter

    db_path = str(tmp_path / "persist_mode.sqlite3")
    store = TaskStore(db_path=db_path)
    router = ExecutorRouter()
    handler_cls = _handler_factory(store, router, allowed_origin="http://localhost:5173", local_client_session=client_session(),)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = "http://127.0.0.1:%d" % port
        _, created = _req(
            base,
            "POST",
            "/api/tasks",
            {
                "title": "persist-mode-test",
                "executor_kind": "opencode",
                "repository": "https://github.com/dddd2024/reverse-agent",
                "orchestration_mode": "sequential_team",
            },
        )
        assert created["orchestration_mode"] == "sequential_team"
        tid = created["id"]

        override_body = {"orchestration_mode": "single", "validation_command_id": "x"}
        _req(base, "POST", f"/api/tasks/{tid}/execute", override_body)

        task_after = store.get_task(tid)
        assert task_after.orchestration_mode == "sequential_team"
    finally:
        server.shutdown()
        server.server_close()


def test_sequential_task_preserves_binding_ref_through_http(
    task_server,
) -> None:
    base, _ = task_server
    payload = {
        "title": "seq-binding",
        "executor_kind": "opencode",
        "repository": "https://github.com/dddd2024/reverse-agent",
        "orchestration_mode": "sequential_team",
        "binding_ref": "coding-fast",
        "model_profile_ref": "legacy-profile",
        "idempotency_key": "issue192-seq-binding-1",
    }
    status, created = _req(base, "POST", "/api/tasks", payload)
    assert status == 201
    assert created["binding_ref"] == "coding-fast"
    assert created["orchestration_mode"] == "sequential_team"
    assert created["model_profile_ref"] == "legacy-profile"
    tid = created["id"]
    status2, got = _req(base, "GET", f"/api/tasks/{tid}")
    assert status2 == 200
    assert got["binding_ref"] == "coding-fast"
    assert got["orchestration_mode"] == "sequential_team"
    assert got["model_profile_ref"] == "legacy-profile"


def test_http_execute_mode_dispatches_correctly_for_sequential_team(
    tmp_path,
) -> None:
    from http.server import ThreadingHTTPServer
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter

    db_path = str(tmp_path / "http-seq-dispatch.sqlite3")
    store = TaskStore(db_path=db_path)
    router = ExecutorRouter()
    handler_cls = _handler_factory(store, router, allowed_origin="http://localhost:5173", local_client_session=client_session(),)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = "http://127.0.0.1:%d" % port
        _, created = _req(
            base,
            "POST",
            "/api/tasks",
            {
                "title": "http-seq-test",
                "executor_kind": "opencode",
                "repository": "https://github.com/dddd2024/reverse-agent",
                "orchestration_mode": "sequential_team",
                "binding_ref": "coding-fast",
            },
        )
        assert created["orchestration_mode"] == "sequential_team"
        assert created["binding_ref"] == "coding-fast"
        tid = created["id"]

        _req(base, "POST", f"/api/tasks/{tid}/execute", {})

        task_after = store.get_task(tid)
        assert task_after.orchestration_mode == "sequential_team"
        assert task_after.binding_ref == "coding-fast"
    finally:
        server.shutdown()
        server.server_close()


def test_http_response_contains_no_credentials(task_server) -> None:
    import re
    base, _ = task_server
    payload = {
        "title": "no-leak",
        "executor_kind": "opencode",
        "repository": "https://github.com/dddd2024/reverse-agent",
        "orchestration_mode": "single",
        "binding_ref": "coding-fast",
    }
    status, created = _req(base, "POST", "/api/tasks", payload)
    assert status == 201
    response_text = json.dumps(created)
    assert not re.search(r"(?i)api[_-]?key\s*[:=]\s*['\"]?[a-zA-Z0-9+/=]{16,}", response_text)
    assert not re.search(r"(?i)bearer\s+[a-zA-Z0-9+/=]{16,}", response_text)
    assert not re.search(r"(?i)(?:ghp|gho|ghu|ghs|ghr)_[a-zA-Z0-9]{20,}", response_text)


def test_single_mode_execute_backward_compatible_http(tmp_path) -> None:
    from http.server import ThreadingHTTPServer
    from reverse_agent.platform_v1.task_runtime import (
        ExecutorRouter,
        DeterministicFixtureExecutor,
    )

    db_path = str(tmp_path / "bc-single.sqlite3")
    store = TaskStore(db_path=db_path)

    dispatched: list[str] = []

    class _TraceFixtureExecutor:
        def __init__(self, **kwargs):
            self._inner = DeterministicFixtureExecutor(**kwargs)
        def execute(self, task_id, store, **kw):
            dispatched.append("deterministic_fixture")
            return self._inner.execute(task_id, store, **kw)
        def __getattr__(self, name):
            return getattr(self._inner, name)

    router = ExecutorRouter()
    router.replace("deterministic_fixture", _TraceFixtureExecutor)

    handler_cls = _handler_factory(
        store, router,
        autonomy_service=_legacy_fixture_autonomy(store),
        allowed_origin="http://localhost:5173",
        execution_authority_sha="test_authority",
        planning_sha="test_planning",
        local_client_session=client_session(),
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = "http://127.0.0.1:%d" % port
        _, created = _req(
            base,
            "POST",
            "/api/tasks",
            {"title": "bc-single", "executor_kind": "deterministic_fixture"},
        )
        assert created["orchestration_mode"] == "single"
        tid = created["id"]
        status, executed = _req(base, "POST", f"/api/tasks/{tid}/execute")
        assert status == 200
        assert executed["status"] == "READY_FOR_REVIEW_FIXTURE"
        assert executed["orchestration_mode"] == "single"
        assert len(dispatched) == 1
        assert dispatched[0] == "deterministic_fixture"
    finally:
        server.shutdown()
        server.server_close()


def test_binding_ref_and_orchestration_mode_persisted_together(
    tmp_path,
) -> None:
    import sqlite3 as _sqlite3
    db_path = str(tmp_path / "persist-together.sqlite3")
    store = TaskStore(db_path=db_path)
    task = store.create_task(
        title="persist-both",
        executor_kind="opencode",
        binding_ref="coding-fast",
        orchestration_mode="sequential_team",
    )
    raw = store._conn.execute(
        "SELECT binding_ref, orchestration_mode FROM tasks WHERE id = ?",
        (task.id,),
    ).fetchone()
    assert raw["binding_ref"] == "coding-fast"
    assert raw["orchestration_mode"] == "sequential_team"


# ---------------------------------------------------------------------------
# Issue #265 / #260: Inbox, Roadmap and Agent Runs read-model endpoints
# ---------------------------------------------------------------------------

def test_inbox_capture_list_promote_dismiss_over_http(task_server) -> None:
    base, _ = task_server
    status, item = _req(base, "POST", "/api/inbox", {
        "title": "Idea", "objective": "做一个无人值守平台",
    })
    assert status == 201
    assert item["status"] == "CAPTURED"
    assert item["promoted_goal_id"] == ""

    status, listing = _req(base, "GET", "/api/inbox")
    assert status == 200
    assert listing["total"] == 1
    assert listing["items"][0]["id"] == item["id"]

    status, promoted = _req(base, "POST", f"/api/inbox/{item['id']}/promote")
    assert status == 200
    goal_id = promoted["goal"]["id"]
    assert promoted["goal"]["status"] == "DRAFT"
    assert promoted["item"]["promoted_goal_id"] == goal_id

    status, again = _req(base, "POST", f"/api/inbox/{item['id']}/promote")
    assert status == 200
    assert again["goal"]["id"] == goal_id

    status, goals = _req(base, "GET", "/api/goals")
    assert status == 200
    assert goals["total"] == 1

    status, other = _req(base, "POST", "/api/inbox", {"objective": "第二个想法"})
    assert status == 201
    status, dismissed = _req(base, "POST", f"/api/inbox/{other['id']}/dismiss")
    assert status == 200
    assert dismissed["status"] == "DISMISSED"

    status, history = _req(base, "GET", "/api/inbox")
    assert history["total"] == 2

    status, _ = _req(base, "POST", f"/api/inbox/{other['id']}/promote")
    assert status == 409


def test_inbox_capture_rejects_secret_fields_over_http(task_server) -> None:
    base, _ = task_server
    status, body = _req(base, "POST", "/api/inbox", {
        "objective": "x", "api_key": "k" * 20,
    })
    assert status == 409
    assert "sensitive_control_field_rejected" in body["error"]


def test_roadmap_phase_lifecycle_and_derived_status_over_http(task_server) -> None:
    base, _ = task_server
    status, goal = _req(base, "POST", "/api/goals", {
        "objective": "roadmap goal",
        "idempotency_key": "roadmap-http-1",
        "executor_kind": "deterministic_fixture",
        "orchestration_mode": "single",
    })
    assert status == 201

    status, phase = _req(base, "POST", "/api/roadmap", {
        "title": "Phase 0", "position": 1, "description": "基础",
    })
    assert status == 201
    assert phase["derived_status"] == "PLANNED"
    assert phase["goals"] == []

    status, attached = _req(base, "POST", f"/api/roadmap/{phase['id']}/attach", {
        "goal_id": goal["id"],
    })
    assert status == 200
    assert attached["goals"][0]["id"] == goal["id"]
    assert attached["derived_status"] == "PLANNED"

    status, planned = _req(base, "POST", f"/api/goals/{goal['id']}/plan", {
        "expected_revision": 1,
        "tasks": [{"id": "T001", "title": "t", "instruction": "i"}],
    })
    assert status == 200
    status, approved = _req(base, "POST", f"/api/goals/{goal['id']}/approve", {
        "expected_revision": 1,
    })
    assert status == 200

    status, listing = _req(base, "GET", "/api/roadmap")
    assert status == 200
    assert listing["phases"][0]["derived_status"] == "PLANNED"
    assert listing["phases"][0]["goals"][0]["status"] == "APPROVED"

    status, _ = _req(base, "POST", f"/api/roadmap/{phase['id']}/detach", {
        "goal_id": goal["id"],
    })
    assert status == 200
    status, detached = _req(base, "GET", "/api/roadmap")
    assert detached["phases"][0]["goals"] == []

    status, _ = _req(base, "POST", f"/api/roadmap/{phase['id']}/attach", {})
    assert status == 400


def test_agent_runs_listing_and_detail_over_http(task_server) -> None:
    base, server = task_server
    status, goal = _req(base, "POST", "/api/goals", {
        "objective": "runs goal",
        "idempotency_key": "runs-http-1",
        "executor_kind": "deterministic_fixture",
        "orchestration_mode": "single",
    })
    assert status == 201
    status, launched_plan = _req(base, "POST", f"/api/goals/{goal['id']}/plan", {
        "expected_revision": 1,
        "tasks": [{"id": "T001", "title": "step", "instruction": "run"}],
    })
    assert status == 200
    status, approved = _req(base, "POST", f"/api/goals/{goal['id']}/approve", {
        "expected_revision": 1,
    })
    assert status == 200

    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    status, window = _synthetic_window(server, {
        "policy_id": "runs-window-1", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=1)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"], "capabilities": ["execute_task"],
        "max_concurrent_tasks": 1, "max_tasks": 5, "max_retries": 0,
        "confirmation": "ACTIVATE",
    })
    assert status == 201
    status, launched = _req(base, "POST", f"/api/goals/{goal['id']}/launch", {
        "expected_revision": 1, "window_id": window["id"],
    })
    assert status == 200
    task_id = launched["task_links"][0]["task_id"]

    status, runs = _req(base, "GET", "/api/runs")
    assert status == 200
    assert runs["total"] == 1
    run = runs["runs"][0]
    assert run["task_id"] == task_id
    assert run["goal_id"] == goal["id"]
    assert run["state"] in {"WAITING_FOR_OWNER", "RUNNING"}
    assert run["stage"] in {"PLAN", "EXECUTE", "VERIFY", "PUBLISH", "UNKNOWN"}
    assert run["liveness"] in {"WAITING", "ACTIVE", "UNKNOWN"}
    assert "raw_log" not in json.dumps(run)
    assert "metadata" not in json.dumps(run)

    status, detail = _req(base, "GET", f"/api/runs/{task_id}")
    assert status == 200
    assert detail["task_id"] == task_id
    assert detail["events"][0]["type"] == "DISCOVERED"
    assert detail["events"][0]["category"] == "PLAN"
    assert "raw_log" not in json.dumps(detail)
    assert "metadata" not in json.dumps(detail)

    status, missing = _req(base, "GET", "/api/runs/task-missing")
    assert status == 404


@pytest.mark.parametrize("scenario, reason, refusal", [
    ("receipt", "SINGLE_DISPATCH_RECEIPT_EXISTS", None),
    ("bad_contract", "RESUME_ARTIFACT_CONTRACT_INVALID", "artifact_evidence_invalid"),
    ("bad_without_receipt", "RESUME_ARTIFACT_CONTRACT_INVALID", "artifact_evidence_invalid"),
    ("paused", "QUOTA_RESUME_REQUIRES_READMISSION", "quota_pause_requires_readmission"),
    ("resuming", "QUOTA_RESUME_ALREADY_STARTED", "quota_resume_dispatch_ambiguous"),
    ("quota_wait", "QUOTA_RESUME_REQUIRES_READMISSION", "invalid_recovery_classification:quota_wait"),
])
def test_run_detail_recovery_blocker(task_server, monkeypatch, scenario, reason, refusal):
    from unittest.mock import Mock
    from reverse_agent.platform_v1.task_runtime import DeterministicFixtureExecutor

    base, server = task_server
    handler = server.RequestHandlerClass
    store = handler.store
    task = store.create_task(title="Interrupted call", executor_kind="deterministic_fixture",
                             orchestration_mode="single")
    lease = store._acquire_durable_lease(
        task_id=task.id, execution_id=task.execution_id, lease_owner="worker",
        execution_authority_sha="test_authority", planning_sha="test_planning",
    )
    store._accept_checkpoint(lease.run_id, "PRE_PLANNER", "", 1, lease.owner, lease.epoch)
    store.set_state(task.id, "RUNNING")
    if scenario != "bad_without_receipt":
        store._record_external_operation(
            operation_key=f"single-exec-{task.id}",
            idempotency_key=f"single-exec-{task.id}-{task.execution_id}",
            request_digest="other-digest", run_id=lease.run_id, task_id=task.id,
            owner=lease.owner, epoch=lease.epoch,
        )
    store._reconcile_expired_runs(now_ms=lease.expiry_ms + 1, max_age_ms=1000)
    assert store.get_task(task.id).status == "INTERRUPTED"
    if scenario.startswith("bad_"):
        store._conn.execute(
            "INSERT INTO task_evidence (id, task_id, category, label, value, status, detail, raw_json_digest) "
            "VALUES ('malformed', ?, 'ArtifactContract', 'approved_goal_artifact', "
            "'bad', 'APPROVED', 'not-json', 'bad')", (task.id,),
        )
    elif scenario == "quota_wait":
        store._conn.execute("UPDATE durable_runs SET recovery_classification='quota_wait' WHERE run_id=?",
                            (lease.run_id,))
    elif scenario in {"paused", "resuming"}:
        store._conn.execute("INSERT INTO quota_partial_checkpoints VALUES (?, ?, ?, ?, '{}')",
                            ("fixture", lease.run_id, lease.epoch, scenario.upper()))
    store._conn.commit()

    executor = Mock(spec=["execute", "execute_role_prepared"])
    create = Mock(return_value=executor)
    monkeypatch.setattr(handler.router, "create_executor", create)
    monkeypatch.setattr(DeterministicFixtureExecutor, "execute", executor.execute)
    before = store._conn.total_changes
    store._conn.execute("PRAGMA query_only=ON")
    try:
        code, detail = _req(base, "GET", f"/api/runs/{task.id}")
        assert code == 200 and detail["task_id"] == task.id and detail["status"] == "INTERRUPTED"
        assert store._conn.total_changes == before
        assert detail["controls"]["resume"] == {
            "action": "RESUME", "scope": "DURABLE_RECOVERY",
            "availability": "UNAVAILABLE", "reason_code": reason,
        }
    finally:
        store._conn.execute("PRAGMA query_only=OFF")

    code, body = _req(base, "POST", f"/api/tasks/{task.id}/resume", {})
    create.assert_not_called()
    executor.execute.assert_not_called()
    executor.execute_role_prepared.assert_not_called()
    final = store.get_task(task.id)
    if refusal:
        assert code == 409 and refusal in body["error"], (code, body)
        assert final.status == "INTERRUPTED"
    else:
        assert code == 200 and final.status == "FAILED", (code, body)
        assert final.failure_classification == "ambiguous_external_operation"


@pytest.mark.parametrize("case", ["held", "different_binding", "refreshed", "catalog_changed",
                                  "unreadable", "cancelled", "other_reason"])
def test_queued_quota_hold_has_one_read_only_explanation_before_dispatch(task_server, case, monkeypatch):
    import time
    from test_quota_reservation import quota_evidence, quota_need
    from test_unattended_coordinator import _budget_window
    from reverse_agent.platform_v1.run_store import TaskStoreError

    base, server = task_server
    store = server.RequestHandlerClass.store
    control = server.RequestHandlerClass.control_store
    window = _budget_window(_legacy_fixture_autonomy(store), policy_id="quota-view", max_tokens=0, reservation=0)
    task = store.create_task(title="Wait before first claim", executor_kind="opencode", binding_ref="chosen")
    control.prepare_quota_admission(task_id=task.id, binding_ref="chosen", account_ref="a",
                                    evidence=quota_evidence(used=99, now=time.time()), need=quota_need())
    with pytest.raises(TaskStoreError, match="QUOTA_WAIT"):
        control.claim_task(window_id=window.id, task_id=task.id, owner="test", lease_ms=60000)
    verdict = control.quota_hold(task.id)
    assert verdict["reason"] == "quota_capacity"
    verdict["internal_note"] = "do-not-publish-this-quota-detail"
    if case == "different_binding":
        store._conn.execute("UPDATE tasks SET binding_ref='new-model' WHERE id=?", (task.id,))
    elif case == "cancelled":
        store.cancel_queued_task(task.id)
    elif case == "catalog_changed":
        monkeypatch.setattr(control, "_catalog_hold_current", lambda *args: False)
    elif case == "other_reason":
        verdict["reason"] = "pool_rpm_limit"
    store._conn.execute("UPDATE platform_quota_admissions SET verdict_json=? WHERE task_id=?",
                        ("[]" if case == "unreadable" else json.dumps(verdict), task.id))
    if case == "refreshed":
        control.prepare_quota_admission(task_id=task.id, binding_ref="chosen", account_ref="a",
                                        evidence=quota_evidence(used=1, now=time.time()), need=quota_need())
        assert control.quota_hold(task.id) is None
    before = store._conn.total_changes
    replies = []
    for path in ("/api/tasks", "/api/tasks/" + task.id, "/api/runs", "/api/runs/" + task.id):
        status, body = _req(base, "GET", path)
        assert status == 200 and "do-not-publish-this-quota-detail" not in json.dumps(body)
        replies.append(body)
    expected = "CANCELLED" if case == "cancelled" else "QUEUED"
    for row in (replies[0]["tasks"][0], replies[1], replies[2]["runs"][0], replies[3]):
        assert row["status"] == expected
        if "frontend_task" in row:
            assert (row["frontend_task"]["blocker"] == "dispatch_quota_wait") == (case == "held")
            assert (row["frontend_task"]["nextAction"] == "Check quota before dispatch") == (case == "held")
        else:
            assert (row.get("dispatch_wait") == "quota_capacity") == (case == "held")
        assert not row.get("failure_classification")
    assert store._conn.total_changes == before
    assert not store._conn.execute("SELECT 1 FROM platform_coordinator_claims").fetchone()
    assert not store._conn.execute("SELECT 1 FROM platform_budget_reservations").fetchone()


@pytest.mark.parametrize(("goal_state", "window_state", "task_state", "reason"), [
    ("BLOCKED", "STOPPED", "QUEUED", "dispatch_goal_blocked"),
    ("RUNNING", "BLOCKED", "QUEUED", "dispatch_window_inactive"),
    ("RUNNING", "EXPIRED", "QUEUED", "dispatch_window_inactive"),
    ("RUNNING", "expired_by_clock", "QUEUED", "dispatch_window_inactive"),
    ("SUPERSEDED", "ACTIVE", "INTERRUPTED", "dispatch_goal_ended"),
    ("SUPERSEDED", "ACTIVE", "QUEUED", "dispatch_goal_ended"),
    ("COMPLETED", "ACTIVE", "QUEUED", "dispatch_goal_ended"),
    ("repair", "ACTIVE", "QUEUED", "quota_capacity"),
    ("new_revision", "ACTIVE", "QUEUED", "dispatch_goal_ended"),
    ("RUNNING", "ACTIVE", "QUEUED", "quota_capacity"),
    ("RUNNING", "ACTIVE", "INTERRUPTED", None),
])
def test_waiting_rows_follow_their_own_goal_revision_and_window(
    task_server, goal_state, window_state, task_state, reason,
):
    from test_run_read_model import _seed_goal_with_task
    from test_unattended_coordinator import _budget_window

    base, server = task_server
    store, control = server.RequestHandlerClass.store, server.RequestHandlerClass.control_store
    window = _budget_window(_legacy_fixture_autonomy(store), policy_id="history", max_tokens=0, reservation=0)
    goal, task = _seed_goal_with_task(control, store, "dispatch")
    conn = store._conn
    if goal_state == "repair":
        conn.execute("UPDATE platform_goal_task_links SET plan_task_id='conflict-repair:fixture' WHERE task_id=?", (task.id,))
        goal_state = "COMPLETED"
    conn.execute("UPDATE tasks SET status=?,executor_kind='opencode',binding_ref='held' WHERE id=?", (task_state, task.id))
    conn.execute("UPDATE platform_goals SET status=?,revision=?,window_id=? WHERE id=?",
                 ("RUNNING" if goal_state == "new_revision" else goal_state,
                  2 if goal_state == "new_revision" else 1, window.id, goal.id))
    if window_state == "expired_by_clock":
        conn.execute("UPDATE platform_autonomous_windows SET expires_at='2020-01-01T00:00:00Z' WHERE id=?", (window.id,))
    else:
        conn.execute("UPDATE platform_autonomous_windows SET status=? WHERE id=?", (window_state, window.id))
    conn.execute("INSERT INTO platform_quota_admissions (task_id,binding_ref,account_ref,evidence_json,need_json,"
                 "small_task,safety_buffer,verdict_json) VALUES (?,'held','a','{}','{}',0,10,?)",
                 (task.id, json.dumps({"decision": "quota_wait", "reason": "quota_capacity"})))
    before = conn.total_changes
    for path in ("/api/tasks", "/api/tasks/" + task.id, "/api/runs", "/api/runs/" + task.id):
        code, body = _req(base, "GET", path)
        assert code == 200
        row = body["tasks"][0] if path == "/api/tasks" else body["runs"][0] if path == "/api/runs" else body
        assert row["status"] == task_state
        if "frontend_task" in row:
            assert row["frontend_task"]["blocker"] == ("dispatch_quota_wait" if reason == "quota_capacity" else reason or "")
        else:
            assert row.get("dispatch_wait") == reason
    assert conn.total_changes == before
    assert store.get_task(task.id).status == task_state
    assert control.quota_hold(task.id)["reason"] == "quota_capacity"


def test_new_read_model_routes_fail_closed_on_unknown_paths(task_server) -> None:
    base, _ = task_server
    status, _ = _req(base, "GET", "/api/inbox/extra/segments")
    assert status == 404
    status, _ = _req(base, "POST", "/api/inbox/x/unknown", {})
    assert status == 404
    status, _ = _req(base, "GET", "/api/roadmap/phase-x")
    assert status == 404


def test_goal_http_list_and_detail_converge_on_task_status(task_server) -> None:
    base, server = task_server
    store = server.RequestHandlerClass.store

    status, goal = _req(base, "POST", "/api/goals", {
        "objective": "HTTP goal convergence",
        "repository": "dddd2024/reverse-agent",
        "idempotency_key": "http-goal-converge-v1",
        "executor_kind": "deterministic_fixture",
        "orchestration_mode": "single",
    })
    assert status == 201
    goal_id = goal["id"]
    _req(base, "POST", f"/api/goals/{goal_id}/plan", {"expected_revision": 1})
    _req(base, "POST", f"/api/goals/{goal_id}/approve", {"expected_revision": 1})

    now = datetime.now(timezone.utc)
    status, window = _synthetic_window(server, {
        "policy_id": "http-converge-window", "policy_revision": 1,
        "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=1)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"], "capabilities": ["execute_task"],
        "max_concurrent_tasks": 1, "max_tasks": 3, "max_retries": 0,
        "confirmation": "ACTIVATE",
    })
    assert status == 201
    status, launched = _req(base, "POST", f"/api/goals/{goal_id}/launch", {
        "expected_revision": 1, "window_id": window["id"],
    })
    assert status == 200 and launched["status"] == "RUNNING"
    assert len(launched["task_links"]) == 1

    for link in launched["task_links"]:
        store.set_state(link["task_id"], "READY_FOR_REVIEW")

    status, listed = _req(base, "GET", "/api/goals")
    assert status == 200
    listed_goal = next(g for g in listed["goals"] if g["id"] == goal_id)
    status, detail = _req(base, "GET", f"/api/goals/{goal_id}")
    assert status == 200

    assert listed_goal["status"] == "COMPLETED"
    assert detail["status"] == "COMPLETED"
    assert listed_goal["status"] == detail["status"]
    assert len(listed_goal["task_links"]) == 1
    assert {link["status"] for link in listed_goal["task_links"]} == {"READY_FOR_REVIEW"}
    assert [link["task_id"] for link in listed_goal["task_links"]] == [
        link["task_id"] for link in detail["task_links"]
    ]
    status, snapshot = _req(base, "GET", f"/api/goals/{goal_id}/snapshot")
    assert status == 200
    assert snapshot["status"] == "COMPLETED"
    assert snapshot["task_links"] == detail["task_links"]
    assert snapshot["quota_fit"] is None


def _launch_http_goal(base, goal_key_suffix, server):
    status, goal = _req(base, "POST", "/api/goals", {
        "objective": "HTTP convergence " + goal_key_suffix,
        "repository": "dddd2024/reverse-agent",
        "idempotency_key": "http-goal-" + goal_key_suffix + "-v1",
        "executor_kind": "deterministic_fixture",
        "orchestration_mode": "single",
    })
    assert status == 201
    goal_id = goal["id"]
    _req(base, "POST", f"/api/goals/{goal_id}/plan", {"expected_revision": 1})
    _req(base, "POST", f"/api/goals/{goal_id}/approve", {"expected_revision": 1})
    now = datetime.now(timezone.utc)
    status, window = _synthetic_window(server, {
        "policy_id": "http-" + goal_key_suffix + "-window", "policy_revision": 1,
        "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=1)).isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"], "capabilities": ["execute_task"],
        "max_concurrent_tasks": 1, "max_tasks": 3, "max_retries": 0,
        "confirmation": "ACTIVATE",
    })
    assert status == 201
    status, launched = _req(base, "POST", f"/api/goals/{goal_id}/launch", {
        "expected_revision": 1, "window_id": window["id"],
    })
    assert status == 200
    return goal_id, launched


def test_goal_http_converges_to_blocked_on_failed_task(task_server) -> None:
    base, server = task_server
    store = server.RequestHandlerClass.store
    goal_id, launched = _launch_http_goal(base, "failed", server)
    links = launched["task_links"]
    store.set_state(links[0]["task_id"], "FAILED")
    status, listed = _req(base, "GET", "/api/goals")
    listed_goal = next(g for g in listed["goals"] if g["id"] == goal_id)
    status, detail = _req(base, "GET", f"/api/goals/{goal_id}")
    assert listed_goal["status"] == "BLOCKED"
    assert detail["status"] == "BLOCKED"
    assert listed_goal["status"] == detail["status"]
    assert any(link["task_id"] == links[0]["task_id"] and link["status"] == "FAILED"
               for link in listed_goal["task_links"])


def test_goal_http_converges_to_blocked_on_blocked_task(task_server) -> None:
    base, server = task_server
    store = server.RequestHandlerClass.store
    goal_id, launched = _launch_http_goal(base, "blocked", server)
    links = launched["task_links"]
    store.set_state(links[0]["task_id"], "BLOCKED")
    status, listed = _req(base, "GET", "/api/goals")
    listed_goal = next(g for g in listed["goals"] if g["id"] == goal_id)
    status, detail = _req(base, "GET", f"/api/goals/{goal_id}")
    assert listed_goal["status"] == "BLOCKED"
    assert detail["status"] == "BLOCKED"
    assert listed_goal["status"] == detail["status"]
    assert any(link["task_id"] == links[0]["task_id"] and link["status"] == "BLOCKED"
               for link in listed_goal["task_links"])


def test_goal_http_converges_to_blocked_on_cancelled_task(task_server) -> None:
    base, server = task_server
    store = server.RequestHandlerClass.store
    goal_id, launched = _launch_http_goal(base, "cancelled", server)
    links = launched["task_links"]
    store.set_state(links[0]["task_id"], "CANCELLED")
    status, listed = _req(base, "GET", "/api/goals")
    listed_goal = next(g for g in listed["goals"] if g["id"] == goal_id)
    status, detail = _req(base, "GET", f"/api/goals/{goal_id}")
    assert listed_goal["status"] == "BLOCKED"
    assert detail["status"] == "BLOCKED"
    assert listed_goal["status"] == detail["status"]
    assert any(link["task_id"] == links[0]["task_id"] and link["status"] == "CANCELLED"
               for link in listed_goal["task_links"])
    assert any(link["task_id"] == links[0]["task_id"] and link["status"] == "CANCELLED"
               for link in detail["task_links"])


def test_goal_http_cancel_endpoint_converges_without_cascade(task_server) -> None:
    base, server = task_server
    goal_id, launched = _launch_http_goal(base, "queue-cancel-convergence", server)
    task_id = launched["task_links"][0]["task_id"]
    store = server.RequestHandlerClass.store
    control = server.RequestHandlerClass.control_store
    other = store.create_task(
        title="same goal remains queued",
        repository="dddd2024/reverse-agent",
        executor_kind="deterministic_fixture",
    )
    control.link_goal_task(
        goal_id,
        goal_revision=1,
        plan_task_id="T999",
        task_id=other.id,
        dependencies=[],
        seq=1,
    )
    assert store.get_task(other.id).status == "QUEUED"
    status, result = _req(base, "POST", f"/api/runs/{task_id}/cancel")
    assert status == 200
    assert result == {"status": "APPLIED"}

    status, goals = _req(base, "GET", "/api/goals")
    assert status == 200
    listed_goal = next(goal for goal in goals["goals"] if goal["id"] == goal_id)
    status, detail = _req(base, "GET", f"/api/goals/{goal_id}")
    assert status == 200
    assert listed_goal["status"] == "BLOCKED"
    assert detail["status"] == "BLOCKED"
    links = {link["task_id"]: link["status"] for link in detail["task_links"]}
    assert links[task_id] == "CANCELLED"
    assert links[other.id] == "QUEUED"
    assert server.RequestHandlerClass.store.get_task(task_id).status == "CANCELLED"
    assert server.RequestHandlerClass.store.get_task(other.id).status == "QUEUED"


@pytest.mark.parametrize("command,lengths,transfer", [
    ("GET", ["2"], None), ("POST", [], None), ("POST", ["2", "2"], None),
    ("POST", [""], None), ("POST", ["2,2"], None), ("POST", ["２"], None),
    ("POST", ["-1"], None), ("POST", ["0"], None), ("POST", ["262145"], None),
    ("POST", ["9999999"], None), ("POST", ["2"], "chunked"),
])
def test_rejected_body_discard_refuses_ambiguous_or_unbounded_reads(command, lengths, transfer):
    from email.message import Message
    from types import SimpleNamespace
    from reverse_agent.platform_v1.task_service import _TaskHandler
    headers = Message()
    for length in lengths:
        headers.add_header("Content-Length", length)
    if transfer is not None:
        headers.add_header("Transfer-Encoding", transfer)

    def forbidden(*args, **kwargs):
        pytest.fail("invalid framing must not touch socket timeout, body or JSON")

    request = SimpleNamespace(command=command, headers=headers,
        connection=SimpleNamespace(gettimeout=forbidden, settimeout=forbidden),
        rfile=SimpleNamespace(read=forbidden, read1=forbidden), _read_json=forbidden)
    _TaskHandler._discard_bounded_request_body(request)


@pytest.mark.parametrize("length,times_out", [(2, False), (262144, False), (2, True)])
def test_rejected_body_discard_bounds_raw_read_and_restores_timeout(length, times_out):
    from email.message import Message
    from types import SimpleNamespace
    from reverse_agent.platform_v1.task_service import _TaskHandler
    headers = Message()
    headers.add_header("Content-Length", str(length))
    timeouts, reads = [], []

    def raw_read(size):
        reads.append(size)
        if times_out:
            raise TimeoutError("bounded body read")
        return b"\xff" * size

    def forbidden(*args, **kwargs):
        pytest.fail("rejected raw bytes must not be parsed")

    request = SimpleNamespace(command="POST", headers=headers,
        connection=SimpleNamespace(gettimeout=lambda: 7, settimeout=timeouts.append),
        rfile=SimpleNamespace(read1=raw_read), _read_json=forbidden)
    _TaskHandler._discard_bounded_request_body(request)
    assert reads and all(0 < size <= 64 * 1024 for size in reads)
    assert sum(reads) == length
    assert len(timeouts) == len(reads) + 1 and timeouts[-1] == 7
    assert all(0 < timeout <= 0.25 for timeout in timeouts[:-1])


def test_rejected_body_discard_has_total_deadline_during_continued_progress(monkeypatch):
    from email.message import Message
    from types import SimpleNamespace
    from reverse_agent.platform_v1 import task_service as module
    headers = Message()
    headers.add_header("Content-Length", "8")
    clock, reads, timeouts = [0.0], [], []

    def raw_read(size):
        reads.append(size)
        clock[0] += 0.1
        return b"x"

    # A clock/reader double verifies total-deadline logic without relying on
    # scheduler timing or launching a network workload.
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    request = SimpleNamespace(command="POST", headers=headers,
        connection=SimpleNamespace(gettimeout=lambda: None, settimeout=timeouts.append),
        rfile=SimpleNamespace(read1=raw_read))
    module._TaskHandler._discard_bounded_request_body(request)
    assert reads == [8, 7, 6]
    assert timeouts[:-1] == pytest.approx([0.25, 0.15, 0.05])
    assert timeouts[-1] is None


def _synthetic_window(server, payload):
    """In-process fixture setup only; never evidence of human authorization."""
    from reverse_agent.platform_v1.autonomy import window_to_dict
    return 201, window_to_dict(server.RequestHandlerClass.autonomy_service.activate(payload))


def test_surplus_polls_of_a_list_are_refused_instead_of_queueing(task_server, monkeypatch):
    """Slow list answers must not pile up request threads (run host, 2026-11-11)."""
    from reverse_agent.platform_v1 import task_service

    base_url, server = task_server
    handler = server.RequestHandlerClass
    entered, release = threading.Semaphore(0), threading.Event()
    original = handler._list_tasks_response

    def slow(self):
        entered.release()
        release.wait(10)
        return original(self)

    monkeypatch.setattr(handler, "_list_tasks_response", slow)
    results = []
    workers = [threading.Thread(target=lambda: results.append(_req(base_url, "GET", "/api/tasks")[0]))
               for _ in range(task_service._POLLED_IN_FLIGHT)]
    for worker in workers:
        worker.start()
    for _ in workers:
        assert entered.acquire(timeout=10)
    try:
        status, body = _req(base_url, "GET", "/api/tasks")
        assert status == 503
        assert body["error"] == "busy"
        assert body["retry"] is True
        assert body["error_class"] == "busy"
        assert body["retryable"] is True
        # Other endpoints and unpolled paths are unaffected.
        assert _req(base_url, "GET", "/api/health")[0] == 200
        assert _req(base_url, "GET", "/api/goals")[0] == 200
    finally:
        release.set()
        for worker in workers:
            worker.join(timeout=10)
    assert results == [200] * task_service._POLLED_IN_FLIGHT
    assert _req(base_url, "GET", "/api/tasks")[0] == 200


def _req_full(base_url: str, method: str, path: str, body=None, origin=None):
    """Like _req but also returns response headers for correlation checks."""
    host, port = base_url.replace("http://", "").split(":", 1)
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    headers = {
        "Accept": "application/json",
        "Origin": origin or "http://localhost:5173",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    conn.request(method, path, body=body, headers=client_headers(headers))
    resp = conn.getresponse()
    data = resp.read()
    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
    return resp.status, json.loads(data.decode()) if data else None, resp_headers


def test_goal_detail_response_carries_request_correlation_headers(task_server):
    """#1555: every JSON response carries a request id and elapsed time."""
    base, _ = task_server
    _, _, headers = _req_full(base, "GET", "/api/health")
    assert "x-nerelan-request-id" in headers
    assert len(headers["x-nerelan-request-id"]) >= 8
    assert "x-nerelan-elapsed-ms" in headers
    elapsed = int(headers["x-nerelan-elapsed-ms"])
    assert elapsed >= 0
    assert headers["access-control-expose-headers"] == "X-Nerelan-Request-Id, X-Nerelan-Elapsed-Ms"


def test_slow_goal_read_reports_request_timing_while_health_stays_available(task_server, monkeypatch, record_property):
    import time

    base, server = task_server
    handler = server.RequestHandlerClass
    assert handler.goal_service is not None
    started = threading.Event()
    release = threading.Event()

    def slow_detail(goal_id):
        started.set()
        assert release.wait(2)
        return {"id": goal_id}

    monkeypatch.setattr(handler.goal_service, "detail", slow_detail)
    observed = []
    worker = threading.Thread(target=lambda: observed.append(_req_full(base, "GET", "/api/goals/slow")))
    worker.start()
    try:
        assert started.wait(2)
        health_started = time.monotonic()
        status, _, health_headers = _req_full(base, "GET", "/api/health")
        record_property("health_elapsed_ms", round((time.monotonic() - health_started) * 1000, 3))
        assert status == 200
        time.sleep(0.05)  # isolated service latency, not a claim about the live host
    finally:
        release.set()
        worker.join(timeout=3)
    assert not worker.is_alive()
    status, body, headers = observed[0]
    assert status == 200 and body["id"] == "slow"
    assert int(headers["x-nerelan-elapsed-ms"]) >= 50
    record_property("goal_server_elapsed_ms", int(headers["x-nerelan-elapsed-ms"]))
    assert headers["x-nerelan-request-id"] != health_headers["x-nerelan-request-id"]


def test_request_id_is_unique_per_request(task_server):
    """#1555: two sequential requests get different correlation ids."""
    base, _ = task_server
    _, _, h1 = _req_full(base, "GET", "/api/health")
    _, _, h2 = _req_full(base, "GET", "/api/health")
    assert h1["x-nerelan-request-id"] != h2["x-nerelan-request-id"]


def test_failed_goal_read_recovers_without_restarting_healthy_host(task_server, monkeypatch):
    base, server = task_server
    service = server.RequestHandlerClass.goal_service
    attempts = []

    def flaky_detail(goal_id):
        attempts.append(goal_id)
        if len(attempts) == 1:
            raise RuntimeError("synthetic private payload must not escape")
        return {"id": goal_id}

    monkeypatch.setattr(service, "detail", flaky_detail)
    status, failure, first = _req_full(base, "GET", "/api/goals/recover")
    assert status == 500
    assert failure["error_class"] == "server_error"
    assert failure["retryable"] is True
    assert "private payload" not in json.dumps(failure)
    assert _req(base, "GET", "/api/health") == (200, {"ready": True})
    status, recovered, second = _req_full(base, "GET", "/api/goals/recover")
    assert status == 200 and recovered == {"id": "recover"}
    assert first["x-nerelan-request-id"] != second["x-nerelan-request-id"]
    assert int(first["x-nerelan-elapsed-ms"]) >= 0
    assert int(second["x-nerelan-elapsed-ms"]) >= 0


def test_public_health_remains_only_a_readiness_boolean(task_server):
    """Instance metadata stays behind the authenticated status route."""
    base, server = task_server
    status, body, _ = _req_full(base, "GET", "/api/health")
    assert status == 200
    assert body == {"ready": True}


def test_503_busy_error_class_distinguishes_overload_from_host_down(task_server, monkeypatch):
    """#1555: a 503 busy must say error_class=busy, not a generic server-down."""
    from reverse_agent.platform_v1 import task_service
    base, server = task_server
    handler = server.RequestHandlerClass
    entered, release = threading.Semaphore(0), threading.Event()
    original = handler._list_tasks_response

    def slow(self):
        entered.release()
        release.wait(10)
        return original(self)

    monkeypatch.setattr(handler, "_list_tasks_response", slow)
    workers = [threading.Thread(target=lambda: _req(base, "GET", "/api/tasks"))
               for _ in range(task_service._POLLED_IN_FLIGHT)]
    for w in workers:
        w.start()
    for _ in workers:
        assert entered.acquire(timeout=10)
    try:
        status, body = _req(base, "GET", "/api/tasks")
        assert status == 503
        assert body["error"] == "busy"
        assert body["error_class"] == "busy"
        assert body["retryable"] is True
        # The host is still alive: health returns 200.
        assert _req(base, "GET", "/api/health")[0] == 200
    finally:
        release.set()
        for w in workers:
            w.join(timeout=10)


def test_404_error_class_is_not_found_and_not_retryable(task_server):
    """#1555: a missing goal is not_found, not 'cannot reach service'."""
    base, _ = task_server
    status, body = _req(base, "GET", "/api/goals/nonexistent-goal-id")
    assert status == 404
    assert body["error"] == "goal not found"
    assert body["error_class"] == "not_found"
    assert body["retryable"] is False


def test_401_error_class_is_auth_and_not_retryable(task_server):
    """#1555: a missing client credential is auth failure, not service-down."""
    base, _ = task_server
    # Send a request without the X-Nerelan-Client-Capability header.
    host, port = base.replace("http://", "").split(":", 1)
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    conn.request("GET", "/api/tasks", headers={"Accept": "application/json",
                                               "Origin": "http://localhost:5173"})
    resp = conn.getresponse()
    body = json.loads(resp.read())
    conn.close()
    assert resp.status == 401
    assert body["code"] == "local_client_session_required"
    assert body["error_class"] == "auth"
    assert body["retryable"] is False


def test_500_error_class_is_server_error_and_retryable(task_server, monkeypatch):
    """#1555: an internal failure is server_error (retryable), not service-down."""
    base, server = task_server
    handler = server.RequestHandlerClass

    def boom(*args, **kwargs):
        raise RuntimeError("synthetic internal failure")

    monkeypatch.setattr(handler, "_list_tasks_response", boom)
    status, body = _req(base, "GET", "/api/tasks")
    assert status == 500
    assert body["error"] == "internal task service error"
    assert body["error_class"] == "server_error"
    assert body["retryable"] is True


def test_goal_detail_endpoint_is_polled_to_prevent_storms(task_server, monkeypatch):
    """#1555: concurrent goal-detail reads are bounded so poll storms cannot pile up."""
    from reverse_agent.platform_v1 import task_service
    base, server = task_server
    handler = server.RequestHandlerClass
    control = handler.control_store
    goal = control.create_goal(title="Polled detail", objective="test", repository="owner/repo",
                               idempotency_key="polled-detail-goal")
    entered, release = threading.Semaphore(0), threading.Event()
    original = handler.goal_service.detail

    def slow_detail(goal_id):
        entered.release()
        release.wait(10)
        return original(goal_id)

    monkeypatch.setattr(handler.goal_service, "detail", slow_detail)
    workers = [threading.Thread(target=lambda: _req(base, "GET", f"/api/goals/{goal.id}"))
               for _ in range(task_service._POLLED_IN_FLIGHT)]
    for w in workers:
        w.start()
    for _ in workers:
        assert entered.acquire(timeout=10)
    try:
        status, body = _req(base, "GET", f"/api/goals/{goal.id}")
        assert status == 503
        assert body["error_class"] == "busy"
        assert body["retryable"] is True
        # The health endpoint is unaffected: the host is still alive.
        assert _req(base, "GET", "/api/health")[0] == 200
    finally:
        release.set()
        for w in workers:
            w.join(timeout=10)


def test_goal_detail_response_includes_generated_at_for_stale_detection(task_server):
    """#1555: goal responses include generated_at so the frontend can mark stale content."""
    base, server = task_server
    control = server.RequestHandlerClass.control_store
    goal = control.create_goal(title="Generated at", objective="test", repository="owner/repo",
                               idempotency_key="generated-at-goal")
    status, body = _req(base, "GET", f"/api/goals/{goal.id}")
    assert status == 200
    assert "generated_at" in body
    assert body["generated_at"].endswith("Z")


def test_forbidden_response_carries_error_class(task_server):
    """#1555: a cross-origin rejection is forbidden, not a generic failure."""
    base, _ = task_server
    host, port = base.replace("http://", "").split(":", 1)
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    conn.request("GET", "/api/tasks", headers={"Accept": "application/json",
                                               "Origin": "https://external.example"})
    resp = conn.getresponse()
    body = json.loads(resp.read())
    conn.close()
    assert resp.status == 403
    assert body["error_class"] == "forbidden"
    assert body["retryable"] is False


def test_an_in_memory_store_never_puts_task_workspaces_in_the_working_directory(tmp_path, monkeypatch):
    import os
    from reverse_agent.platform_v1.run_store import memory_task_workspace_root
    from reverse_agent.platform_v1.task_execution import _resolve_workspace_root

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("REVERSE_AGENT_TASK_WORKSPACE_ROOT", raising=False)
    store = TaskStore(":memory:")
    for root in (memory_task_workspace_root(":memory:"), memory_task_workspace_root(""),
                 _resolve_workspace_root(store)):
        assert root and not os.path.abspath(root).startswith(str(tmp_path)), root
    assert not (tmp_path / "task_workspaces").exists()


def test_a_file_backed_store_keeps_its_existing_workspace_location(tmp_path, monkeypatch):
    import os
    from reverse_agent.platform_v1.run_store import memory_task_workspace_root
    from reverse_agent.platform_v1.task_execution import _resolve_workspace_root

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("REVERSE_AGENT_TASK_WORKSPACE_ROOT", raising=False)
    (tmp_path / "db").mkdir()
    relative = os.path.join("db", "..", "db", "tasks.sqlite3")
    assert memory_task_workspace_root(relative) is None
    store = TaskStore(relative)
    # The resolver keeps its prior un-normalized dirname join for a file-backed store.
    assert _resolve_workspace_root(store) == os.path.join(os.path.dirname(relative), "task_workspaces")


@pytest.mark.parametrize("classification,detail,blocker", [
    ("blocked", "worktree_preparation_failed:claude_code_managed_login_unavailable", "assistant_login_required"),
    ("MODEL_UNAVAILABLE", "model_not_supported", "assistant_model_rejected"),
    ("codex_turn_failed", 'Terminal: {"error":{"type":"invalid_request_error","code":"model_not_supported"}}',
     "assistant_model_rejected"),
    ("auth_provider_route_failure", "API Error: 401", "auth_provider_route_failure"),
])
def test_task_summary_offers_an_assistant_change_instead_of_provider_diagnostics(classification, detail, blocker):
    from reverse_agent.platform_v1.task_service import _map_task_to_frontend
    view = _map_task_to_frontend({"status": "FAILED", "failure_classification": classification, "failure_detail": detail})
    assert (view["blocker"], view["nextAction"]) == (blocker, "Check assistant")


def test_every_followup_response_keeps_the_selected_local_source(task_server, monkeypatch):
    from reverse_agent.platform_v1 import local_drafts

    base, server = task_server
    task = server.RequestHandlerClass.store.create_task(title="Saved earlier", repository="local/wording")
    selected = {"source_task_id": task.id, "base_sha": "f" * 40, "draft_tree": ""}
    monkeypatch.setattr(local_drafts, "local_source", lambda *_: dict(selected))
    status, created = _req(base, "POST", "/api/goals", {
        "objective": "Search the saved report", "repository": task.repository, "executor_kind": "codex",
        "orchestration_mode": "single", "binding_ref": "desktop", "continue_from": task.id,
        "idempotency_key": "local-start-snapshot",
    })
    assert status == 201 and created["local_source"] == selected
    url = "/api/goals/" + created["id"]
    for action, data in [("plan", {}), ("amend", {"objective": "Search the saved report by keyword"}),
                         ("plan", {}), ("approve", {})]:
        status, updated = _req(base, "POST", url + "/" + action, {"expected_revision": created["revision"], **data})
        assert status == 200, updated
        assert updated["local_source"] == selected
        created = updated


def test_active_desktop_stop_rejects_fields_and_cannot_cancel_queued_work(task_server):
    base, server = task_server
    task = server.RequestHandlerClass.store.create_task(title="Not active")
    route = f"/api/tasks/{task.id}/stop-local"
    assert _req(base, "POST", route, {"task_id": task.id})[0] == 400
    assert _req(base, "POST", route + "?force=1", {})[0] == 400
    status, reply = _req(base, "POST", route, {})
    assert status in {400, 409} and reply["error"] == "desktop_stop_unavailable"
    assert server.RequestHandlerClass.store.get_task(task.id).status == "QUEUED"


def test_project_versions_accepts_only_one_registered_local_identity(task_server, tmp_path, monkeypatch):
    from reverse_agent.platform_v1.repository_workspace import register_project_workspace
    from test_task_diff import git
    base, _ = task_server
    registry = tmp_path / "project_workspaces.json"
    root = tmp_path / "example"
    root.mkdir()
    git(root, "init", "-b", "main")
    register_project_workspace(registry, repository="local/example", repo_dir=root, mode="local")
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(registry))
    route = "/api/projects/versions"
    for query in ("", "?repository=", "?repository=local%2Fexample&path=anything",
                  "?repository=local%2Fexample&repository=other%2Fexample"):
        assert _req(base, "GET", route + query)[0] == 400
    assert _req(base, "GET", route + "?repository=other%2Fexample")[0] == 409
    code, view = _req(base, "GET", route + "?repository=local%2Fexample")
    assert code == 200
    assert view == {"repository": "local/example", "current": None, "older": [],
                    "original": None, "unfinished": [], "unavailable": 0}


def test_goal_first_paint_snapshot_bypasses_saturated_routing_forecasts(task_server, monkeypatch, record_property):
    """#1518: even all detail slots waiting on a forecast cannot block Home."""
    from concurrent.futures import ThreadPoolExecutor
    from reverse_agent.platform_v1 import task_service

    base, server = task_server
    handler = server.RequestHandlerClass
    goals = handler.goal_service
    goal = goals.create({"objective": "First paint", "idempotency_key": "first-paint-snapshot",
                         "repository": "owner/repo", "executor_kind": "deterministic_fixture", "orchestration_mode": "single"})
    goals.plan(goal.id, expected_revision=goal.revision)
    before = goals.timeline_snapshot(goal.id)
    entered, release = threading.Semaphore(0), threading.Event()
    calls = []

    def slow_forecast(record, tasks):
        calls.append(record.id)
        assert not handler.store._lock._is_owned()
        entered.release()
        assert release.wait(10)
        return {"status": "UNKNOWN", "uncertain": True}

    monkeypatch.setattr(goals, "quota_forecaster", slow_forecast)
    path = f"/api/goals/{goal.id}"
    with ThreadPoolExecutor(max_workers=4) as workers:
        pending = [workers.submit(_req, base, "GET", path)
                   for _ in range(task_service._POLLED_IN_FLIGHT)]
        try:
            for _ in pending:
                assert entered.acquire(timeout=5)
            status, busy = _req(base, "GET", path)
            assert status == 503 and busy["error_class"] == "busy"
            status, snapshot, headers = _req_full(base, "GET", path + "/snapshot")
            assert status == 200, snapshot
            assert snapshot["quota_fit"] is None
            assert snapshot["generated_at"].endswith("Z")
            assert {k: v for k, v in snapshot.items() if k != "generated_at"} == {
                k: v for k, v in before.items() if k != "generated_at"
            }
            assert calls == [goal.id] * task_service._POLLED_IN_FLIGHT
            assert not any(future.done() for future in pending)
            record_property("snapshot_server_elapsed_ms", int(headers["x-nerelan-elapsed-ms"]))
        finally:
            release.set()
        for future in pending:
            status, detail = future.result(timeout=5)
            assert status == 200
            assert detail["quota_fit"] == {"status": "UNKNOWN", "uncertain": True}
    assert _req(base, "GET", path)[1]["quota_fit"]["status"] == "UNKNOWN"


def test_goal_snapshot_polls_have_an_independent_bound(task_server, monkeypatch):
    """A new polled route must not create an unlimited queue at the store lock."""
    from concurrent.futures import ThreadPoolExecutor
    from reverse_agent.platform_v1 import task_service

    base, server = task_server
    goals = server.RequestHandlerClass.goal_service
    goal = goals.create({"objective": "Bound snapshot", "idempotency_key": "bounded-snapshot",
                         "repository": "owner/repo", "executor_kind": "deterministic_fixture", "orchestration_mode": "single"})
    entered, release = threading.Semaphore(0), threading.Event()
    original = goals.timeline_snapshot

    def slow_snapshot(goal_id):
        entered.release()
        assert release.wait(10)
        return original(goal_id)

    monkeypatch.setattr(goals, "timeline_snapshot", slow_snapshot)
    path = f"/api/goals/{goal.id}"
    with ThreadPoolExecutor(max_workers=4) as workers:
        pending = [workers.submit(_req, base, "GET", path + "/snapshot")
                   for _ in range(task_service._POLLED_IN_FLIGHT)]
        try:
            for _ in pending:
                assert entered.acquire(timeout=5)
            for suffix in ("/snapshot", "/snapshot/?v=1", "//snapshot", "/%73napshot"):
                status, busy = _req(base, "GET", path + suffix)
                assert status == 503 and busy["error_class"] == "busy" and busy["retryable"]
            assert _req(base, "GET", path)[0] == 200
        finally:
            release.set()
        assert all(future.result(timeout=5)[0] == 200 for future in pending)
    assert _req(base, "GET", path + "/snapshot")[0] == 200


def test_goal_snapshot_preserves_private_read_and_missing_goal_errors(task_server):
    base, server = task_server
    goal = server.RequestHandlerClass.control_store.create_goal(
        title="Private snapshot", objective="read", repository="owner/repo", idempotency_key="private-snapshot")
    path = f"/api/goals/{goal.id}/snapshot"
    status, body = _private_wrapper_request(server, path=path, origin="http://localhost:5173")
    assert status == 401 and body["error_class"] == "auth" and not body["retryable"]
    status, body = _req(base, "GET", path, origin="https://external.example")
    assert status == 403 and body["error_class"] == "forbidden"
    status, body = _req(base, "GET", "/api/goals/nonexistent/snapshot")
    assert status == 404 and body["error"] == "goal not found" and not body["retryable"]
    status, body = _req(base, "GET", path)
    assert status == 200 and body["id"] == goal.id and body["quota_fit"] is None


@pytest.mark.parametrize("fenced", [False, True])
def test_executor_callback_event_codes_roundtrip_without_inventing_completion(task_server, fenced):
    """The real callback writers, SQLite and both task reads agree on the code."""
    from reverse_agent.platform_v1.durable_execution_support import _DurableFencedCallback
    from reverse_agent.platform_v1.task_execution import TaskExecutionService

    base, server = task_server
    store = server.RequestHandlerClass.store
    task = store.create_task(title="callback contract", executor_kind="opencode")
    store.set_state(task.id, "RUNNING")
    if fenced:
        lease = store._acquire_durable_lease(
            task_id=task.id, execution_id=task.execution_id, lease_owner="event-contract",
        )
        store.transition_to(task.id, "RUNNING")
        callback = _DurableFencedCallback(store, lease.run_id, task.id, lease.owner, lease.epoch)
    else:
        callback = TaskExecutionService(store=store, router=ExecutorRouter())._store_event_callback

    cases = [
        ({}, "UNKNOWN", None),
        ({"type": None}, "UNKNOWN", None),
        ({"type": ["EXECUTOR_FINISHED"]}, "UNKNOWN", None),
        ({"type": ""}, "UNKNOWN", None),
        ({"type": " EXECUTOR_FINISHED "}, "UNKNOWN", " EXECUTOR_FINISHED "),
        ({"type": "NEXT_EXECUTOR_EVENT"}, "UNKNOWN", "NEXT_EXECUTOR_EVENT"),
        ({"type": "X" * 500}, "UNKNOWN", "X" * 127 + "…"),
        ({"type": "UNKNOWN"}, "UNKNOWN", None),
        ({"type": "MODEL_UNAVAILABLE"}, "MODEL_UNAVAILABLE", None),
        ({"type": "EXECUTOR_FINISHED"}, "EXECUTOR_FINISHED", None),
        ({"type": "EXECUTOR_COMPLETED"}, "EXECUTOR_COMPLETED", None),
    ]
    for i, (fields, _, _) in enumerate(cases):
        callback(task.id, {
            **fields, "title": f"callback-{i}", "description": "Synthetic observation",
            "metadata": {"_nerelan_reported_event_type": "SPOOFED", "keep": "metadata"},
        })
    if fenced:
        stale = _DurableFencedCallback(store, lease.run_id, task.id, lease.owner, lease.epoch + 1)
        stale(task.id, {"title": "stale callback"})

    rows = store.get_events(task.id)[1:]  # initial DISCOVERED is not a callback
    assert [row.type for row in rows] == [code for _, code, _ in cases]
    assert [row.metadata.get("_nerelan_reported_event_type") for row in rows] == [
        source for _, _, source in cases
    ]
    assert all(row.metadata["keep"] == "metadata" for row in rows)
    assert store.get_task(task.id).status == "RUNNING"
    assert not store.get_task(task.id).evidence_refs

    status, detail = _req(base, "GET", f"/api/tasks/{task.id}")
    assert status == 200 and detail["status"] == "RUNNING"
    status, history = _req(base, "GET", f"/api/tasks/{task.id}/events")
    assert status == 200
    for projected in (detail["events"][1:], detail["frontend_task"]["activity"][1:], history["events"][1:]):
        assert [(row["type"], row.get("sourceType")) for row in projected] == [
            (code, source) for _, code, source in cases
        ]
        assert all(row["description"] == "Synthetic observation" for row in projected)

    status, run = _req(base, "GET", f"/api/runs/{task.id}")
    assert status == 200 and run["status"] == "RUNNING"
    assert [(event["type"], event["category"], event["status"]) for event in run["events"][1:]] == [
        (code, "DIAGNOSTIC", "UNKNOWN") if code == "UNKNOWN" else
        (code, "BLOCKED", "BLOCKED") if code == "MODEL_UNAVAILABLE" else
        (code, "AGENT_COMPLETED", "COMPLETED") for _, code, _ in cases
    ]


def test_task_event_serializers_preserve_old_codes_and_missing_type_is_neutral(task_server, monkeypatch):
    """A compatibility transport can omit type; explicit historical types remain verbatim."""
    from dataclasses import replace

    base, server = task_server
    store = server.RequestHandlerClass.store
    task = store.create_task(title="transport contract")
    stored = store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="Real historical finish")
    lease = store._acquire_durable_lease(
        task_id=task.id, execution_id=task.execution_id, lease_owner="historical-transport",
    )
    future = store._fenced_add_event(
        lease.run_id, task.id, event_type="HISTORICAL_EXTENSION", title="Prior extension event",
        owner=lease.owner, epoch=lease.epoch,
    )
    real_get_task = store.get_task

    def get_task_with_legacy_transport(task_id, **kwargs):
        snapshot = real_get_task(task_id, **kwargs)
        if task_id != task.id or kwargs.get("event_limit") == 0:
            return snapshot
        missing = dict(snapshot.events[0])
        missing.pop("type")
        missing["id"] = "legacy-missing"
        missing["metadata"] = '{"_nerelan_reported_event_type":"SPOOFED"}'
        malformed = {**missing, "id": "legacy-malformed", "type": ["EXECUTOR_FINISHED"]}
        return replace(snapshot, events=(*snapshot.events, missing, malformed))

    monkeypatch.setattr(store, "get_task", get_task_with_legacy_transport)
    status, detail = _req(base, "GET", f"/api/tasks/{task.id}")
    assert status == 200
    status, history = _req(base, "GET", f"/api/tasks/{task.id}/events")
    assert status == 200
    for projected in (detail["events"], detail["frontend_task"]["activity"], history["events"]):
        by_id = {row["id"]: row["type"] for row in projected}
        assert by_id[stored.id] == "EXECUTOR_FINISHED"
        assert by_id[future.id] == "HISTORICAL_EXTENSION"
        assert by_id["legacy-missing"] == by_id["legacy-malformed"] == "UNKNOWN"
        assert not any(row.get("sourceType") for row in projected if row["id"].startswith("legacy-"))

    status, run = _req(base, "GET", f"/api/runs/{task.id}")
    assert status == 200
    by_id = {row["id"]: row for row in run["events"]}
    for unknown in ("legacy-missing", "legacy-malformed", future.id):
        row = by_id[unknown]
        assert (row["type"], row["category"], row["status"]) == ("UNKNOWN", "DIAGNOSTIC", "UNKNOWN")
    assert by_id[stored.id]["type"] == "EXECUTOR_FINISHED"
    assert [event.type for event in store.get_events(task.id)] == [
        "DISCOVERED", "EXECUTOR_FINISHED", "HISTORICAL_EXTENSION",
    ]



@pytest.mark.parametrize("fenced", [False, True])
@pytest.mark.parametrize(
    "fields,source",
    [({}, None), ({"type": "UNKNOWN"}, None), ({"type": "FUTURE_CALLBACK_CODE"}, "FUTURE_CALLBACK_CODE")],
    ids=["missing", "unknown", "extension"],
)
@pytest.mark.parametrize(
    "malformed",
    ["bad", ["bad"], [["_nerelan_reported_event_type", "SPOOFED"], ["fake", "metadata"]]],
    ids=["string", "list", "pair-list"],
)
def test_invalid_callback_metadata_never_corrupts_or_drops_event_history(task_server, fenced, fields, source, malformed):
    """Invalid callback metadata is a diagnostic observation, never a non-object SQLite row."""
    from reverse_agent.platform_v1.durable_execution_support import _DurableFencedCallback
    from reverse_agent.platform_v1.task_execution import TaskExecutionService

    base, server = task_server
    store = server.RequestHandlerClass.store
    task = store.create_task(title="malformed callback metadata", executor_kind="opencode")
    store.set_state(task.id, "RUNNING")
    if fenced:
        lease = store._acquire_durable_lease(
            task_id=task.id, execution_id=task.execution_id, lease_owner="metadata-contract",
        )
        store.transition_to(task.id, "RUNNING")
        callback = _DurableFencedCallback(store, lease.run_id, task.id, lease.owner, lease.epoch)
    else:
        callback = TaskExecutionService(store=store, router=ExecutorRouter())._store_event_callback

    callback(task.id, {"type": "EXECUTOR_FINISHED", "title": "Actual explicit terminal event",
                       "metadata": {"keep": "terminal"}})
    callback(task.id, {**fields, "title": "Malformed diagnostic", "metadata": malformed})
    callback(task.id, {"type": "MODEL_UNAVAILABLE", "title": "Actual model unavailability",
                       "metadata": {"reason": "model unavailable"}})

    # This real persisted-event reader failed on the V1 ordinary callback's JSON string.
    rows = store.get_events(task.id)[1:]
    assert [row.type for row in rows] == ["EXECUTOR_FINISHED", "UNKNOWN", "MODEL_UNAVAILABLE"]
    expected_metadata = {"_nerelan_reported_event_type": source} if source else {}
    assert [row.metadata for row in rows] == [
        {"keep": "terminal"}, expected_metadata, {"reason": "model unavailable"},
    ]
    for raw in store._conn.execute("SELECT metadata FROM task_events WHERE task_id = ? ORDER BY seq", (task.id,)):
        assert isinstance(json.loads(raw[0]), dict)
    assert store.get_task(task.id).status == "RUNNING"
    assert not store.get_task(task.id).evidence_refs

    status, detail = _req(base, "GET", f"/api/tasks/{task.id}")
    assert status == 200 and detail["status"] == "RUNNING"
    status, history = _req(base, "GET", f"/api/tasks/{task.id}/events")
    assert status == 200
    for projected in (detail["events"][1:], detail["frontend_task"]["activity"][1:], history["events"][1:]):
        assert [(row["type"], row.get("sourceType")) for row in projected] == [
            ("EXECUTOR_FINISHED", None), ("UNKNOWN", source), ("MODEL_UNAVAILABLE", None),
        ]
    status, run = _req(base, "GET", f"/api/runs/{task.id}")
    assert status == 200 and run["status"] == "RUNNING"
    assert [(event["type"], event["category"], event["status"]) for event in run["events"][1:]] == [
        ("EXECUTOR_FINISHED", "AGENT_COMPLETED", "COMPLETED"),
        ("UNKNOWN", "DIAGNOSTIC", "UNKNOWN"),
        ("MODEL_UNAVAILABLE", "BLOCKED", "BLOCKED"),
    ]
