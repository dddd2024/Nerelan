"""Focused tests for OpenCode server session resume/fork (#1576) and #1726 verified-lessons projection."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1 import context_builder as cb
from reverse_agent.platform_v1 import opencode_server_transport as ost


def test_fork_session_enforces_worktree_directory_isolation(tmp_path: Path, monkeypatch) -> None:
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    wt1.mkdir()
    wt2.mkdir()
    transport = ost.OpenCodeServerClient(
        base_url="http://127.0.0.1:4096", username="reverse-agent", password="secret", timeout=30.0
    )

    # Matching directory succeeds
    monkeypatch.setattr(
        transport,
        "_json_request",
        lambda method, path, **kw: {"id": "ses_forked_123", "directory": str(wt1)},
    )
    assert transport.fork_session(directory=str(wt1), session_id="ses_parent_1") == "ses_forked_123"

    # Mismatched directory fails closed (prevents writing to old worktree)
    monkeypatch.setattr(
        transport,
        "_json_request",
        lambda method, path, **kw: {"id": "ses_forked_123", "directory": str(wt2)},
    )
    with pytest.raises(ost.OpenCodeServerTransportError, match="session_directory_mismatch"):
        transport.fork_session(directory=str(wt1), session_id="ses_parent_1")


def test_run_prompt_resumes_via_fork_and_falls_back_cleanly_on_error(tmp_path: Path, monkeypatch) -> None:
    wt = tmp_path / "wt"
    wt.mkdir()
    transport = ost.OpenCodeServerClient(
        base_url="http://127.0.0.1:4096", username="reverse-agent", password="secret", timeout=30.0
    )

    def _run_with_fork(fork_fn):
        events = iter([
            {"type": "server.connected", "properties": {}},
            {"type": "session.idle", "properties": {"sessionID": "ses_forked" if fork_fn else "ses_fresh"}},
        ])
        monkeypatch.setattr(transport, "health", lambda timeout=None: "1.19.0")
        monkeypatch.setattr(transport, "_open_sse", lambda **kw: SimpleNamespace(close=lambda: None))
        monkeypatch.setattr(transport, "_read_sse_event", lambda stream, dl: next(events))
        monkeypatch.setattr(transport, "create_session", lambda **kw: "ses_fresh")
        if fork_fn is not None:
            monkeypatch.setattr(transport, "fork_session", fork_fn)
        else:
            def _fail(**kw):
                raise ost.OpenCodeServerTransportError("session_fork_404")
            monkeypatch.setattr(transport, "fork_session", _fail)
        monkeypatch.setattr(transport, "prompt_async", lambda **kw: None)
        return transport.run_role(
            directory=str(wt),
            title="t",
            prompt="hello",
            provider_id="magpie",
            model_id="group/nerelan-glm-5-4",
            agent="",
            usage_observer=lambda row: True,
            resume_session_id="ses_parent",
            fork_resume=True,
        )

    res_ok = _run_with_fork(lambda **kw: "ses_forked")
    assert res_ok.success is True
    assert res_ok.session_id == "ses_forked"
    assert res_ok.resumed is True

    res_fallback = _run_with_fork(None)
    assert res_fallback.success is True
    assert res_fallback.session_id == "ses_fresh"
    assert res_fallback.resumed is False


def test_verified_lessons_load_select_and_render_with_stale_filtering(tmp_path: Path) -> None:
    # 1. Real repository lessons file loads cleanly
    repo_root = Path(__file__).resolve().parents[2]
    real_lessons = cb.load_verified_lessons(repo_root)
    assert len(real_lessons) >= 4

    # Matches by changed_paths
    hits = cb.select_verified_lessons(real_lessons, changed_paths=["reverse_agent/platform_v1/eol_normalization.py"])
    assert [h["id"] for h in hits] == ["win-non-git-tmp-path-eol"]

    # Matches by failure classification
    hits_fail = cb.select_verified_lessons(real_lessons, failure_classifications=["review_not_independent"])
    assert [h["id"] for h in hits_fail] == ["native-cli-review-authorship"]

    # Unrelated task receives ZERO noise
    assert cb.select_verified_lessons(real_lessons, changed_paths=["frontend/src/App.tsx"], title="Adjust button color") == ()

    # Render returns presented ids for measurement
    rendered, ids = cb.render_verified_lessons_section(hits)
    assert ids == ("win-non-git-tmp-path-eol",)
    assert "non-authoritative reference data" in rendered

    # 2. Stale or unverified RECORDED lessons are filtered out fail-closed
    lessons_dir = tmp_path / "docs" / "experience"
    lessons_dir.mkdir(parents=True)
    (lessons_dir / "verified-lessons.json").write_text(
        json.dumps({
            "version": 1,
            "lessons": [
                {"id": "stale-1", "status": "ENFORCED", "stale": True, "scope_paths": ["a.py"], "summary": "old"},
                {"id": "rec-1", "status": "RECORDED", "stale": False, "scope_paths": ["a.py"], "summary": "unwired"},
                {"id": "ok-1", "status": "ENFORCED", "stale": False, "scope_paths": ["a.py"], "summary": "good"},
            ],
        }),
        encoding="utf-8",
    )
    loaded = cb.load_verified_lessons(tmp_path)
    assert [x["id"] for x in loaded] == ["ok-1"]
