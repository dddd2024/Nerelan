"""Regression & production-wiring tests for Phase 3 Round 6:
- Codex consecutive global reset & EOD time parsing (#1246)
- Productionized #1726/#379 autonomous experience distillation, retrieval & stale retirement
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from reverse_agent.model_access.codex_reset_signals import (
    Announcement,
    ResetEvent,
    ResetObservation,
    routing_signal,
    stated_time,
)
from reverse_agent.platform_v1 import context_builder as cb
from reverse_agent.platform_v1.run_store import TaskStore


def test_codex_stated_time_parses_tomorrow_by_eod_with_typo():
    """Live Tibo tweet 2127987172976529572 posted 2026-12-02T04:44:12Z (2026-12-01 20:44 PST):
    'Tomorrow, we reset again. Will just say that it will by by EOD' -> 2026-12-02 23:59 PST = 2026-12-03T07:59:00Z."""
    posted = datetime(2026, 12, 2, 4, 44, 12, tzinfo=timezone.utc)
    text = (
        "Took a while longer to propagate, but all done. Tomorrow, we reset again. "
        "Will just say that it will by by EOD and not a specific time to give a little more flexibility."
    )
    parsed = stated_time(text, posted)
    assert parsed == datetime(2026, 12, 3, 7, 59, 0, tzinfo=timezone.utc)


def test_codex_stated_time_parses_same_day_eod_explicit_zone():
    posted = datetime(2026, 12, 2, 15, 0, 0, tzinfo=timezone.utc)  # 10:00 EST
    parsed = stated_time("Global reset will land by EOD EST.", posted)
    assert parsed == datetime(2026, 12, 3, 4, 59, 0, tzinfo=timezone.utc)


def test_codex_consecutive_reset_same_tweet_not_shadowed_by_completion():
    """A tweet announcing 'all done. Tomorrow, we reset again' has the same published_at
    as its completion event; routing_signal must keep the new PLAN_ONLY announcement active."""
    ts = "2026-12-02T04:44:12Z"
    obs = ResetObservation(
        status="FRESH",
        checked_at="2026-12-02T06:36:12Z",
        events=(
            ResetEvent(
                event_id="tibo-x:2127987172976529572",
                kind="RESET_COMPLETED",
                source_url="https://x.com/thsottiaux/status/2127987172976529572",
                published_at=ts,
                excerpt="all done",
                action="REFRESH_QUOTA",
            ),
        ),
        announcements=(
            Announcement(
                event_id="tibo-x:2127987172976529572",
                announced_at=ts,
                expected_at="2026-12-03T07:59:00Z",
                source_url="https://x.com/thsottiaux/status/2127987172976529572",
            ),
        ),
    )
    sig = routing_signal(obs, now=datetime(2026, 12, 2, 6, 40, 0, tzinfo=timezone.utc))
    assert sig["state"] == "PLAN_ONLY"
    assert sig["assumed"] is False
    assert sig["expected_reset_at"] == "2026-12-03T07:59:00Z"


def test_production_experience_lifecycle_distill_retrieve_and_retire(tmp_path):
    """End-to-end #1726/#379 production lifecycle:
    1. Trivial 1-shot success without prior failure -> no noise persisted.
    2. Recovered READY_FOR_REVIEW task -> deterministically distilled with critical_commands.
    3. Matching future task retrieves lesson; unrelated task gets zero noise.
    4. Two consecutive failures with that auto-lesson presented -> automatically marked stale=True.
    """
    store = TaskStore(tmp_path / "tasks.sqlite3")
    rt_path = cb.runtime_lessons_path(store)
    assert rt_path == tmp_path / "verified_lessons_runtime.json"
    try:
        # 1. Trivial 1-shot task (no prior failure) -> noop
        t_trivial = store.create_task(title="Trivial edit", repository="dddd2024/Nerelan")
        store._conn.execute(
            "UPDATE tasks SET status='READY_FOR_REVIEW', validation_command_id='pytest_focused' WHERE id=?",
            (t_trivial.id,),
        )
        store._conn.execute(
            "INSERT INTO task_changed_files (task_id, path, status, additions, deletions, diff_digest, seq) VALUES (?, 'reverse_agent/foo.py', 'modified', 1, 0, 'd1', 0)",
            (t_trivial.id,),
        )
        store._conn.commit()
        assert cb.record_lesson_outcome(store, t_trivial.id, success=True)["action"] == "noop"
        assert not rt_path.exists()

        # 2. Recovered task (had prior failure event + changed files + validation command)
        t_rec = store.create_task(title="Fix eol helper", repository="dddd2024/Nerelan")
        store.add_event(
            t_rec.id,
            event_type="EXECUTOR_FINISHED",
            title="Attempt 1 failed",
            description="line_ending_normalization_failed",
            metadata={"failure_classification": "line_ending_normalization_failed"},
        )
        store._conn.execute(
            "UPDATE tasks SET status='READY_FOR_REVIEW', validation_command_id='pytest_eol_suite' WHERE id=?",
            (t_rec.id,),
        )
        store._conn.execute(
            "INSERT INTO task_changed_files (task_id, path, status, additions, deletions, diff_digest, seq) VALUES (?, 'reverse_agent/platform_v1/eol_normalization.py', 'modified', 5, 1, 'd2', 1)",
            (t_rec.id,),
        )
        store._conn.commit()

        res = cb.record_lesson_outcome(store, t_rec.id, success=True)
        assert res["action"] == "distilled"
        lid = res["lesson_id"]
        assert lid.startswith("auto-")
        assert rt_path.is_file()

        # 3. Retrieval: matching task gets lesson with critical_commands; unrelated gets 0
        loaded = cb.load_verified_lessons(tmp_path, runtime_path=rt_path)
        assert len(loaded) == 1
        assert loaded[0]["id"] == lid
        assert "pytest_eol_suite" in loaded[0]["critical_commands"]

        matched = cb.select_verified_lessons(
            loaded, changed_paths=("reverse_agent/platform_v1/eol_normalization.py",),
        )
        assert [m["id"] for m in matched] == [lid]
        unrelated = cb.select_verified_lessons(loaded, changed_paths=("frontend/src/App.tsx",), title="UI polish")
        assert unrelated == ()

        # 4. Two consecutive failures when lesson was presented -> automatically retired (stale=True)
        for idx in range(2):
            tf = store.create_task(title=f"Followup fail {idx}", repository="dddd2024/Nerelan")
            store.add_event(
                tf.id,
                event_type="EXECUTOR_RUNNING",
                title="Verified lessons projected",
                description=lid,
                metadata={"lesson_ids_presented": [lid]},
            )
            out = cb.record_lesson_outcome(store, tf.id, success=False)
            if idx == 0:
                assert out["action"] == "failure_recorded"
                assert len(cb.load_verified_lessons(tmp_path, runtime_path=rt_path)) == 1
            else:
                assert out["action"] == "retired"
                assert out["retired_ids"] == [lid]
                assert cb.load_verified_lessons(tmp_path, runtime_path=rt_path) == ()
    finally:
        store._conn.close()
