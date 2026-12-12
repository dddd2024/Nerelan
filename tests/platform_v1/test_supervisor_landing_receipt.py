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


def _settle_merge(window, identity, github, loop):
    claim = loop.claim(identity, "merge", window_id=window.id)
    assert claim
    github.outcome = "SUCCEEDED"
    github.overrides = {"merge_commit": MERGE, "main_sha": OBSERVED_MAIN}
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
