"""Provider-free acceptance for the existing Magpie client's opt-in replay."""
import pytest

from reverse_agent.model_access import magpie_usage as usage


def _row(id_, seq, units=1, **more):
    return {"id": id_, "seq": seq, "in": units, **more}


def _page(cursor, rows=(), deleted=(), more=False):
    return {"rows": list(rows), "deleted": list(deleted), "next_cursor": cursor, "has_more": more}


def _replay(*pages):
    return usage.fetch_usage_requests(replay_pages=pages)


def test_existing_client_replays_correction_and_split_replacement_without_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("replaying captured pages must not call any HTTP opener")

    monkeypatch.setattr(usage.http_safe, "urlopen", forbidden)
    monkeypatch.setattr(usage, "_read_page", forbidden)
    result = usage.fetch_usage_requests(
        base_url="not-a-live-source",
        opener=forbidden,
        replay_pages=[
            ("start", 200, _page("p1", [_row("old", 1, 20), _row("keep", 2, 50)], more=True)),
            ("p1", 200, _page("p2", [_row("keep", 4, 20), _row("replacement", 3, 50)], more=True)),
            ("p2", 200, _page("p3", [_row("keep", 4, 20)], [{"id": "old", "seq": 5}], more=True)),
            ("p3", 200, _page("done", [_row("old", 1, 20),
                                       _row("late", 7, 0, t="2020-01-01T12:00:00Z")])),
        ],
    )
    assert (result["status"], result["complete"], result["rows"], result["source"]) == (
        "ok", False, [], "magpie_offline_replay")
    assert result["replay"] == {
        "capture_end_reached": True, "replayed_active_id_count": 3, "rows_with_numeric_input_field": 3, "replayed_tombstone_count": 1,
    }
    assert result["reported_total"] is None and result["endpoint"] is None
    assert "replacement" not in str(result) and "p1" not in str(result)


def test_unreported_input_is_not_counted_but_explicit_zero_is():
    result = _replay(("start", 200, _page("done", [
        _row("zero", 1, 0), _row("null", 2, None), _row("flagged", 3, 0, usage_unknown=True),
    ])))
    assert result["replay"]["rows_with_numeric_input_field"] == 1
    assert result["complete"] is False


@pytest.mark.parametrize(("status", "body", "reason"), [
    (400, {"error": {"code": "cursor_filter_changed", "message": "do-not-echo"}}, "cursor_filter_changed"),
    (410, {"error": {"code": "cursor_expired", "message": "do-not-echo"}}, "cursor_expired"),
    (410, {"error": {"code": "cursor_reset", "message": "do-not-echo"}}, "cursor_reset"),
    (403, {"error": {"code": "gateway_key_held", "message": "do-not-echo"}}, "visibility_unavailable"),
    (503, {"error": {"code": "busy", "message": "do-not-echo"}}, "temporarily_unavailable"),
])
def test_ordinary_feed_failure_does_not_publish_staged_results(status, body, reason):
    result = _replay(("start", 200, _page("p1", [_row("r", 1)], more=True)), ("p1", status, body))
    assert result["reason"] == reason
    assert result["replay"] == {"capture_end_reached": False, "replayed_active_id_count": None,
                                 "rows_with_numeric_input_field": None, "replayed_tombstone_count": None}
    assert result["complete"] is False and result["rows"] == []
    assert "do-not-echo" not in str(result)


@pytest.mark.parametrize(("pages", "reason"), [
    ([], "missing_page"),
    ([("start", 200, _page("p1", [_row("r", 1)], more=True))], "missing_page"),
    ([("start", 200, _page("p1", [_row("r", 1)], more=True)),
      ("wrong-cursor", 200, _page("done"))], "cursor_mismatch"),
    ([("start", 200, _page("start", more=True))], "cursor_did_not_advance"),
    ([("start", 200, _page("p1", more=True)),
      ("p1", 200, _page("start", more=True))], "cursor_did_not_advance"),
    ([("start", 200, {"total": 1, "offset": 0, "rows": [{"rid": "v1"}]})], "invalid_change_page"),
    ([("start", 200, _page("done", [_row("r", 1), _row("r", 1)]))], "invalid_change_page"),
    ([("start", 200, _page("p1", [_row("r", 1)], more=True)),
      ("p1", 200, _page("done", [_row("r", 1, 2)]))], "conflicting_revision"),
    ([("start", 200, _page("done")), ("done", 200, _page("later"))], "trailing_pages"),
])
def test_partial_unversioned_or_non_linear_replay_stays_unverified(pages, reason):
    result = _replay(*pages)
    assert result["reason"] == reason and result["complete"] is False
    assert result["replay"]["replayed_active_id_count"] is None


def test_replay_stops_at_the_existing_page_budget():
    result = _replay(*[
        ("start" if i == 0 else f"p{i}", 200, _page(f"p{i+1}", [], more=True))
        for i in range(usage.MAX_PAGES + 1)
    ])
    assert result["reason"] == "page_cap"
    assert result["pages_read"] == usage.MAX_PAGES
    assert result["replay"]["replayed_active_id_count"] is None and result["complete"] is False


def test_idle_head_can_return_same_cursor_without_amount_or_coverage_claim():
    result = _replay(("start", 200, _page("p1", [], more=True)), ("p1", 200, _page("p1")))
    assert result["replay"] == {"capture_end_reached": True, "replayed_active_id_count": 0,
                                 "rows_with_numeric_input_field": 0, "replayed_tombstone_count": 0}
    assert result["complete"] is False and result["reported_total"] is None


def test_price_presentation_change_at_same_revision_is_not_a_token_correction():
    result = _replay(
        ("start", 200, _page("p1", [_row("r", 1, cost=7.0)], more=True)),
        ("p1", 200, _page("done", [_row("r", 1, cost=8.0)])),
    )
    assert result["status"] == "ok" and result["replay"]["replayed_active_id_count"] == 1
    assert result["complete"] is False and "cost" not in str(result)


def test_replay_cannot_cross_existing_sqlite_reconciliation_boundary(tmp_path):
    from reverse_agent.platform_v1.real_settlement import reconcile_task_usage_from_magpie
    from reverse_agent.platform_v1.run_store import TaskStore

    store = TaskStore(tmp_path / "fixture.sqlite")
    try:
        task = store.create_task(title="Synthetic", executor_kind="opencode", binding_ref="fictional")
        store.add_event(task.id, event_type="EXECUTOR_COMPLETED", title="Synthetic exact receipt",
                        metadata={"request_id": "r"})
        before = store._conn.serialize()
        calls = []

        def injected(**_):
            calls.append(True)
            return _replay(("start", 200, _page("done", [_row("r", 1, 30)])))

        result = reconcile_task_usage_from_magpie(store, task, env={}, usage_fetcher=injected)
        assert calls == [True]
        assert result == {"status": "incomplete", "reason": "incomplete_gateway_coverage"}
        assert store._conn.serialize() == before
    finally:
        store._conn.close()


def test_numeric_wire_zero_from_reported_row_is_not_confirmed_zero():
    # On the pinned release Go can emit in:0 even when the reported amount was absent.
    result = _replay(("start", 200, _page("done", [
        _row("possible-default", 1, 0, origin="reported"),
        _row("possible-observed", 2, 0, origin="gateway"),
    ])))
    assert result["replay"]["rows_with_numeric_input_field"] == 2
    assert result["complete"] is False and result["rows"] == []
    assert result["reported_total"] is None


def test_upstream_legal_page_can_exceed_the_smaller_local_replay_budget():
    result = _replay(("start", 200, _page("done", [
        _row(f"r{i}", i + 1) for i in range(usage.PAGE_LIMIT + 1)
    ])))
    assert result["reason"] == "page_row_cap" and result["reached_cap"] is True
    assert result["replay"]["capture_end_reached"] is False
    assert result["replay"]["replayed_active_id_count"] is None



@pytest.mark.parametrize(("first", "latest", "expected"), [(11, None, 0), (None, 0, 1)])
def test_higher_revision_controls_input_field_presence_not_arrival_time(first, latest, expected):
    old = _row("same", 1, first, t="2026-01-02T00:00:00Z")
    corrected = _row("same", 4, latest, t="2026-01-01T00:00:00Z")
    result = _replay(
        ("start", 200, _page("p1", [old], more=True)),
        ("p1", 200, _page("p2", [corrected], more=True)),
        ("p2", 200, _page("done", [old])),
    )
    assert result["replay"]["capture_end_reached"] is True
    assert result["replay"]["replayed_active_id_count"] == 1
    assert result["replay"]["rows_with_numeric_input_field"] == expected
    assert result["complete"] is False


def test_replay_cannot_silently_ignore_a_live_query():
    result = usage.fetch_usage_requests(
        query="session-one",
        replay_pages=[("start", 200, _page("done", [_row("other", 1)]))],
        opener=lambda *_: pytest.fail("no live fallback"),
    )
    assert result["reason"] == "replay_query_unsupported"
    assert result["pages_read"] == 0 and result["rows"] == [] and not result["complete"]
    assert not result["replay"]["capture_end_reached"]
    assert result["replay"]["replayed_active_id_count"] is None
