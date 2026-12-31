"""GET /api/goals/<id>/timeline: one goal as one conversation."""
import json
from datetime import datetime, timedelta, timezone

from reverse_agent.platform_v1 import task_service as ts
from reverse_agent.platform_v1.run_read_model import RunReadModel
from reverse_agent.platform_v1.run_store import TaskStore
from test_contract_miss_fixup import case  # noqa: F401 (fixture)
from test_goal_functional_checks import goal_checks  # noqa: F401 (fixture)
from test_task_service import _req, _synthetic_window, task_server  # noqa: F401


def test_public_events_skip_evidence_never_return_raw_log_and_are_bounded():
    store = TaskStore()
    task = store.create_task(title="t")
    store.add_event(task.id, event_type="EXECUTOR_RUNNING", title="OpenCode CLI started", raw_log="Authorization: secret")
    for i in range(5):
        store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="Executor action evidence", description=f"tool_use {i}")
    for i in range(4):
        store.add_event(task.id, event_type="EXECUTOR_PROGRESS", title="OpenCode", description=f"read f{i}.py")
    events, total = store.public_events(task.id, limit=3)
    assert total == 6  # DISCOVERED, started and four progress rows; evidence excluded
    assert [e["description"] for e in events] == ["read f1.py", "read f2.py", "read f3.py"]  # newest three, in time order
    assert all("raw_log" not in e for e in events)


def test_timeline_strings_attempts_in_order_with_their_reasons(case):
    root, _, store, control, service, goal, _, task = case
    store.add_event(task.id, event_type="WORKSPACE_READY", title="Workspace ready",
                    metadata={"execution_id": task.execution_id, "workspace": str(root)})
    store.add_event(task.id, event_type="EXECUTOR_PROGRESS", title="OpenCode", description="read README.md",
                    metadata={"activity_kind": "READ", "role": "executor"})
    stalled = store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="OpenCode stalled",
                              description="OpenCode CLI wrote nothing for too long (often a provider 429 it waits out)",
                              metadata={"failure_classification": "executor_stalled", "role": "executor"})
    store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="Executor action evidence", description="step_start")
    store._conn.execute("UPDATE tasks SET status='FAILED', failure_classification='provider_overloaded', "
                        "failure_detail='overloaded', updated_at='2000-01-01T00:00:00Z' WHERE id=?", (task.id,))
    store._conn.commit()
    [step] = service.escalate_failed_tasks(goal.id)
    retry_id = step["to_task_id"]
    store.add_event(retry_id, event_type="EXECUTOR_PROGRESS", title="OpenCode", description="edit README.md",
                    metadata={"activity_kind": "EDIT", "role": "executor"})

    timeline = RunReadModel(store=store, control_store=control).goal_timeline(service.timeline_snapshot(goal.id))
    assert timeline["goal"]["id"] == goal.id and timeline["plan"]
    [plan_step] = [s for s in timeline["steps"] if any(a["task_id"] == retry_id for a in s["attempts"])]
    first, second = plan_step["attempts"]
    assert (first["index"], first["task_id"], first["status"]) == (1, task.id, "FAILED")
    assert first["failure"]["classification"] == "provider_overloaded"
    assert first["failure"]["message"].startswith("OpenCode stalled")
    assert first["failure"]["event_id"] == stalled.id
    assert any(e["id"] == stalled.id and e["category"] == "BLOCKED" for e in first["events"])
    descriptions = [e["description"] for e in first["events"]]
    assert "read README.md" in descriptions
    assert any("provider 429" in d for d in descriptions)
    assert "step_start" not in json.dumps(first["events"])  # evidence rows never appear
    assert first["live"] is None  # history is never live
    assert second["task_id"] == retry_id and second["live"] is not None
    assert [e["description"] for e in second["events"] if e["description"]] == ["edit README.md"]


def test_current_failure_reason_uses_the_exact_latest_public_reason_event(case):
    _, _, store, control, service, goal, _, task = case
    earlier = store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="Executor failed",
                              description="missing a column", metadata={"failure_classification": "failed"})
    latest = store.add_event(task.id, event_type="VALIDATED", title="Validation failed",
                             description="failure_classification=failed", metadata={"failure_classification": "failed"})
    store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="Executor action evidence", description="tool_use")
    store.add_event(task.id, event_type="EXECUTOR_PROGRESS", title="OpenCode", description="last progress")
    # Event order is insertion sequence, not an executor-supplied timestamp.
    earlier_time, latest_time = "2000-01-02T00:00:00Z", "2000-01-01T00:00:00Z"
    store._conn.execute("UPDATE task_events SET timestamp=? WHERE id=?", (earlier_time, earlier.id))
    store._conn.execute("UPDATE task_events SET timestamp=? WHERE id=?", (latest_time, latest.id))
    store._conn.execute("UPDATE tasks SET status='FAILED', failure_classification='failed', failure_detail='x' WHERE id=?",
                        (task.id,))
    store._conn.commit()

    snapshot = service.timeline_snapshot(goal.id)
    [link] = snapshot["task_links"]
    assert link["failure"] == {"classification": "failed", "detail": "x",
                               "message": "Validation failed: failure_classification=failed", "event_id": latest.id}
    timeline = RunReadModel(store=store, control_store=control).goal_timeline(snapshot)
    [step] = timeline["steps"]
    [attempt] = step["attempts"]
    assert attempt["failure"]["event_id"] == latest.id
    assert [(e["id"], e["timestamp"]) for e in attempt["events"] if e["id"] in {earlier.id, latest.id}] == [
        (earlier.id, earlier_time), (latest.id, latest_time),
    ]

    # A clipped, redacted or whitespace-normalized public ID cannot prove identity.
    clipped = "event-" + "a" * 128
    prior_id = latest.id
    for raw_id, projected_id in [(clipped, clipped[:128]), ("event-api_key-example", ""),
                                 (f" {latest.id} ", latest.id)]:
        store._conn.execute("UPDATE task_events SET id=? WHERE id=?", (raw_id, prior_id))
        store._conn.commit()
        snapshot = service.timeline_snapshot(goal.id)
        [link] = snapshot["task_links"]
        assert link["failure"] == {"classification": "failed", "detail": "x",
                                   "message": "Validation failed: failure_classification=failed"}
        [step] = RunReadModel(store=store, control_store=control).goal_timeline(snapshot)["steps"]
        [attempt] = step["attempts"]
        assert attempt["failure"] == link["failure"]
        validation = next(e for e in reversed(attempt["events"]) if e["type"] == "VALIDATED")
        assert validation["id"] == projected_id
        prior_id = raw_id


def test_timeline_endpoint_serves_the_goal_and_404s_unknown(task_server):
    base, server = task_server
    store = server.RequestHandlerClass.store
    status, goal = _req(base, "POST", "/api/goals", {
        "objective": "Timeline over HTTP", "repository": "dddd2024/reverse-agent",
        "idempotency_key": "http-goal-timeline-v1", "executor_kind": "deterministic_fixture",
        "orchestration_mode": "single",
    })
    assert status == 201
    _req(base, "POST", f"/api/goals/{goal['id']}/plan", {"expected_revision": 1})
    _req(base, "POST", f"/api/goals/{goal['id']}/approve", {"expected_revision": 1})
    now = datetime.now(timezone.utc)
    status, window = _synthetic_window(server, {
        "policy_id": "http-timeline-window", "policy_revision": 1, "owner_identity": "owner",
        "starts_at": (now - timedelta(seconds=1)).isoformat(), "expires_at": (now + timedelta(hours=1)).isoformat(),
        "repositories": ["dddd2024/reverse-agent"], "capabilities": ["execute_task"],
        "max_concurrent_tasks": 1, "max_tasks": 3, "max_retries": 0, "confirmation": "ACTIVATE",
    })
    assert status == 201
    status, launched = _req(base, "POST", f"/api/goals/{goal['id']}/launch", {"expected_revision": 1, "window_id": window["id"]})
    assert status == 200
    task_id = launched["task_links"][0]["task_id"]
    store.add_event(task_id, event_type="EXECUTOR_PROGRESS", title="OpenCode", description="read a.py",
                    metadata={"activity_kind": "READ"})

    status, timeline = _req(base, "GET", f"/api/goals/{goal['id']}/timeline")
    assert status == 200
    [step] = timeline["steps"]
    [attempt] = step["attempts"]
    assert attempt["task_id"] == task_id and attempt["index"] == 1
    assert "read a.py" in [e["description"] for e in attempt["events"]]
    status, _ = _req(base, "GET", "/api/goals/goal-missing/timeline")
    assert status == 404


def test_timeline_polls_share_a_bounded_slot():
    assert "/api/goals/*/timeline" in ts._POLLED_SLOTS
    assert ts._TIMELINE_PATH.match("/api/goals/goal-1/timeline")
    assert not ts._TIMELINE_PATH.match("/api/goals/goal-1/timeline/extra")


def test_agent_record_keeps_sentences_tool_count_and_summary_from_exit_evidence():
    store = TaskStore()
    task = store.create_task(title="older run")
    def evidence(label, value=""):
        store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="Executor action evidence", description=label,
                        metadata={"evidence_category": "ExecutorAction", "evidence_label": label, "evidence_value": value})
    evidence("step_start")
    evidence("text", "I will read the routing code first.")
    for _ in range(3):
        evidence("tool_use")
    evidence("text", "Now adding the detector.")
    store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="OpenCode response",
                    metadata={"final_text": "Implemented the detector.", "executor_kind": "opencode"})
    record = store.agent_record(task.id)
    assert [item["text"] for item in record["narration"]] == ["I will read the routing code first.", "Now adding the detector."]
    assert record["tool_actions"] == 3
    assert record["summary"] == "Implemented the detector."
    empty = store.agent_record(store.create_task(title="new").id)
    assert empty == {"narration": [], "tool_actions": 0, "summary": ""}


def test_progress_events_say_when_the_agent_is_speaking():
    from reverse_agent.platform_v1.run_read_model import _event_projection
    speaking = _event_projection({"type": "EXECUTOR_PROGRESS", "title": "OpenCode", "description": "I'll add a line.",
                                  "metadata": {"progress_kind": "text", "activity_kind": "PLAN"}}, task=None)
    tool = _event_projection({"type": "EXECUTOR_PROGRESS", "title": "OpenCode", "description": "read a.py",
                              "metadata": {"progress_kind": "tool", "activity_kind": "READ"}}, task=None)
    other = _event_projection({"type": "EXECUTOR_FINISHED", "title": "x", "metadata": {"progress_kind": "text"}}, task=None)
    assert (speaking["progress_kind"], tool["progress_kind"], other["progress_kind"]) == ("text", "tool", "")
    stream = _event_projection({"type": "EXECUTOR_PROGRESS", "title": "OpenCode Server",
                                "timestamp": "2026-01-01T00:00:00.125Z",
                                "metadata": {"progress_kind": "stream", "role": "executor"}}, task=None)
    assert (stream["category"], stream["status"], stream["stage"]) == ("DIAGNOSTIC", "UNKNOWN", "UNKNOWN")
    assert stream["timestamp"] == "2026-01-01T00:00:00.125Z"


def test_prose_keeps_ordinary_words_and_masks_secrets():
    from reverse_agent.platform_v1.run_read_model import _safe_prose
    text = "Implemented #1458 in the supplied worktree; the response prompt is fine. key sk-live-ABCDEFGHIJKLMNOP"
    out = _safe_prose(text, limit=500)
    assert out.startswith("Implemented #1458 in the supplied worktree; the response prompt is fine.")
    assert "ABCDEFGHIJKLMNOP" not in out
    assert _safe_prose("Authorization: Bearer abcdefghijklmnop", limit=500).count("abcdefghijklmnop") == 0
    assert _safe_prose(None, limit=10) == ""


def test_finished_attempts_carry_fewer_events_than_the_current_one(monkeypatch):
    from reverse_agent.platform_v1 import run_read_model as rrm
    store = TaskStore()
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    model = rrm.RunReadModel(store=store, control_store=PlatformControlStore(store))
    old, new = store.create_task(title="old"), store.create_task(title="new")
    for task in (old, new):
        for i in range(10):
            store.add_event(task.id, event_type="EXECUTOR_PROGRESS", title="OpenCode", description=f"read f{i}.py")
    monkeypatch.setattr(rrm, "TIMELINE_EVENTS_PER_PAST_ATTEMPT", 3)
    goal = {"id": "g", "tasks": [], "task_links": [{"task_id": new.id, "plan_task_id": "T001", "title": "t", "status": "RUNNING",
            "attempts": [{"task_id": old.id, "status": "FAILED", "failure": None}]}]}
    [step] = model.goal_timeline(goal, events_per_attempt=8)["steps"]
    first, current = step["attempts"]
    assert len(first["events"]) == 3 and first["events_truncated"]
    assert len(current["events"]) == 8


def test_answer_table_uses_only_redacted_public_summary_and_keeps_source():
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    store = TaskStore(":memory:")
    try:
        model = RunReadModel(store=store, control_store=PlatformControlStore(store))
        task = store.create_task(title="Inspect")
        raw = "结果\n\n| 文件 | 描述 |\n|---|---|\n| `样例.txt` | 未测试 |\n| 文本 | Authorization: Bearer abcdefghijklmnop |\n\n尾注"
        store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="OpenCode response",
                        metadata={"final_text": raw, "executor_kind": "opencode"})
        goal = {"id": "g", "tasks": [], "task_links": [
            {"task_id": task.id, "plan_task_id": "T", "title": "Inspect", "status": "READY_FOR_REVIEW"}]}
        before = store._conn.total_changes
        record = model.goal_timeline(goal)["steps"][0]["attempts"][0]
        assert "| 文件 | 描述 |" in record["summary"] and record["summary"].endswith("尾注")
        assert "abcdefghijklmnop" not in json.dumps(record)
        table, = record["summary_tables"]
        assert (table["start"], table["end"]) == (2, 6)
        assert table["rows"][:2] == [["文件", "描述"], ["样例.txt", "未测试"]]
        assert "REDACTED" in table["rows"][2][1]
        assert store._conn.total_changes == before
    finally:
        store._conn.close()


def test_answer_tables_leave_code_quotes_and_irregular_rows_as_original_text():
    from reverse_agent.platform_v1.nerelan_answer import answer_tables
    simple = "a | b\n--|--\n1 | 2"
    assert answer_tables(simple)[0]["rows"] == [["a", "b"], ["1", "2"]]
    for content in ("~~~\n" + simple + "\n~~~", "> " + simple.replace("\n", "\n> "),
                    simple + " | hidden", simple + "\nshort", "plain text", "a|" * 300):
        assert answer_tables(content) == []
    escaped = r"| a\|b | c |" + "\n|---|---|\n|A|B|"
    assert answer_tables(escaped)[0]["rows"][0] == ["a|b", "c"]
