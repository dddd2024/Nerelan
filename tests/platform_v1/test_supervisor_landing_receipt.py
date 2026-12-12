"""Read-only supervisor evidence over the actual native landing receipts."""
from datetime import datetime, timedelta
import hashlib
import json

import pytest

from scripts import supervisor_context as sc
from tests.platform_v1.test_landing_loop import setup_loop


REPO = "dddd2024/Nerelan"
MERGE = "b" * 40
OBSERVED_MAIN = "c" * 40


@pytest.fixture
def native_landing(tmp_path):
    path = tmp_path / "tasks.sqlite3"
    store, window, state, github, loop = setup_loop(path)
    try:
        yield path, store, window, state, github, loop
    finally:
        store._conn.close()


def _settle_merge(window, identity, github, loop, **evidence):
    claim = loop.claim(identity, "merge", window_id=window.id)
    assert claim
    github.outcome = "SUCCEEDED"
    github.overrides = {"merge_commit": MERGE, "main_sha": OBSERVED_MAIN, **evidence}
    assert loop.reconcile(identity, "merge", window_id=window.id)["status"] == "SUCCEEDED"
    return claim


def test_claimed_and_reconciling_native_merge_become_one_observed_event(native_landing):
    path, store, window, state, github, loop = native_landing
    identity = state["identity"]
    assert sc.read_landing_event(path, REPO, identity) == {"status": "not_ready"}

    claim = loop.claim(identity, "merge", window_id=window.id)
    assert claim
    assert sc.read_landing_event(path, REPO, identity) == {"status": "not_ready"}

    github.outcome = "SUCCEEDED"
    github.overrides = {"merge_commit": MERGE, "main_sha": OBSERVED_MAIN}
    assert loop.reconcile(identity, "merge", window_id=window.id)["status"] == "SUCCEEDED"
    assert sc.read_landing_event(path, REPO, identity) == {"status": "not_ready"}

    store.finish_landing_tick(identity, "COMPLETE", "", 0)
    before = path.read_bytes()
    report = sc.read_landing_event(path, REPO, identity)
    assert path.read_bytes() == before
    assert report["status"] == "observed"
    landing = report["landing"]
    assert landing == {
        "repository": REPO, "pr_number": state["pr_number"], "head_sha": state["head_sha"],
        "merge_commit": MERGE, "observed_main_sha": OBSERVED_MAIN, "landing_identity": identity,
        "goal_id": state["goal_id"], "review_round": state["review_round"],
        "receipt_id": store.landing_receipts(identity)[-1]["id"], "claim_id": claim, "window_id": window.id,
    }
    source = report["event"]["source"]
    assert report["event"] == {"kind": "merge", "source": source}
    assert source["ref"] == f"taskstore:landing-receipt:{landing['receipt_id']}"
    assert datetime.fromisoformat(source["observed_at"]).utcoffset() == timedelta(0)
    assert report["activity"]["source"] == source
    assert "claim" not in report and "goal_revision" not in landing
    expected_key = hashlib.sha256(json.dumps(
        [REPO.casefold(), state["pr_number"], state["head_sha"], MERGE], separators=(",", ":"),
    ).encode()).hexdigest()
    assert report["merge_key"] == expected_key
    assert sc.read_landing_event(path, REPO, identity, seen_merge_keys=[expected_key]) == {
        "status": "already_seen", "merge_key": expected_key,
    }


@pytest.mark.parametrize("change", ["new_claim", "wrong_window", "forged_evidence", "changed_head", "duplicate"])
def test_landing_receipt_requires_exact_state_claim_window_and_evidence(native_landing, change):
    path, store, window, state, github, loop = native_landing
    identity = state["identity"]
    _settle_merge(window, identity, github, loop)
    store.finish_landing_tick(identity, "COMPLETE", "", 0)
    conn = store._conn
    if change == "new_claim":
        conn.execute("UPDATE platform_landing_operations SET claim_id='another-claim' WHERE identity=?", (identity,))
    elif change == "wrong_window":
        conn.execute("UPDATE platform_landing_operations SET window_id='another-window' WHERE identity=?", (identity,))
    elif change == "changed_head":
        conn.execute("UPDATE platform_landing_state SET head_sha=? WHERE identity=?", ("d" * 40, identity))
    elif change == "duplicate":
        conn.execute(
            "INSERT INTO platform_landing_receipts(identity,operation,claim_id,window_id,outcome,evidence_json,created_at) "
            "SELECT identity,operation,claim_id,window_id,outcome,evidence_json,created_at "
            "FROM platform_landing_receipts WHERE identity=? AND outcome='SUCCEEDED'", (identity,),
        )
    else:
        evidence = json.loads(store.landing_receipts(identity)[-1]["evidence_json"])
        evidence["claim_id"] = "not-the-observed-claim"
        conn.execute("UPDATE platform_landing_receipts SET evidence_json=? WHERE identity=? AND outcome='SUCCEEDED'",
                     (json.dumps(evidence), identity))
    if change in {"wrong_window", "new_claim"}:
        assert sc.read_landing_event(path, REPO, identity) == {"status": "not_ready"}
    else:
        expected = "ambiguous_landing_merge_receipt" if change == "duplicate" else "invalid_landing_merge_receipt"
        with pytest.raises(sc.ContextError, match=expected):
            sc.read_landing_event(path, REPO, identity)


def test_landing_readout_cli_skips_general_context_and_deduplicates_locally(native_landing, monkeypatch, capsys):
    path, store, window, state, github, loop = native_landing
    identity = state["identity"]
    _settle_merge(window, identity, github, loop)
    store.finish_landing_tick(identity, "COMPLETE", "", 0)
    monkeypatch.setattr(sc, "collect_context", lambda *args, **kwargs: pytest.fail("general context read was started"))
    args = ["--repository", REPO, "--landing-receipt", str(path), identity]
    assert sc.main(args) == 0
    observed = json.loads(capsys.readouterr().out)
    assert observed["event"]["kind"] == "merge"
    assert sc.main([*args, "--seen-merge-key", observed["merge_key"]]) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "already_seen", "merge_key": observed["merge_key"]}

    unrelated = ["--repository", "other/repository", "--landing-receipt", str(path), identity]
    assert sc.main(unrelated) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "not_ready"}


def test_landing_readout_does_not_create_a_missing_database(tmp_path):
    path = tmp_path / "missing.sqlite"
    with pytest.raises(sc.ContextError, match="landing_receipt_read_failed"):
        sc.read_landing_event(path, REPO, "a" * 64)
    assert not path.exists()


def _merge_round(native, number, *, review_round=1, complete=True):
    _, store, window, state, github, loop = native
    identity = store.ensure_landing(
        repository=REPO, goal_id=state["goal_id"], pr_number=number,
        head_sha=state["head_sha"], review_round=review_round,
    )["identity"]
    _settle_merge(window, identity, github, loop)
    if complete:
        store.finish_landing_tick(identity, "COMPLETE", "", 0)
    return identity


def test_session_cli_recovers_earlier_receipt_after_completion_gap(native_landing, monkeypatch, capsys):
    path, store, _, _, _, _ = native_landing
    monkeypatch.setattr(sc, "collect_context", lambda *a, **kw: pytest.fail("remote context read"))
    early = _merge_round(native_landing, 1, complete=False)
    late = _merge_round(native_landing, 2)
    store._conn.execute("UPDATE platform_landing_receipts SET created_at='2026-01-01T00:00:00Z'")

    def cli(*args):
        assert sc.main(["--repository", REPO, *map(str, args)]) == 0
        return json.loads(capsys.readouterr().out)

    prior = path.parent / "processed.json"
    prior.write_text(json.dumps(cli("--landing-receipt", path, late)), encoding="utf-8")
    args = ("--unseen-landings", path, "--previous-landing", prior)
    assert cli(*args)["events"] == []
    store.finish_landing_tick(early, "COMPLETE", "", 0)
    original = cli("--landing-receipt", path, early)
    assert cli(*args)["events"] == [original]  # Lower receipt ID with the same timestamp.
    _merge_round(native_landing, 1, review_round=2)  # Same merge key across receipt IDs.
    before = store._conn.total_changes
    result = cli(*args)
    assert result["status"] == "relative_to_supplied" and not result["truncated"]
    [event] = result["events"]
    assert event["merge_key"] == original["merge_key"]
    assert event["landing"]["pr_number"] == 1
    second = path.parent / "second.json"
    second.write_text(json.dumps(original), encoding="utf-8")
    assert cli(*args, "--previous-landing", second)["events"] == []
    assert store._conn.total_changes == before


@pytest.mark.parametrize("change", [
    "no_prior", "lost_file", "direction_report", "key_only", "wrong_key", "changed_merge",
    "new_claim", "duplicate", "missing_result", "oversized", "missing_db", "prior_limit", "ambiguous_prior",
])
def test_unseen_landings_refuse_unverified_history(native_landing, change):
    path, store, _, _, _, _ = native_landing
    old = _merge_round(native_landing, 1)
    new = _merge_round(native_landing, 2)
    prior = sc.read_landing_event(path, REPO, old)
    record = path.parent / "prior.json"
    db = store._conn
    if change == "direction_report":
        prior = {"event": prior["event"], "findings": []}
    elif change == "key_only":
        prior = {"status": "already_seen", "merge_key": prior["merge_key"]}
    elif change == "wrong_key":
        prior["merge_key"] = "0" * 64
    elif change == "changed_merge":
        # Same receipt ID, timestamp, Goal, head and claim, different merge.
        db.execute("UPDATE platform_landing_receipts SET evidence_json=json_set(evidence_json,"
                   "'$.merge_commit',?) WHERE identity=? AND outcome='SUCCEEDED'", ("e" * 40, old))
    elif change == "new_claim":
        db.execute("UPDATE platform_landing_operations SET claim_id='changed' WHERE identity=?", (old,))
    elif change == "duplicate":
        db.execute("INSERT INTO platform_landing_receipts SELECT NULL,identity,operation,claim_id,window_id,"
                   "outcome,evidence_json,created_at FROM platform_landing_receipts "
                   "WHERE identity=? AND outcome='SUCCEEDED'", (new,))
    elif change == "missing_result":
        db.execute("DELETE FROM platform_landing_receipts WHERE identity=?", (new,))
    elif change == "missing_db":
        path = path.parent / "unavailable.db"
    if change != "lost_file":
        data = json.dumps(prior)
        if change == "ambiguous_prior":
            data = '{"merge_key": "other", ' + data[1:]
        record.write_text(data + (" " * 40000 if change == "oversized" else ""), encoding="utf-8")
    previous = [] if change == "no_prior" else [record] * (17 if change == "prior_limit" else 1)
    result = sc.unseen_landings(path, REPO, previous)
    assert result["status"] == "UNKNOWN" and result["events"] == []
    if change == "missing_db":
        assert not path.exists()


def test_unseen_landings_expose_truncation(native_landing, monkeypatch):
    path = native_landing[0]
    monkeypatch.setattr(sc, "MAX_SESSION_LANDINGS", 2)
    old = _merge_round(native_landing, 1)
    prior = path.parent / "prior.json"
    prior.write_text(json.dumps(sc.read_landing_event(path, REPO, old)), encoding="utf-8")
    for number in (2, 3, 4):
        _merge_round(native_landing, number)
    result = sc.unseen_landings(path, REPO, [prior])
    assert result["truncated"] and result["older_states"] == "UNKNOWN"
    assert [event["landing"]["pr_number"] for event in result["events"]] == [4, 3]


@pytest.mark.parametrize("field", ["merge_commit", "main_sha"])
@pytest.mark.parametrize("invalid", [["a"] * 40, "A" * 40, "a" * 39, "g" * 40])
def test_invalid_merge_sha_discards_the_entire_session(native_landing, tmp_path, field, invalid):
    path, store, window, state, github, loop = native_landing
    anchor = _merge_round(native_landing, 1)
    prior = tmp_path / "prior.json"
    prior.write_text(json.dumps(sc.read_landing_event(path, REPO, anchor)), encoding="utf-8")

    identity = state["identity"]
    _settle_merge(window, identity, github, loop, **{field: invalid})
    store.finish_landing_tick(identity, "COMPLETE", "", 0)
    _merge_round(native_landing, 2)  # Valid candidate scanned before the malformed receipt.

    result = sc.unseen_landings(path, REPO, [prior])
    assert result["status"] == "UNKNOWN" and result["events"] == []
    with pytest.raises(sc.ContextError, match="invalid_landing_merge_receipt"):
        sc.read_landing_event(path, REPO, identity)
