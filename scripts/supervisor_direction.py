"""Read-only shadow checkpoint for Stage 4 outcomes (#1729 Path A, #1925).

Run as python -m scripts.supervisor_direction --evidence packet.json. A caller
supplies a bounded event and reviewed source facts from the existing TaskStore,
GitHub, and retained receipts. The checkpoint reconciles these facts. It never
treats free text, a test pass, or an execution status as an acceptance claim.
Pass --evidence - for an event packet on stdin, or --previous report.json
to suppress repeat notifications while retaining unresolved findings.

Packets have event {kind, source} and lines keyed by WORK_LINES. Each line
contains cases with scope, claim, coverage, decisions and activity. A source
is a ref and UTC observed_at. Scope names the subject, outcome criterion,
artifact hash, Goal id/revision and deployed authority when applicable.
Pass null for unknown scope components, an unobserved claim, or unobserved
coverage. CHECKED coverage means the caller inspected the target's proof
sources. ACCEPT/REJECT facts may carry order {authority, record, decided_at}
verified by the caller against the immutable decision record. Conflicting
facts require one comparable authority stream; the observation timestamp
never orders decisions. The CLI does not assign or publish verdicts.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any
from urllib.parse import urlsplit

from reverse_agent.platform_v1.health_audit import run_health_audit
from scripts import supervisor_context


REPOSITORY = "dddd2024/Nerelan"
TRACKING_ISSUE = 1925
WORK_LINES = {
    "economics": (1925, 1987, 1267, 1304),
    "resources": (1956, 2017, 1947),
    "daily_use": (1269, 1199),
    "reuse": (1726, 1729, 252, 379),
    "research": (1191,),
}
EVENT_KINDS = frozenset({"task", "merge", "failure", "goal_revision", "resume", "resource_change", "manual"})
OUTCOMES = frozenset({"independent_delivery", "production_workflow", "benchmark_comparison",
                      "resource_route", "reuse_benefit", "scientific_acceptance"})
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_MAX_INPUT_BYTES = 128 * 1024
_SCOPE_KEYS = frozenset({"subject", "outcome", "artifact_sha", "goal_id", "goal_revision", "authority_sha"})


def _object(raw: Any, keys: set[str] | frozenset[str], name: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != keys:
        raise ValueError(f"invalid {name} fields")
    return raw


def _text(raw: Any, name: str) -> str:
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 500 or not raw.isprintable():
        raise ValueError(f"invalid {name}")
    return raw


def _stamp(raw: Any) -> datetime:
    stamp = datetime.fromisoformat(_text(raw, "observed_at").replace("Z", "+00:00"))
    if stamp.utcoffset() != timezone.utc.utcoffset(None):
        raise ValueError("observed_at must use UTC")
    return stamp


def _evidence_ref(raw: Any) -> str:
    ref = _text(raw, "source reference")
    parsed = urlsplit(ref)
    if parsed.scheme == "https":
        if parsed.netloc != "github.com" or not parsed.path.startswith(f"/{REPOSITORY}/") or parsed.query:
            raise ValueError("unknown GitHub source reference")
    elif parsed.scheme not in {"retained", "taskstore"} or not parsed.path or parsed.netloc or parsed.query:
        raise ValueError("unknown local source reference")
    return ref


def _source(raw: Any, now: datetime) -> dict[str, Any]:
    source = _object(raw, {"ref", "observed_at"}, "source")
    _evidence_ref(source["ref"])
    if _stamp(source["observed_at"]) > now:
        raise ValueError("source is dated after the checkpoint")
    return source


def _sha(raw: Any, *, git_only: bool = False) -> str:
    if not isinstance(raw, str) or not _SHA.fullmatch(raw) or (git_only and len(raw) != 40):
        raise ValueError("invalid evidence hash")
    return raw


def _scope(raw: Any, *, exact: bool = False) -> dict[str, Any]:
    scope = _object(raw, _SCOPE_KEYS, "scope")
    _text(scope["subject"], "subject")
    if scope["outcome"] not in OUTCOMES:
        raise ValueError("unknown outcome kind")
    if exact or scope["artifact_sha"] is not None:
        _sha(scope["artifact_sha"])
    if scope["authority_sha"] is not None or (exact and scope["outcome"] == "production_workflow"):
        _sha(scope["authority_sha"], git_only=True)
    if scope["goal_id"] is not None:
        _text(scope["goal_id"], "goal id")
        revision = scope["goal_revision"]
        if (exact or revision is not None) and (type(revision) is not int or revision < 1):
            raise ValueError("a Goal scope requires a positive exact revision")
    elif scope["goal_revision"] is not None:
        raise ValueError("a revision requires a Goal id")
    return scope


def _items(raw: Any, *, maximum: int) -> list[Any]:
    if not isinstance(raw, list) or len(raw) > maximum:
        raise ValueError("invalid evidence list size")
    return raw


def _digest(raw: Any) -> str:
    return hashlib.sha256(json.dumps(raw, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


_DecisionOrder = tuple[str, str, datetime]


def _decision_order(raw: Any, observed_at: datetime) -> _DecisionOrder | None:
    if raw is None:
        return None
    order = _object(raw, {"authority", "record", "decided_at"}, "decision order")
    decided_at = _stamp(order["decided_at"])
    if decided_at > observed_at:
        raise ValueError("decision is dated after its observation")
    return _evidence_ref(order["authority"]), _evidence_ref(order["record"]), decided_at


def _effective_decision(matching: list[tuple[str, _DecisionOrder | None]]) -> str | None:
    decisions = {decision for decision, _ in matching}
    if len(decisions) <= 1:
        return next(iter(decisions), None)

    authorities = set()
    records: dict[str, tuple[datetime, str]] = {}
    for decision, order in matching:
        if order is None:
            return "UNKNOWN"
        authority, record, decided_at = order
        authorities.add(authority)
        if records.setdefault(record, (decided_at, decision)) != (decided_at, decision):
            return "UNKNOWN"
    if len(authorities) != 1:
        return "UNKNOWN"
    latest = max(decided_at for decided_at, _ in records.values())
    latest_decisions = {decision for decided_at, decision in records.values() if decided_at == latest}
    return latest_decisions.pop() if len(latest_decisions) == 1 else "UNKNOWN"


def _observed_case(raw: Any, now: datetime) -> dict[str, Any]:
    case = _object(raw, {"scope", "claim", "coverage", "decisions", "activity"}, "case")
    claim = case["claim"]
    scope = _scope(case["scope"])
    exact = (scope["artifact_sha"] is not None and (scope["goal_id"] is None or scope["goal_revision"] is not None)
             and (scope["outcome"] != "production_workflow" or scope["authority_sha"] is not None))
    if claim is not None:
        _source(claim, now)
    coverage = case["coverage"]
    if coverage is not None:
        _object(coverage, {"state", "source"}, "coverage")
        if coverage["state"] not in {"CHECKED", "UNAVAILABLE"}:
            raise ValueError("unknown coverage state")
        _source(coverage["source"], now)
    matching: list[tuple[str, _DecisionOrder | None]] = []
    for fact in _items(case["decisions"], maximum=8):
        keys = {"scope", "decision", "source"}
        if isinstance(fact, dict) and "order" in fact:
            keys.add("order")
        _object(fact, keys, "decision")
        if fact["decision"] not in {"ACCEPT", "REJECT"}:
            raise ValueError("only explicit outcome verdicts belong in decisions")
        decision_scope = _scope(fact["scope"], exact=True)
        source = _source(fact["source"], now)
        order = _decision_order(fact.get("order"), _stamp(source["observed_at"]))
        if decision_scope == scope:
            matching.append((fact["decision"], order))
    for fact in _items(case["activity"], maximum=8):
        _object(fact, {"description", "source"}, "activity")
        _text(fact["description"], "activity description")
        _source(fact["source"], now)

    decision = _effective_decision(matching)
    if decision == "ACCEPT":
        outcome = "PROVEN"
    elif decision == "UNKNOWN":
        outcome = "UNKNOWN"
    elif claim is not None and exact and (decision == "REJECT" or (coverage and coverage["state"] == "CHECKED"
            and _stamp(coverage["source"]["observed_at"]) >= _stamp(claim["observed_at"]))):
        outcome = "OUTCOME_UNPROVEN"
    elif claim is not None or (coverage and coverage["state"] == "UNAVAILABLE"):
        outcome = "UNKNOWN"
    else:
        outcome = "OBSERVED_ONLY" if case["activity"] or case["decisions"] else "UNKNOWN"
    return {**case, "outcome_status": outcome}


def build_report(packet: Any, *, repository: dict[str, Any], taskstore: dict[str, Any],
                 now: datetime, previous_fingerprints: frozenset[str] = frozenset()) -> dict[str, Any]:
    """Evaluate one bounded shadow snapshot, without mutating the supplied evidence."""
    packet = _object(packet, {"event", "lines"}, "packet")
    event = _object(packet["event"], {"kind", "source"}, "event")
    if event["kind"] not in EVENT_KINDS:
        raise ValueError("unknown checkpoint event kind")
    _source(event["source"], now)
    if not isinstance(packet["lines"], dict) or set(packet["lines"]) - WORK_LINES.keys():
        raise ValueError("unknown work line")
    rows, findings, new_findings = {}, [], []
    for line, issues in WORK_LINES.items():
        cases = [_observed_case(case, now) for case in _items(packet["lines"].get(line, []), maximum=12)]
        if len({_digest(case["scope"]) for case in cases}) != len(cases):
            raise ValueError("repeat evidence belongs in the same work line case")
        rows[line] = {"owner_issues": issues, "evidence_coverage": "SUPPLIED" if cases else "UNKNOWN",
                      "cases": cases}
        for case in cases:
            if case["outcome_status"] != "OUTCOME_UNPROVEN":
                continue
            key = _digest([repository["direction_sha256"], line, case["scope"], "OUTCOME_UNPROVEN"])
            finding = {"fingerprint": key, "kind": "OUTCOME_UNPROVEN", "line": line,
                       "scope": case["scope"], "claim": case["claim"]}
            findings.append(finding)
            if key not in previous_fingerprints:
                new_findings.append(finding)

    return {
        "schema_version": 1,
        "observed_at": now.isoformat(),
        "repository": repository,
        "taskstore": taskstore,
        "event": event,
        "work_lines": rows,
        "findings": findings,
        "new_findings": new_findings,
    }


def _read_json(path: Path, *, maximum: int = _MAX_INPUT_BYTES) -> Any:
    if path == Path("-"):
        content = sys.stdin.buffer.read(maximum + 1)
    else:
        with path.open("rb") as stream:
            content = stream.read(maximum + 1)
    if len(content) > maximum:
        raise ValueError("checkpoint input exceeds its size bound")
    return json.loads(content.decode("utf-8-sig"))


def _repository_facts(runner: supervisor_context.CommandRunner) -> dict[str, Any]:
    source = f"https://github.com/{REPOSITORY}/issues/{TRACKING_ISSUE}"
    main = supervisor_context._gh_main_sha_required(REPOSITORY, runner)
    local = supervisor_context._git_branch_sha_required("main", runner)
    if main != local:
        raise supervisor_context.ContextError("GitHub main has moved ahead of local origin/main")
    outcome = supervisor_context.run_gh(
        ["api", f"repos/{REPOSITORY}/issues/{TRACKING_ISSUE}", "--method", "GET"], runner,
    )
    if not outcome.ok:
        raise supervisor_context.ContextError("could not read Stage 4 direction from GitHub")
    issue = supervisor_context._parse_json_object_required(outcome.stdout, "Stage 4 issue")
    if issue.get("number") != TRACKING_ISSUE or not isinstance(issue.get("body"), str) or not issue["body"].strip():
        raise supervisor_context.ContextError("missing Stage 4 direction body")
    _stamp(issue.get("updated_at"))
    if supervisor_context._gh_main_sha_required(REPOSITORY, runner) != main:
        raise supervisor_context.ContextError("GitHub main changed during the checkpoint")
    return {"name": REPOSITORY, "main_sha": main, "direction_ref": source,
            "direction_updated_at": issue["updated_at"],
            "direction_sha256": hashlib.sha256(issue["body"].encode("utf-8")).hexdigest()}


def _taskstore_facts(db: Path | None, host_meta: Path | None, now: datetime) -> dict[str, Any]:
    facts: dict[str, Any] = {"health_status": "UNKNOWN", "invariants": {}, "production_host": "UNKNOWN"}
    if db is not None:
        try:
            audit = run_health_audit(db, now=now)
        except (OSError, sqlite3.Error, ValueError):
            pass
        else:
            facts.update(source="taskstore:health_audit", health_status=audit["overall_status"],
                         observed_at=audit["generated_at"],
                         invariants={item["id"]: item["status"] for item in audit["invariants"]})
    if host_meta is not None:
        try:
            host = _read_json(host_meta)
            facts["production_host"] = {
                "source": "retained:trusted_host_meta.json",
                "observed_at": now.isoformat(),
                "execution_authority_sha": _sha(host["execution_authority_sha"], git_only=True),
                "planning_sha": _sha(host["planning_sha"], git_only=True),
                "desktop_ready_reported": host["client_ui_ready"] is True,
            }
        except (KeyError, OSError, TypeError, ValueError):
            pass
    return facts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", required=True, type=Path, help="Checkpoint packet, or - for stdin")
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--db", type=Path, help="Existing TaskStore opened read-only")
    parser.add_argument("--host-meta", type=Path, help="Existing trusted host metadata")
    args = parser.parse_args(argv)
    try:
        previous = _read_json(args.previous, maximum=4 * _MAX_INPUT_BYTES) if args.previous else {"findings": []}
        fingerprints = frozenset(fact["fingerprint"] for fact in previous["findings"])
        repository = _repository_facts(supervisor_context.default_runner)
        now = datetime.now(timezone.utc)
        taskstore = _taskstore_facts(args.db, args.host_meta, now)
        report = build_report(_read_json(args.evidence), repository=repository, taskstore=taskstore,
                              now=now, previous_fingerprints=fingerprints)
    except (OSError, KeyError, TypeError, ValueError, supervisor_context.ContextError) as exc:
        print(f"direction checkpoint unavailable: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
