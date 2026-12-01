"""Focused tests for Round 3 P0 dynamic resource loop (#1664, #1246, #1551)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from reverse_agent.model_access import codex_reset_signals as crs
from reverse_agent.platform_v1 import goal_service, group_sync


def test_find_magpie_binary_uses_magpie_executable(monkeypatch, tmp_path: Path) -> None:
    fake_exe = tmp_path / "magpie.exe"
    fake_exe.write_text("", encoding="utf-8")
    monkeypatch.setenv("REVERSE_AGENT_MAGPIE_EXE", str(fake_exe))
    assert group_sync._find_magpie_binary() == str(fake_exe)


def test_maybe_periodic_group_sync_respects_flags_interval_and_noop(tmp_path: Path) -> None:
    state_path = tmp_path / "model_setup_state.json"
    state_path.write_text('{"version":1,"connections":[],"bindings":[]}', encoding="utf-8")

    calls: list[str] = []
    def fake_planner(*, state_path, cache_path=None):
        calls.append("plan")
        return {"groups": {}, "diff": {"added": [], "updated": [], "unchanged": []}}

    # Disabled when REVERSE_AGENT_MAGPIE != 1
    ran, rec = group_sync.maybe_periodic_group_sync(
        state_path, env={"REVERSE_AGENT_MAGPIE": "0"}, planner=fake_planner, now_monotonic=1000.0
    )
    assert not ran and rec is None and calls == []

    # Disabled when REVERSE_AGENT_GROUP_SYNC_AUTO == 0
    ran, rec = group_sync.maybe_periodic_group_sync(
        state_path,
        env={"REVERSE_AGENT_MAGPIE": "1", "REVERSE_AGENT_GROUP_SYNC_AUTO": "0"},
        planner=fake_planner,
        now_monotonic=1000.0,
    )
    assert not ran and rec is None and calls == []

    # Runs when due (first run)
    ran, rec = group_sync.maybe_periodic_group_sync(
        state_path, env={"REVERSE_AGENT_MAGPIE": "1"}, planner=fake_planner, now_monotonic=1000.0
    )
    assert ran and rec is not None and len(calls) == 1

    # Skips within interval
    ran, rec = group_sync.maybe_periodic_group_sync(
        state_path,
        env={"REVERSE_AGENT_MAGPIE": "1", "REVERSE_AGENT_GROUP_SYNC_INTERVAL_SECONDS": "600"},
        last_run_monotonic=1000.0,
        now_monotonic=1200.0,
        planner=fake_planner,
    )
    assert not ran and len(calls) == 1

    # Runs again once interval elapses
    ran, rec = group_sync.maybe_periodic_group_sync(
        state_path,
        env={"REVERSE_AGENT_MAGPIE": "1", "REVERSE_AGENT_GROUP_SYNC_INTERVAL_SECONDS": "600"},
        last_run_monotonic=1000.0,
        now_monotonic=1700.0,
        planner=fake_planner,
    )
    assert ran and len(calls) == 2


def test_codex_reset_site_announcement_accepts_corroborated_live_signal_and_rejects_uncorroborated() -> None:
    now = datetime(2026, 12, 1, 15, 0, 0, tzinfo=timezone.utc)
    # Real live feed sample from https://x.com/thsottiaux/status/2127647342405054646
    event = {
        "id": "2127647342405054646",
        "type": "reset",
        "scope": "global",
        "summary": "Global reset tomorrow around 4pm PST. We're so back",
        "url": "https://x.com/thsottiaux/status/2127647342405054646",
        "announced_at": "2026-12-01T06:13:50.000Z",
        "preview": False,
        "confidence": "medium",
        "source": "live",
        "reset_kind": None,
        "announcement_state": "none",
        "reset_verification_status": "pending",
    }
    active_signal = {
        "tweet_id": "2127647342405054646",
        "kind": "signal",
        "active": True,
    }
    payload_live = {
        "version": 1,
        "source": "x-api",
        "fetched_at": "2026-12-01T14:58:00Z",
        "stale": False,
        "profile": {"handle": "thsottiaux"},
        "tweets": [
            {
                "id": "2127647342405054646",
                "url": "https://x.com/thsottiaux/status/2127647342405054646",
                "text": "Global reset tomorrow around 4pm PST. We're so back",
                "at": "2026-12-01T06:13:50.000Z",
                "is_reply": False,
            }
        ],
        "events": [event],
        "signal": active_signal,
    }
    obs = crs.parse_feed(payload_live, now=now)
    assert obs.status == "FRESH"
    assert len(obs.announcements) == 1
    assert obs.announcements[0].event_id == "tibo-x:2127647342405054646"
    assert obs.announcements[0].expected_at == "2026-12-02T00:00:00Z"

    # Without active corroborating signal, announcement_state="none" stays fail-closed
    payload_no_sig = {**payload_live, "signal": {"tweet_id": "2127647342405054646", "kind": "signal", "active": False}}
    obs2 = crs.parse_feed(payload_no_sig, now=now)
    assert obs2.announcements == ()


def test_wall_timeout_recognizes_all_local_cli_executors() -> None:
    assert goal_service._wall_timeout("timeout", "opencode_timeout:3600") == "wall_timeout"
    assert goal_service._wall_timeout("timeout", "codex_timeout:3600") == "wall_timeout"
    assert goal_service._wall_timeout("timeout", "claude_code_timeout:3600") == "wall_timeout"
    # 24h runaway guard is NOT a 1h wall timeout
    assert goal_service._wall_timeout("timeout", "codex_timeout:86400") == ""
