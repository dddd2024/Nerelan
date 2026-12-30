"""Ordinary, provider-free #2111 / #2114 boundary characterization."""
from subprocess import TimeoutExpired
from unittest.mock import Mock
import time

import pytest

from reverse_agent.platform_v1 import opencode_executor as execution
from reverse_agent.platform_v1 import opencode_server_transport as transport
from reverse_agent.platform_v1.real_settlement import task_positive_identities
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.task_execution import TaskExecutionService
from reverse_agent.platform_v1.task_runtime import ExecutorRouter
from test_model_router import fixture_host
from test_opencode_server_transport import _event, _timed_role


@pytest.mark.parametrize(("pre_prompt", "teardown_confirmed"), [
    (True, False), (True, True), (False, False), (False, True),
])
def test_route_attribution_and_cleanup_stay_distinct(
    monkeypatch, tmp_path, pre_prompt, teardown_confirmed,
):
    host = fixture_host(monkeypatch, tmp_path)
    db = tmp_path / "tasks.sqlite3"
    store = TaskStore(db)
    executor = execution.OpenCodeExecutor(model_id="p/m", opencode_exe="synthetic",
                                          transport_kind="server", parent_env={})
    monkeypatch.setattr(executor, "_validate_server_success",
                        lambda **_: pytest.fail("an incomplete role reached validation"))
    chunks = [(0, _event("server.connected"))]
    run, stream, _, _ = _timed_role(monkeypatch, chunks)
    child = Mock()
    child.wait.side_effect = [TimeoutExpired("synthetic", 2.0), TimeoutExpired("synthetic", 2.0),
                              0 if teardown_confirmed else TimeoutExpired("synthetic", 2.0)]
    monkeypatch.setattr(run.client, "dispose", lambda **_: None)
    prompted = Mock()
    monkeypatch.setattr(run.client, "prompt_async", prompted)
    if pre_prompt:
        def setup_timeout(**_):
            raise transport.OpenCodeServerTransportError("server_event_timeout")

        monkeypatch.setattr(run.client, "create_session", setup_timeout)
    managed = transport.ManagedOpenCodeServer(child, run.client, str(tmp_path))
    monkeypatch.setattr(transport, "start_managed_server", lambda **_: managed)
    collect = Mock(return_value=[])
    monkeypatch.setattr(execution, "_collect_changed_files", collect)

    task = store.create_task(title="Synthetic role", executor_kind="opencode",
                             model_profile_ref="p/m", binding_ref="cheap")
    writer = TaskExecutionService(store=store, router=ExecutorRouter())._store_event_callback
    emitted = []

    def persist(task_id, event):
        emitted.append(event)
        writer(task_id, event)

    persist.bind_server_progress = lambda: None
    prepared = execution.PreparedWorkspaceContext(
        worktree=tmp_path, base_sha="fixture-base", execution_id=task.execution_id,
        cli_path="synthetic", is_cmd=False, opencode_exe="synthetic",
    )
    result = executor.execute_role_prepared(
        prepared, store, event_callback=persist,
        role_context=execution.RoleContext(role="executor", task_id=task.id, workspace=tmp_path),
    )
    store.classify_failure(task.id, classification=result.failure_classification, detail=result.error)
    store._conn.close()
    store = TaskStore(db)
    host._task_store = store
    try:
        stats = host._stall_rate_stats({"binding_id": "cheap"}, kind="code", now=time.time())
        assert stats is not None
        assert not result.success and stream.closed
        assert prompted.call_count == int(not pre_prompt)
        assert child.wait.call_count == 3
        assert collect.call_count == int(teardown_confirmed)
        if teardown_confirmed:
            assert result.failure_classification == (
                "server_event_timeout" if pre_prompt else "server_stream_stalled"
            )
            assert store.list_usage_observations(task.id) == ()
        else:
            assert result.failure_classification == "cleanup_unconfirmed"
            assert result.changed_files == []
            (terminal,) = [e for e in emitted if e["type"] == "EXECUTOR_FINISHED"]
            assert terminal["metadata"]["cleanup_confirmed"] is False
            assert terminal["metadata"]["usage_accounting"] == "UNKNOWN"
            if not pre_prompt:
                assert terminal["metadata"]["stream_failure_classification"] == "server_stream_stalled"
            (marker,) = store.list_usage_observations(task.id)
            assert marker.status == "UNKNOWN" and marker.cost_micro_units is None
            assert task_positive_identities(store, task.id) == ([], [])
        # #2111 uses the persisted primary outcome; an unconfirmed teardown is not a model stall.
        assert (stats["attempts"], stats["stalls"]) == (
            int(not pre_prompt), int(not pre_prompt and teardown_confirmed),
        )
        assert ("[dispatch_phase=pre_prompt]" in result.error) is pre_prompt
        if pre_prompt or not teardown_confirmed:
            (host_event,) = [event for event in store.get_events(task.id)
                             if event.type == "EXECUTOR_FINISHED" and "dispatch_phase" in event.metadata]
            assert host_event.metadata["dispatch_phase"] == ("pre_prompt" if pre_prompt else "post_prompt")
    finally:
        store._conn.close()


@pytest.mark.parametrize(("abort_acknowledged", "final_wait_exited"), [
    (False, True), (True, True), (False, False), (True, False),
])
def test_access_refusal_distinguishes_stream_abort_from_local_wait(
    monkeypatch, tmp_path, abort_acknowledged, final_wait_exited,
):
    chunks = [(0, _event("server.connected")),
              (1, _event("session.status", {"sessionID": "session-exact",
                    "status": {"type": "retry", "message": "The requested model is not supported."}}))]
    run, stream, _, _ = _timed_role(monkeypatch, chunks, abort_result=abort_acknowledged)
    child = Mock()
    child.wait.side_effect = [TimeoutExpired("synthetic", 2.0), TimeoutExpired("synthetic", 2.0),
                              0 if final_wait_exited else TimeoutExpired("synthetic", 2.0)]
    monkeypatch.setattr(run.client, "dispose", lambda **_: None)
    managed = transport.ManagedOpenCodeServer(child, run.client, str(tmp_path))
    monkeypatch.setattr(transport, "start_managed_server", lambda **_: managed)
    collect = Mock(return_value=[{"path": "ordinary.txt"}])
    monkeypatch.setattr(execution, "_collect_changed_files", collect)
    store = TaskStore(":memory:")
    try:
        task = store.create_task(title="Ordinary access refusal", executor_kind="opencode",
                                 model_profile_ref="p/m")
        executor = execution.OpenCodeExecutor(model_id="p/m", opencode_exe="synthetic",
                                              transport_kind="server", parent_env={})
        monkeypatch.setattr(executor, "_validate_server_success",
                            lambda **_: pytest.fail("refusal reached validation"))
        events = []
        def record(task_id, event):
            events.append(event)
        record.bind_server_progress = lambda: None
        prepared = execution.PreparedWorkspaceContext(
            worktree=tmp_path, base_sha="fixture-base", execution_id=task.execution_id,
            cli_path="synthetic", is_cmd=False, opencode_exe="synthetic",
        )
        result = executor.execute_role_prepared(
            prepared, store, event_callback=record,
            role_context=execution.RoleContext(role="executor", task_id=task.id, workspace=tmp_path),
        )
        terminal_types = {"STREAM_ABORT_CONFIRMED", "STREAM_ABORT_UNKNOWN", "EXECUTOR_FINISHED"}
        (terminal,) = [event for event in events if event["type"] in terminal_types]
        assert not result.success and stream.closed and child.wait.call_count == 3
        assert collect.call_count == int(final_wait_exited)
        assert result.changed_files == ([{"path": "ordinary.txt"}] if final_wait_exited else [])
        expected_refusal = "MODEL_UNAVAILABLE:model_is_not_supported"
        assert result.failure_classification == (
            expected_refusal if final_wait_exited and abort_acknowledged else "cleanup_unconfirmed")
        abort = "STREAM_ABORT_CONFIRMED" if abort_acknowledged else "STREAM_ABORT_UNKNOWN"
        assert terminal["metadata"]["abort_state"] == abort
        if final_wait_exited:
            assert terminal["type"] == abort and terminal["description"] == expected_refusal
            assert "cleanup_confirmed" not in terminal["metadata"]
            assert store.list_usage_observations(task.id) == ()
        else:
            assert terminal["type"] == "EXECUTOR_FINISHED"
            assert terminal["metadata"]["cleanup_confirmed"] is False
            assert terminal["metadata"]["stream_failure_classification"] == expected_refusal
            (marker,) = store.list_usage_observations(task.id)
            assert marker.status == "UNKNOWN" and marker.cost_micro_units is None
    finally:
        store._conn.close()


def test_success_with_confirmed_local_exit_still_validates(monkeypatch, tmp_path):
    run, stream, _, _ = _timed_role(monkeypatch, [
        (0, _event("server.connected")),
        (0, _event("session.idle", {"sessionID": "session-exact"})),
    ])
    child = Mock()
    child.wait.return_value = 0
    monkeypatch.setattr(run.client, "dispose", lambda **_: None)
    monkeypatch.setattr(transport, "start_managed_server",
                        lambda **_: transport.ManagedOpenCodeServer(child, run.client, str(tmp_path)))
    store = TaskStore(":memory:")
    try:
        task = store.create_task(title="Ordinary success", executor_kind="opencode",
                                 model_profile_ref="p/m")
        executor = execution.OpenCodeExecutor(model_id="p/m", opencode_exe="synthetic",
                                              transport_kind="server", parent_env={})
        validation = Mock(return_value=execution.ExecutorResult(True, 0, "", "", ""))
        monkeypatch.setattr(executor, "_validate_server_success", validation)
        prepared = execution.PreparedWorkspaceContext(
            worktree=tmp_path, base_sha="fixture-base", execution_id=task.execution_id,
            cli_path="synthetic", is_cmd=False, opencode_exe="synthetic",
        )
        result = executor.execute_role_prepared(
            prepared, store, role_context=execution.RoleContext(
                role="executor", task_id=task.id, workspace=tmp_path),
        )
        assert result.success and stream.closed and child.wait.call_count == 1
        validation.assert_called_once()
        assert store.list_usage_observations(task.id) == ()
    finally:
        store._conn.close()
