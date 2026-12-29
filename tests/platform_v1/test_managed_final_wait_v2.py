"""Private characterization of ordinary process exit uncertainty; fakes only."""
import hashlib
from subprocess import TimeoutExpired
from unittest.mock import Mock, call

import pytest

from reverse_agent.platform_v1 import opencode_executor as execution
from reverse_agent.platform_v1 import opencode_server_transport as transport
from reverse_agent.platform_v1.task_runtime import ExecutorRouter
from reverse_agent.platform_v1.durable_execution import _DurableFencedCallback
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.real_settlement import task_positive_identities
from reverse_agent.platform_v1.task_execution import TaskExecutionService
from test_opencode_server_transport import _event, _timed_role


@pytest.mark.parametrize("fenced_writer", (False, True))
@pytest.mark.parametrize(("abort_acknowledged", "final_wait_exited", "stream_completed"), [
    (False, True, False), (True, True, False),
    (False, False, False), (True, False, False),
    (False, False, True),
])
def test_last_wait_controls_preservation_of_prior_stream_diagnostic(
    monkeypatch, tmp_path, abort_acknowledged, final_wait_exited, stream_completed, fenced_writer
):
    info = {"id": "synthetic-message", "sessionID": "session-exact", "role": "assistant",
            "time": {"completed": 1},
            "tokens": {"input": 3, "output": 2, "reasoning": 0,
                       "cache": {"read": 0, "write": 0}}}
    chunks = [(0, _event("server.connected")),
              (0, _event("message.updated", {"info": info}))]
    if stream_completed:
        chunks.append((0, _event("session.idle", {"sessionID": "session-exact"})))
    timed, stream, _, _ = _timed_role(monkeypatch, chunks)
    trace = Mock()
    monkeypatch.delattr(timed.client, "abort")
    trace.request.side_effect = [False] if stream_completed else [abort_acknowledged, False]
    monkeypatch.setattr(timed.client, "_json_request", trace.request)
    trace.close.side_effect = stream.close
    monkeypatch.setattr(stream, "close", trace.close)
    timeout = lambda: TimeoutExpired("synthetic-child", 2.0)
    trace.child.wait.side_effect = [timeout(), timeout(), 0 if final_wait_exited else timeout()]
    managed = transport.ManagedOpenCodeServer(trace.child, timed.client, str(tmp_path))
    monkeypatch.setattr(transport, "start_managed_server", lambda **_: managed)
    trace.collect.return_value = []
    monkeypatch.setattr(execution, "_collect_changed_files", trace.collect)

    store = TaskStore(":memory:")
    try:
        task = store.create_task(title="Synthetic ordinary task", executor_kind="opencode",
                                 model_profile_ref="p/m")
        if fenced_writer:
            lease = store._acquire_durable_lease(
                task_id=task.id, execution_id=task.execution_id, lease_owner="synthetic-worker")
            writer = _DurableFencedCallback(store, lease.run_id, task.id, lease.owner, lease.epoch)
        else:
            writer = TaskExecutionService(store=store, router=ExecutorRouter())._store_event_callback
        emitted = []

        def persist(task_id, event):
            emitted.append(event)
            writer(task_id, event)

        # Avoid unrelated background progress dispatch; the terminal event
        # and streaming usage still reach the actual TaskStore read/write path.
        persist.bind_server_progress = lambda: None
        exec_ = execution.OpenCodeExecutor(model_id="p/m", opencode_exe="synthetic",
                                          transport_kind="server", parent_env={})
        monkeypatch.setattr(exec_, "_validate_server_success",
                            lambda **_: pytest.fail("unverified role reached final validation"))
        prepared = execution.PreparedWorkspaceContext(
            worktree=tmp_path, base_sha="fixture-base", execution_id=task.execution_id,
            cli_path="synthetic", is_cmd=False, opencode_exe="synthetic",
        )
        result = exec_.execute_role_prepared(
            prepared, store, event_callback=persist,
            role_context=execution.RoleContext(role="executor", task_id=task.id, workspace=tmp_path),
        )
        assert not result.success
        abort = ("NOT_REQUESTED" if stream_completed else
                 "STREAM_ABORT_CONFIRMED" if abort_acknowledged else "STREAM_ABORT_UNKNOWN")
        terminal_types = {"STREAM_ABORT_CONFIRMED", "STREAM_ABORT_UNKNOWN", "EXECUTOR_FINISHED"}
        (terminal,) = [e for e in emitted if e["type"] in terminal_types]
        # Both callback writers use the canonical task-event normalizer.
        # A stream abort is retained as UNKNOWN with its exact reported type.
        stored = [
            e for e in store.get_events(task.id)
            if e.type in terminal_types
            or e.metadata.get("_nerelan_reported_event_type") in terminal_types
        ]
        (db_event,) = stored
        expected_type = terminal["type"]
        expected_metadata = terminal["metadata"]
        if final_wait_exited:
            expected_type = "UNKNOWN"
            expected_metadata = {
                **expected_metadata, "_nerelan_reported_event_type": terminal["type"],
            }
        assert (db_event.type, db_event.description, db_event.metadata) == (
            expected_type, terminal["description"], expected_metadata)
        expected = [] if stream_completed else [
            call.request("POST", "/session/session-exact/abort", query={"directory": str(tmp_path)}, timeout=2.0)]
        expected += [
            call.close(),
            call.request("POST", "/instance/dispose", query={"directory": str(tmp_path)}, timeout=2.0),
            call.child.wait(timeout=2.0), call.child.terminate(), call.child.wait(timeout=2.0),
            call.child.kill(), call.child.wait(timeout=2.0),
        ]
        if final_wait_exited:
            expected.append(call.collect(tmp_path))
        assert trace.mock_calls == expected
        assert stream.closed
        summary = store.usage_summary(task.id)
        assert summary["status"] == ("OBSERVED" if final_wait_exited else "USAGE_UNKNOWN")
        assert summary["unknown_observation_count"] == (0 if final_wait_exited else 1)
        assert (summary["input_units"], summary["output_units"], summary["total_token_units"],
                summary["cost_coverage"]) == (3, 2, 5, "unknown")
        rows = store.list_usage_observations(task.id)
        (usage,) = [row for row in rows if row.status == "OBSERVED"]
        assert (usage.input_units, usage.output_units, usage.reasoning_units,
                usage.cache_read_units, usage.cache_write_units, usage.cost_micro_units) == (3, 2, 0, 0, 0, None)
        assert (usage.execution_id, usage.role, usage.model_id, usage.provider_id,
                usage.source_kind, usage.source_id) == (
            task.execution_id, "executor", "p/m", "p", "assistant_message",
            "msg-" + hashlib.sha256(b"synthetic-message").hexdigest())
        if final_wait_exited:
            assert rows == (usage,)
        else:
            (marker,) = [row for row in rows if row.status == "UNKNOWN"]
            assert len(rows) == 2
            assert (marker.execution_id, marker.role, marker.model_id, marker.provider_id,
                    marker.source_kind, marker.source_id) == (
                task.execution_id, "executor", "p/m", "p", "cleanup_unconfirmed", "managed-server")
            assert all(getattr(marker, field) is None for field in (
                "input_units", "output_units", "reasoning_units", "cache_read_units",
                "cache_write_units", "cost_micro_units",
            ))
            expected_id = "usage-" + hashlib.sha256(
                "|".join((task.id, task.execution_id, "executor",
                          "managed_server_cleanup_unconfirmed")).encode("utf-8")
            ).hexdigest()
            assert marker.id == expected_id
            assert summary["per_role"][0]["unknown_observation_count"] == 1
            # Replay the same terminal marker append, without executing the role again.
            repeated = store.append_usage_observation(
                task.id, observation_id=marker.id, execution_id=marker.execution_id,
                role=marker.role, model_id=marker.model_id, provider_id=marker.provider_id,
                source_kind=marker.source_kind, source_id=marker.source_id, status=marker.status,
            )
            assert repeated == marker
            assert store.list_usage_observations(task.id) == rows
            assert store.usage_summary(task.id) == summary
            assert terminal["metadata"]["usage_accounting"] == "UNKNOWN"
        if final_wait_exited:
            assert result.failure_classification == "server_stream_stalled"
            assert terminal["type"] == abort
            assert terminal["description"] == "server_stream_stalled"
            assert terminal["metadata"]["abort_state"] == abort
            assert terminal["metadata"]["usage_event_count"] == 1
            assert terminal["metadata"]["session_provenance"]
        else:
            assert result.failure_classification == "cleanup_unconfirmed"
            assert result.changed_files == []
            assert terminal["type"] == "EXECUTOR_FINISHED"
            assert terminal["description"] == "cleanup_unconfirmed"
            assert terminal["metadata"]["abort_state"] == abort
            assert terminal["metadata"]["cleanup_confirmed"] is False
            assert terminal["metadata"]["usage_event_count"] == 1
            assert terminal["metadata"]["session_provenance"]
            assert terminal["metadata"]["stream_failure_classification"] == (
                "" if stream_completed else "server_stream_stalled")
            assert task_positive_identities(store, task.id) == ([], [])
    finally:
        store._conn.close()
