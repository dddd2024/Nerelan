"""Provider-free throughput math and routing, using real TaskStore rows."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1.goal_service import PlannedTask
from reverse_agent.platform_v1.model_router import select_model
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.throughput import RECENT_SECONDS, ThroughputEstimates, recent_attempts
from tests.platform_v1.test_model_router import candidate, choose, fixture_host

NOW = datetime(2026, 11, 28, 15, tzinfo=timezone.utc).timestamp()


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


@pytest.fixture
def store():
    return TaskStore(":memory:")


def attempt(store, *, binding="slow", calls=10, seconds=100, kind="code", difficulty=3,
            status="READY_FOR_REVIEW", age=0, start=True, finish=True, source="step_finish"):
    task = store.create_task(title="throughput", binding_ref=binding, executor_kind="opencode")
    end = NOW - age
    store.add_event(task.id, event_type="MODEL_SELECTED", title="selected",
                    metadata={"kind": kind, "difficulty": difficulty, "binding_ref": binding})
    if start:
        store.add_event(task.id, event_type="EXECUTOR_RUNNING", title="running")
        # Duplicate host/executor start events must use the first start.
        store.add_event(task.id, event_type="EXECUTOR_RUNNING", title="running again")
    if finish:
        store.add_event(task.id, event_type="EXECUTOR_FINISHED", title="finished")
    store._conn.execute("UPDATE task_events SET timestamp=? WHERE task_id=?", (stamp(end), task.id))
    store._conn.execute("UPDATE task_events SET timestamp=? WHERE task_id=? AND type='EXECUTOR_RUNNING'",
                        (stamp(end - seconds), task.id))
    store._conn.execute("UPDATE task_events SET timestamp=? WHERE task_id=? AND title='running again'",
                        (stamp(end - seconds + 1), task.id))
    for i in range(calls):
        store.append_usage_observation(task.id, observation_id=f"{task.id}-{i}",
            execution_id=task.execution_id, role="reviewer" if kind == "review" else "executor",
            model_id="model", provider_id="fixture", source_kind=source, source_id=str(i), status="UNKNOWN")
    # All observations share a completion timestamp: their spacing is zero.
    store._conn.execute("UPDATE task_usage_observations SET created_at=? WHERE task_id=?", (stamp(end), task.id))
    store._conn.execute("UPDATE tasks SET status=?,updated_at=? WHERE id=?", (status, stamp(end), task.id))
    return task


def test_median_wall_speed_includes_failures_and_batch_inserted_calls(store):
    for seconds, status in [(100, "FAILED"), (300, "INTERRUPTED"), (10000, "READY_FOR_REVIEW")]:
        attempt(store, seconds=seconds, status=status)
    estimate = ThroughputEstimates.from_store(store, now=NOW).estimate("slow", "code", 3)
    assert estimate["seconds_per_call"] == 30
    assert estimate["speed_samples"] == 3
    assert estimate["calls_needed"] is None  # only one success
    assert estimate["eta_seconds"] is None


def test_p80_demand_exact_bucket_then_kind_fallback(store):
    for calls in (10, 20, 30, 40, 100):
        attempt(store, calls=calls, seconds=calls * 2)
    attempt(store, calls=200, difficulty=4)
    estimates = ThroughputEstimates.from_store(store, now=NOW)
    exact = estimates.estimate("slow", "code", 3)
    assert (exact["calls_needed"], exact["calls_samples"], exact["calls_bucket"]) == (40, 5, "code:3")
    fallback = estimates.estimate("slow", "implement", 4)
    assert (fallback["calls_needed"], fallback["calls_samples"], fallback["calls_bucket"]) == (100, 6, "code")


@pytest.mark.parametrize("count,calls", [(1, 10), (3, 4)])
def test_speed_minimum_attempts_and_minimum_calls_are_unknown(store, count, calls):
    for _ in range(count):
        attempt(store, calls=calls)
    e = ThroughputEstimates.from_store(store, now=NOW).estimate("slow", "code", 3)
    assert e["seconds_per_call"] is None and e["eta_seconds"] is None


def test_two_successes_are_insufficient_demand(store):
    for _ in range(2):
        attempt(store)
    e = ThroughputEstimates.from_store(store, now=NOW).estimate("slow", "code", 3)
    assert e["seconds_per_call"] == 10
    assert e["calls_samples"] == 2 and e["calls_needed"] is None and e["eta_seconds"] is None


def test_unknown_timing_and_non_call_summaries_do_not_establish_speed(store):
    attempt(store, start=False)
    attempt(store, seconds=-1)
    attempt(store, source="native_summary")
    attempt(store, source="timeout")
    e = ThroughputEstimates.from_store(store, now=NOW).estimate("slow", "code", 3)
    assert e["speed_samples"] == 0 and e["eta_seconds"] is None


def test_executor_end_preferred_to_later_task_updates_and_fallback(store):
    task = attempt(store, seconds=100)
    store._conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (stamp(NOW + 20), task.id))
    attempt(store, seconds=300, finish=False)
    e = ThroughputEstimates.from_store(store, now=NOW + 20).estimate("slow", "code", 3)
    assert e["seconds_per_call"] == 20


def test_evidence_ages_out_and_running_tasks_are_not_samples(store):
    for _ in range(3):
        attempt(store)
    attempt(store, status="RUNNING")
    assert len(recent_attempts(store, now=NOW)) == 3
    e = ThroughputEstimates.from_store(store, now=NOW + RECENT_SECONDS + 1).estimate("slow", "code", 3)
    assert e["speed_samples"] == e["calls_samples"] == 0 and e["eta_seconds"] is None


def test_mixed_execution_history_is_not_attributed_to_current_binding(store):
    task = attempt(store)
    store._conn.execute("UPDATE task_usage_observations SET execution_id='older' WHERE task_id=?", (task.id,))
    assert recent_attempts(store, now=NOW) == []


def calibrated(store):
    for _ in range(3):
        attempt(store, calls=77, seconds=77 * 73)
        attempt(store, kind="review", difficulty=4, calls=1, start=False, source="assistant_message")
    return ThroughputEstimates.from_store(store, now=NOW)


def route(estimate, *, kind="code", pin="", timeout=3600, executor="opencode"):
    row = candidate("slow", "unknown", executor=executor, eta_seconds=estimate["eta_seconds"], throughput=estimate)
    return select_model([row], difficulty=3 if kind == "code" else 4, kind=kind,
                        pin=pin, executor_timeouts={executor: timeout} if timeout is not None else {})


def test_known_eta_over_timeout_stays_eligible_with_penalty_and_inputs(store):
    e = calibrated(store).estimate("slow", "code", 3)
    result = route(e)
    assert result["binding_ref"] == "slow" and not result["excluded_candidates"]
    assert result["eta_seconds"] == 5621
    breakdown = result["score_breakdown"]
    assert breakdown["throughput_penalty"] == pytest.approx(5621 / 3600)
    assert breakdown["throughput"] == {**e, "executor_timeout_seconds": 3600}
    json.dumps(result, allow_nan=False)


def test_review_one_call_fits_and_selected_decision_records_evidence(store):
    e = calibrated(store).estimate("slow", "review", 4)
    assert e["calls_needed"] == 1 and e["eta_seconds"] == 73
    result = route(e, kind="review")
    assert result["eta_seconds"] == 73
    assert result["throughput"]["speed_samples"] == 3
    assert result["candidates"][0]["throughput"]["calls_samples"] == 3
    assert result["score_breakdown"]["throughput_penalty"] == pytest.approx(73 / 3600)
    assert result["score_breakdown"]["throughput_penalty"] < .021
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("eta,timeout,penalty", [
    (None, 3600, 0), (3600, 3600, 1), (3599, 3600, 3599 / 3600),
    (5000, None, 0), (5000, 0, 0), (5000, -1, 0), (0, 3600, 0), (36000, 3600, 2),
])
def test_unknown_gets_no_penalty_and_known_penalty_is_bounded(eta, timeout, penalty):
    result = route({"eta_seconds": eta}, timeout=timeout)
    assert result["binding_ref"] == "slow"
    assert not result["excluded_candidates"]
    assert result["score_breakdown"]["throughput_penalty"] == pytest.approx(penalty)


def test_throughput_orders_otherwise_equal_eligible_candidates_and_unknown_is_neutral():
    slow = candidate("a-slow", "glm-5.3", eta_seconds=7200)
    fast = candidate("z-fast", "glm-5.3", eta_seconds=600)
    options = {"difficulty": 3, "executor_timeouts": {"opencode": 3600}}
    assert choose([slow, fast], difficulty=3)["binding_ref"] == "a-slow"  # tied without a timeout
    result = choose([slow, fast], **options)
    assert [c["binding_id"] for c in result["candidates"]] == ["z-fast", "a-slow"]
    assert not result["excluded_candidates"]
    unknown = candidate("unknown", "glm-5.3")
    result = choose([slow, fast, unknown], **options)
    assert result["binding_ref"] == "unknown"
    assert result["score_breakdown"]["throughput_penalty"] == 0


@pytest.mark.parametrize("boundary", ["floor", "pin", "quota", "liveness", "review"])
def test_throughput_ranking_preserves_routing_boundaries(boundary):
    slow = candidate("slow", "glm-5.3", eta_seconds=36000)
    fast = candidate("fast", "gemini-flash", eta_seconds=1)
    options = {"difficulty": 3, "executor_timeouts": {"opencode": 3600}}
    if boundary == "floor":
        fast["model_id"] = "flash-lite"
    elif boundary == "pin":
        options["pin"] = "slow"
    elif boundary == "quota":
        fast["quota"] = {"decision": "switch", "reason": "observed_exhausted"}
    elif boundary == "liveness":
        options["avoid_bindings"] = ("fast",)
    elif boundary == "review":
        options.update(kind="review", author_models=["gemini-flash"])
    result = choose([slow, fast], **options)
    assert result["binding_ref"] == "slow"
    assert result["score_breakdown"]["throughput_penalty"] == 2


def test_pin_preserves_explicit_override_and_native_uses_only_supplied_timeout(store):
    e = calibrated(store).estimate("slow", "code", 3)
    assert route(e, pin="slow")["binding_ref"] == "slow"
    assert route(e, executor="codex", timeout=None)["binding_ref"] == "slow"
    assert route(e, executor="codex", timeout=600)["score_breakdown"]["throughput_penalty"] == 2


def test_host_recomputes_snapshot_each_selection_and_passes_timeout_before_probe(monkeypatch, tmp_path, store):
    host = fixture_host(monkeypatch, tmp_path)
    host._task_store = store
    monkeypatch.setattr(host, "_routing_probe_window_allowed", lambda goal: True)
    for _ in range(3):
        attempt(store, binding="cheap", calls=77, seconds=77 * 73)
    snapshots = []
    original = ThroughputEstimates.from_store
    def snapshot(task_store):
        snapshots.append(True)
        return original(task_store, now=NOW)
    monkeypatch.setattr(ThroughputEstimates, "from_store", snapshot)
    probes = {}
    def availability(binding, connection, **kwargs):
        probes[binding["binding_id"]] = kwargs["probe_allowed"]
        return {"state": "AVAILABLE"}
    monkeypatch.setattr(host, "_routing_availability", availability)
    task = PlannedTask("T001", "task", "implement", difficulty=3)
    first = host._resolve_task_model(task)
    cheap = next(r for r in first["candidates"] if r["binding_id"] == "cheap")
    assert cheap["score_breakdown"]["throughput_penalty"] == pytest.approx(5621 / 3600)
    assert probes["cheap"]
    assert not any(r["binding_id"] == "cheap" for r in first["excluded_candidates"])
    # A later pass reads changed evidence instead of retaining the penalty.
    store._conn.execute("UPDATE tasks SET updated_at=?", (stamp(NOW - RECENT_SECONDS - 1),))
    second = host._resolve_task_model(task)
    assert next(r for r in second["candidates"] if r["binding_id"] == "cheap")["eta_seconds"] is None
    assert next(r for r in second["candidates"] if r["binding_id"] == "cheap")["score_breakdown"]["throughput_penalty"] == 0
    assert not any(r["binding_id"] == "cheap" for r in second["excluded_candidates"])
    assert len(snapshots) == 2
    assert second["throughput"]["eta_seconds"] is None
    assert probes["cheap"]


@pytest.mark.parametrize("goal_pin", [True, False])
def test_host_throughput_keeps_goal_and_roster_pins(monkeypatch, tmp_path, store, goal_pin):
    host = fixture_host(monkeypatch, tmp_path)
    host._task_store = store
    for _ in range(3):
        attempt(store, binding="cheap", calls=77, seconds=77 * 73)
    monkeypatch.setattr(ThroughputEstimates, "from_store",
                        lambda task_store: ThroughputEstimates(recent_attempts(task_store, now=NOW), now=NOW))
    goal = SimpleNamespace(binding_ref="cheap") if goal_pin else None
    if not goal_pin:
        host._store.put_agent_roster({"roles": {"coder": {"binding_id": "cheap", "pin": True}}})
    result = host._resolve_task_model(PlannedTask("T001", "task", "implement", difficulty=3), goal=goal)
    assert result["binding_ref"] == "cheap" and result["eta_seconds"] == 5621



def test_an_unreadable_store_gives_unknown_estimates_never_an_error():
    from types import SimpleNamespace
    from reverse_agent.platform_v1.throughput import ThroughputEstimates
    store = SimpleNamespace(_conn=SimpleNamespace(execute=lambda *a, **k: SimpleNamespace(fetchone=lambda: None)))
    estimate = ThroughputEstimates.from_store(store, now=1_800_000_000.0).estimate("any", "code", 3)
    assert estimate["eta_seconds"] is None and estimate["speed_samples"] == 0
