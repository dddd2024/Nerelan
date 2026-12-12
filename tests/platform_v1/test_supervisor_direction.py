from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import sqlite3

import pytest

from scripts import supervisor_context
from scripts import supervisor_direction as checkpoint


NOW = datetime(2026, 12, 12, 6, tzinfo=timezone.utc)
PAST = "2026-12-12T05:01:00Z"
EARLIER = "2026-12-12T04:01:00Z"
RUN_HEAD = "a" * 40
DEPLOYED = "b" * 40
OLDER_DEPLOYMENT = "c" * 40
GOAL_ID = "goal-1"


def source(ref="retained:fixture", stamp=PAST):
    return {"ref": ref, "observed_at": stamp}


def scope(subject, outcome, artifact=RUN_HEAD, *, revision=None, authority=None):
    return {"subject": subject, "outcome": outcome, "artifact_sha": artifact,
            "goal_id": GOAL_ID if revision is not None else None, "goal_revision": revision, "authority_sha": authority}


def case(target, *, claim=False, coverage="CHECKED", decisions=(), activity="Execution completed"):
    return {
        "scope": target, "claim": source("retained:recorded-acceptance-claim", EARLIER) if claim else None,
        "coverage": {"state": coverage, "source": source()} if coverage else None,
        "decisions": list(decisions), "activity": [{"source": source(), "description": activity}],
    }


def verdict(target, decision="ACCEPT", stamp=PAST):
    return {"scope": target, "decision": decision, "source": source(stamp=stamp)}


def report(lines, *, event="merge", previous=frozenset(), direction_sha="d" * 64):
    return checkpoint.build_report({"event": {"kind": event, "source": source()}, "lines": lines},
                                   repository={"main_sha": DEPLOYED, "direction_sha256": direction_sha},
                                   taskstore={}, now=NOW, previous_fingerprints=previous)


def result(report, line):
    return report["work_lines"][line]["cases"][0]["outcome_status"]


def test_run_history_merge_and_review_do_not_prove_the_undeployed_desktop_workflow():
    target = scope("pr-2028-runs", "production_workflow", authority=DEPLOYED)
    reviewed = verdict(scope("pr-2028-runs", "independent_delivery"))
    older = verdict(scope("pr-2028-runs", "production_workflow", authority=OLDER_DEPLOYMENT))
    actual = report({"daily_use": [case(target, decisions=[reviewed, older], activity="Exact Run UI patch merged")]})
    assert result(actual, "daily_use") == "OBSERVED_ONLY"
    assert not actual["findings"]

    claim = report({"daily_use": [case(target, claim=True, decisions=[reviewed, older])]})
    assert result(claim, "daily_use") == "OUTCOME_UNPROVEN"
    assert claim["new_findings"][0]["scope"] == target
    assert len(claim["findings"]) == 1


def test_hidden_pass_with_exact_review_reject_does_not_prove_benchmark_acceptance():
    target = scope("nerelan-t1", "independent_delivery", "a" * 64)
    rejected = verdict(target, "REJECT")
    claimed = report({"economics": [case(target, claim=True, coverage=None, decisions=[rejected],
                                        activity="136 of 136 frozen verifier checks passed")]})
    assert result(claimed, "economics") == "OUTCOME_UNPROVEN"
    truthful = report({"economics": [case(target, decisions=[rejected], activity="Hidden pass, exact review REJECT")]})
    assert result(truthful, "economics") == "OBSERVED_ONLY"
    assert not truthful["findings"]


def test_proven_authenticated_local_workflow_requires_exact_artifact_authority_and_revision():
    target = scope("local-git-approval", "production_workflow", revision=2, authority=DEPLOYED)
    control = report({"daily_use": [case(target, claim=True, decisions=[verdict(target)])]})
    assert result(control, "daily_use") == "PROVEN"
    assert not control["findings"]

    for key, changed in (("artifact_sha", "8" * 40), ("goal_revision", 1), ("authority_sha", OLDER_DEPLOYMENT)):
        different = {**target, key: changed}
        drift = report({"daily_use": [case(target, claim=True, decisions=[verdict(different)])]})
        assert result(drift, "daily_use") == "OUTCOME_UNPROVEN"


@pytest.mark.parametrize("coverage", [None, "UNAVAILABLE"])
def test_absent_coverage_stays_unknown_without_fabricating_a_rejection(coverage):
    target = scope("pr-2020", "resource_route")
    actual = report({"resources": [case(target, claim=True, coverage=coverage)]})
    assert result(actual, "resources") == "UNKNOWN"
    assert not actual["findings"]
    assert actual["work_lines"]["reuse"]["evidence_coverage"] == "UNKNOWN"
    assert tuple(actual["work_lines"]) == tuple(checkpoint.WORK_LINES)


def test_unidentified_artifact_or_earlier_coverage_never_emits_a_finding():
    target = scope("t2-arm", "benchmark_comparison", None)
    incomplete = case(target, claim=True)
    assert result(report({"economics": [incomplete]}), "economics") == "UNKNOWN"
    incomplete["scope"]["artifact_sha"] = RUN_HEAD
    incomplete["coverage"]["source"]["observed_at"] = "2026-12-12T03:01:00Z"
    assert result(report({"economics": [incomplete]}), "economics") == "UNKNOWN"


def ordered(fact, record, decided_at, authority="retained:verified-review-stream"):
    return {**fact, "order": {"authority": authority, "record": record, "decided_at": decided_at}}


def test_reading_an_old_accept_later_does_not_override_a_new_reject():
    target = scope("pr-2028-runs", "production_workflow", authority=DEPLOYED)
    previous = ordered(verdict(target, "ACCEPT"), "retained:old-accept", "2026-12-12T03:00:00Z")
    current = ordered(verdict(target, "REJECT", stamp=EARLIER), "retained:new-reject", "2026-12-12T04:00:00Z")
    for decisions in ([previous, current], [current, previous]):
        outcome = report({"daily_use": [case(target, claim=True, decisions=decisions)]})
        assert result(outcome, "daily_use") == "OUTCOME_UNPROVEN"
        assert len(outcome["findings"]) == 1
    restored = ordered(verdict(target), "retained:new-accept", "2026-12-12T04:40:00Z")
    assert result(report({"daily_use": [case(target, claim=True, decisions=[current, restored])]}),
                  "daily_use") == "PROVEN"


@pytest.mark.parametrize("ordering", ["missing", "one_missing", "streams", "equal", "inconsistent_record"])
def test_conflicting_verdicts_without_comparable_authority_order_are_unknown(ordering):
    target = scope("round-37", "scientific_acceptance")
    rejected = verdict(target, "REJECT", stamp=EARLIER)
    accepted = verdict(target)
    if ordering != "missing":
        rejected = ordered(rejected, "retained:first", "2026-12-12T03:00:00Z")
    if ordering == "streams":
        accepted = ordered(accepted, "retained:second", EARLIER, "retained:another-stream")
    elif ordering == "equal":
        accepted = ordered(accepted, "retained:second", "2026-12-12T03:00:00Z")
    elif ordering == "inconsistent_record":
        accepted = ordered(accepted, "retained:first", EARLIER)
    conflict = report({"research": [case(target, claim=True, decisions=[rejected, accepted])]})
    assert result(conflict, "research") == "UNKNOWN"
    assert conflict["findings"] == []


def test_decision_order_cannot_be_newer_than_its_observation():
    target = scope("pr-2028-runs", "production_workflow", authority=DEPLOYED)
    out_of_order = ordered(verdict(target, stamp=EARLIER), "retained:future", PAST)
    with pytest.raises(ValueError, match="after its observation"):
        report({"daily_use": [case(target, decisions=[out_of_order])]})


def test_duplicate_checkpoint_fingerprint_is_stable_but_retains_the_unresolved_evidence():
    target = scope("r30-object-reuse", "reuse_benefit")
    sample = {"reuse": [case(target, claim=True)]}
    first = report(sample)
    key = first["findings"][0]["fingerprint"]
    replay = report(sample, event="resource_change", previous=frozenset([key]))
    assert replay["findings"] == first["findings"] and not replay["new_findings"]
    changed = deepcopy(sample)
    changed["reuse"][0]["scope"]["artifact_sha"] = "d" * 40
    assert report(changed, previous=frozenset([key]))["new_findings"]
    assert report(sample, previous=frozenset([key]), direction_sha="e" * 64)["new_findings"]
    with pytest.raises(ValueError, match="repeat evidence"):
        report({"reuse": sample["reuse"] * 2})


def test_activity_and_untrusted_reference_are_rejected_as_verdict_inputs():
    target = scope("r30", "independent_delivery")
    with pytest.raises(ValueError, match="only explicit outcome verdicts"):
        report({"research": [case(target, decisions=[verdict(target, "MERGED")])]})
    forged = case(target, claim=True)
    forged["claim"]["ref"] = "https://github.com/dddd2024/Nerelan/issues/1925?access_token=example"
    with pytest.raises(ValueError, match="unknown GitHub source"):
        report({"research": [forged]})


def test_repository_facts_recheck_main_and_hash_the_exact_owner_direction():
    calls = []
    body = "Owner direction. " + "x" * 4100

    def runner(args, _timeout):
        calls.append(args)
        if args[0] == "git":
            value = RUN_HEAD
        elif args[2].endswith("/issues/1925"):
            value = json.dumps({"number": 1925, "body": body, "updated_at": PAST})
        else:
            value = json.dumps({"object": {"sha": RUN_HEAD}})
        return supervisor_context.CommandOutcome(0, value, "", False)

    actual = checkpoint._repository_facts(runner)
    assert ["git", "rev-parse", "refs/remotes/origin/main"] in calls
    assert actual["main_sha"] == RUN_HEAD
    assert actual["direction_sha256"] == hashlib.sha256(body.encode()).hexdigest()
    assert actual["direction_updated_at"] == PAST
    assert all(args[-2:] == ["--method", "GET"] for args in calls if args[0] == "gh")

    def moved(args, timeout):
        if args[0] == "git":
            return supervisor_context.CommandOutcome(0, DEPLOYED, "", False)
        return runner(args, timeout)

    with pytest.raises(supervisor_context.ContextError, match="GitHub main has moved"):
        checkpoint._repository_facts(moved)


def test_taskstore_snapshot_is_read_only_and_metadata_does_not_supply_an_acceptance(tmp_path):
    db_path = tmp_path / "tasks.sqlite3"
    with sqlite3.connect(db_path):
        pass
    before = db_path.read_bytes()
    sidecar = tmp_path / "trusted_host_meta.json"
    sidecar.write_text(json.dumps({"execution_authority_sha": OLDER_DEPLOYMENT, "planning_sha": OLDER_DEPLOYMENT,
                                   "client_ui_ready": True, "unrelated": "not retained"}))
    facts = checkpoint._taskstore_facts(db_path, sidecar, NOW)
    assert facts["health_status"] == "PARTIAL_UNKNOWN"
    assert facts["production_host"] == {
        "source": "retained:trusted_host_meta.json", "observed_at": NOW.isoformat(),
        "execution_authority_sha": OLDER_DEPLOYMENT, "planning_sha": OLDER_DEPLOYMENT,
        "desktop_ready_reported": True,
    }
    assert db_path.read_bytes() == before
