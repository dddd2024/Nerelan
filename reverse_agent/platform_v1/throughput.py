"""Deterministic, recent task throughput estimates; None means UNKNOWN.

Call observations may be batch-inserted at completion. Their timestamps are
never used as a clock. Summary/timeout observations are not individual calls.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import nullcontext
from datetime import datetime, timezone
import json
import math
from statistics import median
import time
from typing import Any

RECENT_SECONDS = 7 * 86400
MIN_SPEED_CALLS = 5
MIN_SPEED_ATTEMPTS = 2
MIN_DEMAND_ATTEMPTS = 3
SUCCESS_STATUSES = frozenset({"READY_FOR_REVIEW", "COMPLETED"})
CALL_SOURCES = ("assistant_message", "step_finish")


def _timestamp(value: str) -> float | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def _kind(value: str) -> str:
    return "code" if value == "implement" else value


def recent_attempts(store: Any, *, now: float | None = None) -> list[dict[str, Any]]:
    """Read completed task attempts, including failures, without changing state.

    Usage must belong to the task's current execution. Ambiguous mixed-execution
    histories are omitted rather than charging another attempt's calls/time.
    Review demand needs no timing (toolless reviews have no RUNNING event).
    """
    if store is None:
        return []
    now = time.time() if now is None else now
    cutoff = datetime.fromtimestamp(now - RECENT_SECONDS, timezone.utc).isoformat()
    end = datetime.fromtimestamp(now, timezone.utc).isoformat()
    where = ("t.binding_ref <> '' AND t.status NOT IN ('QUEUED', 'RUNNING') "
             "AND julianday(t.updated_at) BETWEEN julianday(?) AND julianday(?)")
    with getattr(store, "_lock", nullcontext()):
        conn = store._conn
        tasks = conn.execute(
            "SELECT t.id, t.binding_ref, t.execution_id, t.status, t.updated_at "
            f"FROM tasks t WHERE {where}", (cutoff, end)).fetchall()
        events = conn.execute(
            "SELECT e.task_id, e.type, e.timestamp, e.metadata FROM task_events e "
            f"JOIN tasks t ON t.id=e.task_id WHERE {where} "
            "AND e.type IN ('MODEL_SELECTED', 'EXECUTOR_RUNNING', 'EXECUTOR_COMPLETED', 'EXECUTOR_FINISHED') "
            "ORDER BY e.seq", (cutoff, end)).fetchall()
        calls = conn.execute(
            "SELECT u.task_id, u.execution_id, COUNT(*) AS calls FROM task_usage_observations u "
            f"JOIN tasks t ON t.id=u.task_id WHERE {where} "
            "AND u.source_kind IN (?, ?) GROUP BY u.task_id, u.execution_id",
            (cutoff, end, *CALL_SOURCES)).fetchall()
    histories: dict[str, list[Any]] = defaultdict(list)
    for event in events:
        histories[event["task_id"]].append(event)
    counts: dict[str, dict[str, int]] = defaultdict(dict)
    for row in calls:
        counts[row["task_id"]][row["execution_id"]] = row["calls"]
    attempts = []
    for task in tasks:
        usage = counts[task["id"]]
        if not usage or set(usage) != {task["execution_id"]}:
            continue
        start, finish, kind, difficulty = None, None, "", None
        ambiguous = False
        for event in histories[task["id"]]:
            try:
                data = json.loads(event["metadata"] or "{}")
            except (ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            if data.get("execution_id") not in (None, "", task["execution_id"]):
                ambiguous = True
                continue
            if event["type"] == "MODEL_SELECTED":
                # Multiple selections before dispatch are normal (quota rerouting).
                if start is not None and data.get("binding_ref") not in (None, "", task["binding_ref"]):
                    ambiguous = True
                kind, difficulty = _kind(data.get("kind", "")), data.get("difficulty")
            elif event["type"] == "EXECUTOR_RUNNING" and start is None:
                start = _timestamp(event["timestamp"])
            elif event["type"] in {"EXECUTOR_COMPLETED", "EXECUTOR_FINISHED"}:
                finish = _timestamp(event["timestamp"])
        if ambiguous:
            continue
        finish = finish if finish is not None else _timestamp(task["updated_at"])
        seconds = finish - start if start is not None and finish is not None else None
        if seconds is not None and (seconds <= 0 or not now - RECENT_SECONDS <= start <= finish <= now):
            seconds = None
        attempts.append({"binding_ref": task["binding_ref"], "kind": kind,
                         "difficulty": difficulty, "calls": usage[task["execution_id"]],
                         "seconds": seconds, "success": task["status"] in SUCCESS_STATUSES})
    return attempts


class ThroughputEstimates:
    """One routing-pass snapshot; no persistent exclusions or cross-pass cache."""

    def __init__(self, attempts: list[dict[str, Any]], *, now: float):
        self.now = now
        self.speeds: dict[str, list[float]] = defaultdict(list)
        self.demands: dict[tuple[str, int | None], list[int]] = defaultdict(list)
        for row in attempts:
            if row["seconds"] is not None and row["calls"] >= MIN_SPEED_CALLS:
                self.speeds[row["binding_ref"]].append(row["seconds"] / row["calls"])
            if row["success"] and row["kind"] and type(row["difficulty"]) is int:
                self.demands[row["kind"], row["difficulty"]].append(row["calls"])
                self.demands[row["kind"], None].append(row["calls"])

    @classmethod
    def from_store(cls, store: Any, *, now: float | None = None) -> ThroughputEstimates:
        now = time.time() if now is None else now
        try:
            attempts = recent_attempts(store, now=now)
        except Exception:  # noqa: BLE001 - an estimate must never block routing: UNKNOWN instead
            attempts = []
        return cls(attempts, now=now)

    def estimate(self, binding: str, kind: str, difficulty: int) -> dict[str, Any]:
        kind = _kind(kind)
        speeds = self.speeds.get(binding, [])
        demand = self.demands.get((kind, difficulty), [])
        bucket = f"{kind}:{difficulty}"
        if len(demand) < MIN_DEMAND_ATTEMPTS:
            demand = self.demands.get((kind, None), [])
            bucket = kind
        speed = median(speeds) if len(speeds) >= MIN_SPEED_ATTEMPTS else None
        calls = sorted(demand)[math.ceil(.8 * len(demand)) - 1] if len(demand) >= MIN_DEMAND_ATTEMPTS else None
        return {"eta_seconds": calls * speed if calls is not None and speed is not None else None,
                "seconds_per_call": speed, "speed_samples": len(speeds),
                "calls_needed": calls, "calls_samples": len(demand), "calls_bucket": bucket,
                "as_of": self.now, "lookback_seconds": RECENT_SECONDS}
