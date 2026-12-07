import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "supervisor_land", Path(__file__).resolve().parents[2] / "scripts" / "supervisor_land.py")
land = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(land)

HEAD = "a" * 40


def test_post_verdict_refuses_a_sha_that_is_not_the_live_head(monkeypatch, tmp_path):
    body = tmp_path / "body.md"
    body.write_text("Reviewed.\n", encoding="utf-8")
    posted = []
    monkeypatch.setattr(land, "pull_request", lambda number: {"headRefOid": "b" * 40})
    monkeypatch.setattr(land, "post_comment", lambda number, text: posted.append(text))
    with pytest.raises(land.LandError, match="live head"):
        land.post_verdict(7, HEAD, "ACCEPT", "op-1", str(body))
    assert posted == []
    monkeypatch.setattr(land, "pull_request", lambda number: {"headRefOid": HEAD.upper()})
    assert land.post_verdict(7, HEAD, "ACCEPT", "op-1", str(body))["ok"] is True
    assert posted and posted[0].rstrip().endswith(f"Nerelan-Review: ACCEPT {HEAD}")


def test_checks_asks_only_for_required_checks(monkeypatch):
    calls = []
    monkeypatch.setattr(land, "gh_json", lambda *args, **kwargs: calls.append(args) or [
        {"name": "baseline", "state": "SUCCESS"}])
    assert land.checks(7) == [{"name": "baseline", "state": "SUCCESS"}]
    assert "--required" in calls[0]


def test_wait_for_checks_passes_when_required_checks_pass(monkeypatch):
    monkeypatch.setattr(land, "checks", lambda number: [
        {"name": "baseline", "state": "SUCCESS"}, {"name": "state-gate", "state": "SUCCESS"},
        {"name": "landing-state-gate", "state": "SUCCESS"}])
    land.wait_for_checks(7, HEAD)


def test_wait_for_checks_waits_until_the_gate_is_listed(monkeypatch):
    rounds = [[{"name": "baseline", "state": "SUCCESS"}],
              [{"name": "baseline", "state": "SUCCESS"}, {"name": "landing-state-gate", "state": "SUCCESS"}]]
    monkeypatch.setattr(land, "checks", lambda number: rounds.pop(0))
    monkeypatch.setattr(land.time, "sleep", lambda seconds: None)
    land.wait_for_checks(7, HEAD)
    assert rounds == []
