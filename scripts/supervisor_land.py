#!/usr/bin/env python3
"""Scripted review, verdict and landing steps for a supervised PR (#1893).

Every step below was done by hand in rounds 10 and 11 of #1726/#1881, and each
hand repetition produced at least one slip (an unfetched head, consecutive
``Nerelan-Resolved`` lines read as one, a gate not rerun after a late verdict,
a missing ``--preset``, a timeout cutting a slow preflight, ``/tmp`` paths
breaking inside Python on Windows). This script does them the same way every
time. Standard library only; every GitHub write is an explicit command.

    python scripts/supervisor_land.py prepare-review --pr N --out DIR
    python scripts/supervisor_land.py post-verdict --pr N --head SHA \
        --verdict ACCEPT|REJECT --operation ID --body-file F
    python scripts/supervisor_land.py post-resolution --pr N --resolved SHA... --body-file F
    python scripts/supervisor_land.py land --pr N --head SHA [--wait-ci]

``prepare-review`` fetches the PR head and ``main``, creates a detached
worktree at the exact head under DIR, writes ``issue.md`` from the PR's
``Closes #`` issue and ``prompt.md`` with the head, the merge-base and the
diff command, and prints JSON with the paths.

``post-verdict`` refuses a sha that is not the PR's live head, then posts one
comment: the operation marker, the body, then the verdict line. It refuses a body containing backticks, ``<`` or quote lines,
as the gate's parser requires.

``post-resolution`` writes each ``Nerelan-Resolved: REJECT <sha>`` as its own
paragraph.

``land`` fetches the head and ``main``, marks a draft Ready, waits for the
required checks only,
reruns a failed ``landing-state-gate`` once if a newer verdict exists, gates on
the parsed ``passed`` field of ``python -m reverse_agent.landing_review verdict``
(never on grep), merges with ``--match-head-commit``, confirms ``main``
advanced to the merge commit, and prints JSON. It never force-pushes, never
bypasses and never pushes to ``main``.

All subprocess output is decoded as UTF-8; files are written only under paths
the caller gives.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

SHA_RE = re.compile(r"[0-9a-fA-F]{40}")
CLOSES_RE = re.compile(r"(?:^|\s)(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)", re.IGNORECASE)
QUOTE_LINE_RE = re.compile(r">")
DEFAULT_TIMEOUT = 120
WAIT_CI_TIMEOUT = 1800
GATE = "landing-state-gate"


class LandError(RuntimeError):
    """A step refused or failed; the message is the whole report."""


def run(argv: list[str], *, timeout: int = DEFAULT_TIMEOUT, ok_codes: tuple[int, ...] = (0,)) -> str:
    """One subprocess call, UTF-8 decoded, errors raised with stderr, never shell."""
    try:
        result = subprocess.run(argv, shell=False, check=False, capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise LandError(f"timed out after {timeout}s: {' '.join(argv[:3])}") from None
    except OSError:
        raise LandError(f"executable unavailable: {argv[0]}") from None
    stdout = result.stdout.decode("utf-8", errors="replace")
    if result.returncode not in ok_codes:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()[:500]
        raise LandError(f"{' '.join(argv[:3])} failed ({result.returncode}): {stderr}")
    return stdout


def gh_json(*args: str, timeout: int = DEFAULT_TIMEOUT, ok_codes: tuple[int, ...] = (0,)) -> object:
    try:
        return json.loads(run(["gh", *args], timeout=timeout, ok_codes=ok_codes))
    except ValueError:
        raise LandError(f"gh returned invalid JSON: {' '.join(args[:3])}") from None


def check_sha(head: str) -> str:
    if not SHA_RE.fullmatch(head or ""):
        raise LandError(f"not a 40-hex sha: {head!r}")
    return head.lower()


def write(path: Path, text: str) -> None:
    """Write UTF-8, LF line endings, only ever under a path the caller gave."""
    path.write_text(text, encoding="utf-8", newline="\n")


def repository() -> str:
    found = gh_json("repo", "view", "--json", "nameWithOwner")
    name = found.get("nameWithOwner") if isinstance(found, dict) else None
    if not isinstance(name, str) or "/" not in name:
        raise LandError("could not resolve the repository name")
    return name


def pull_request(number: int) -> dict:
    found = gh_json("pr", "view", str(number), "--json",
                    "number,title,body,headRefOid,isDraft,state,url")
    if not isinstance(found, dict) or not isinstance(found.get("headRefOid"), str):
        raise LandError(f"could not read PR #{number}")
    return found


def fetch_head_and_main(number: int, head: str) -> None:
    run(["git", "fetch", "origin", "main"])
    run(["git", "fetch", "origin", f"pull/{number}/head"])
    found = run(["git", "rev-parse", "FETCH_HEAD"]).strip()
    if found.lower() != head:
        raise LandError(f"fetched head {found} is not the expected {head}")


# --- prepare-review -----------------------------------------------------------

PROMPT_TEMPLATE = """Review PR #{number} ({title}).

Head: {head}
Merge-base with main: {base}

Diff command (run inside the worktree):

    git diff {base}..{head}

The issue this PR closes is in issue.md beside this file. Review against the
issue's Acceptance section; check correctness, the tests it names, and the
scope rules. Do not modify files.
"""


def prepare_review(number: int, out: str) -> dict:
    if not out:
        raise LandError("--out is required")
    pr = pull_request(number)
    head = check_sha(pr["headRefOid"])
    fetch_head_and_main(number, head)
    base = run(["git", "merge-base", "origin/main", head]).strip()
    root = Path(out)
    worktree = root / "worktree"
    run(["git", "worktree", "add", "--detach", str(worktree), head])
    body = pr.get("body") or ""
    issue_path = ""
    match = CLOSES_RE.search(body)
    if match:
        issue_number = int(match.group(1))
        issue = gh_json("issue", "view", str(issue_number), "--json", "number,title,body")
        issue_path = root / "issue.md"
        write(issue_path, f"# Issue #{issue.get('number')}: {issue.get('title')}\n\n"
                          f"{issue.get('body') or ''}\n")
    prompt_path = root / "prompt.md"
    write(prompt_path, PROMPT_TEMPLATE.format(number=number, title=pr.get("title") or "",
                                              head=head, base=base))
    return {"ok": True, "pr": number, "head": head, "base": base,
            "worktree": str(worktree), "issue": str(issue_path) if issue_path else "",
            "prompt": str(prompt_path)}


# --- comments -----------------------------------------------------------------

def read_body(body_file: str) -> str:
    try:
        return Path(body_file).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise LandError(f"cannot read --body-file {body_file}: {exc}") from None


def refuse_gate_markup(body: str) -> None:
    """The gate's parser reads only plain entries: no backticks, ``~~~``, ``<``, or quote lines."""
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    if "`" in text or "~~~" in text or "<" in text or QUOTE_LINE_RE.search(text):
        raise LandError("body contains a backtick, '~~~', '<' or a quote line; the gate's "
                        "parser reads only plain text")


def post_comment(number: int, body: str) -> None:
    run(["gh", "pr", "comment", str(number), "--body", body])


def post_verdict(number: int, head: str, verdict: str, operation: str, body_file: str) -> dict:
    head = check_sha(head)
    # A verdict names one sha; a mistyped or stale one is accepted by GitHub and then
    # silently ignored by the gate. Only the PR's live head may be judged here.
    live = str(pull_request(number).get("headRefOid") or "").lower()
    if live != head:
        raise LandError(f"{head} is not the PR's live head {live or '(unknown)'}")
    if verdict not in {"ACCEPT", "REJECT"}:
        raise LandError(f"--verdict must be ACCEPT or REJECT, not {verdict!r}")
    operation = (operation or "").strip()
    if not operation:
        raise LandError("--operation is required")
    body = read_body(body_file)
    refuse_gate_markup(body)
    comment = f"Nerelan-Operation: {operation}\n\n{body.strip()}\n\nNerelan-Review: {verdict} {head}\n"
    post_comment(number, comment)
    return {"ok": True, "pr": number, "verdict": verdict, "head": head, "operation": operation}


def post_resolution(number: int, resolved: list[str], body_file: str) -> dict:
    if not resolved:
        raise LandError("at least one --resolved sha is required")
    shas = [check_sha(sha) for sha in resolved]
    body = read_body(body_file)
    refuse_gate_markup(body)
    # One paragraph per sha: consecutive Nerelan-Resolved lines without blank
    # lines between them are one paragraph and the gate reads neither.
    paragraphs = [f"Nerelan-Resolved: REJECT {sha}" for sha in shas]
    comment = body.strip() + "\n\n" + "\n\n".join(paragraphs) + "\n"
    post_comment(number, comment)
    return {"ok": True, "pr": number, "resolved": shas}


# --- land ---------------------------------------------------------------------

def wait_for_checks(number: int, head: str) -> None:
    deadline = time.monotonic() + WAIT_CI_TIMEOUT
    reran_gate = False
    while True:
        states = [(str(item.get("name", "")), str(item.get("state", "")).upper())
                  for item in checks(number)]
        # The gate job appears only once the PR is Ready; until it is listed, the other
        # required checks passing is not enough.
        if (any(name == GATE for name, _ in states)
                and all(state in {"SUCCESS", "SKIPPED", "NEUTRAL"} for _, state in states)):
            return
        failing = [name for name, state in states if state in {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT"}]
        if any(name != GATE for name in failing):
            raise LandError("required checks failed: " + ", ".join(name for name in failing if name != GATE))
        if GATE in failing:
            if reran_gate:
                raise LandError(f"{GATE} failed again after the single rerun; not retrying further")
            rerun_failed_gate_once(number, head)
            reran_gate = True
            continue
        if time.monotonic() >= deadline:
            raise LandError(f"checks still pending after {WAIT_CI_TIMEOUT}s")
        time.sleep(15)


def checks(number: int) -> list[dict]:
    # Only the ruleset's required checks gate a merge; a failing advisory check
    # (repository-diagnostic) must not stop a landing the gate allows.
    found = gh_json("pr", "checks", str(number), "--required",
                    "--json", "name,state,link,startedAt,completedAt",
                    ok_codes=(0, 1, 8))
    return [item for item in found if isinstance(item, dict)] if isinstance(found, list) else []


def latest_verdict_at(number: int, head: str) -> str:
    """The newest created_at of a plain ACCEPT/REJECT verdict line for this head."""
    found = gh_json("pr", "view", str(number), "--json", "comments")
    newest = ""
    for item in (found.get("comments") or []) if isinstance(found, dict) else []:
        if not isinstance(item, dict):
            continue
        body = str(item.get("body") or "").replace("\r\n", "\n").replace("\r", "\n")
        for line in body.split("\n"):
            match = re.fullmatch(r" {0,3}Nerelan-Review:[ \t]*(?:ACCEPT|REJECT)[ \t]+"
                                 r"([0-9a-fA-F]{40})[ \t]*", line)
            if match and match.group(1).lower() == head:
                newest = max(newest, str(item.get("createdAt") or ""))
    return newest


def rerun_failed_gate_once(number: int, head: str) -> None:
    """Rerun a failed landing-state-gate once if a verdict newer than that run exists."""
    gate = next((item for item in checks(number) if item.get("name") == GATE), None)
    if gate is None:
        return  # the gate may still be queued; wait_for_checks sees it
    if str(gate.get("state", "")).upper() not in {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED"}:
        return
    verdict_at = latest_verdict_at(number, head)
    started = str(gate.get("startedAt") or gate.get("completedAt") or "")
    if not verdict_at or verdict_at <= started:
        raise LandError(f"{GATE} failed and no newer verdict exists: {gate.get('link', '')}")
    link = str(gate.get("link") or "")
    match = re.search(r"/actions/runs/(\d+)", link)
    if not match:
        raise LandError(f"{GATE} failed but its run id is unknown: {link}")
    prior_attempt = (
        str(gate.get("state", "")).upper(),
        str(gate.get("startedAt") or ""),
        str(gate.get("completedAt") or ""),
        link,
    )
    run(["gh", "run", "rerun", match.group(1), "--failed"])
    deadline = time.monotonic() + WAIT_CI_TIMEOUT
    while True:
        again = next((item for item in checks(number) if item.get("name") == GATE), None)
        state = str((again or {}).get("state", "")).upper()
        if state in {"SUCCESS", "SKIPPED", "NEUTRAL"}:
            return
        if state in {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED"}:
            current_attempt = (
                state,
                str((again or {}).get("startedAt") or ""),
                str((again or {}).get("completedAt") or ""),
                str((again or {}).get("link") or ""),
            )
            if current_attempt != prior_attempt:
                raise LandError(f"{GATE} failed again after the single rerun; not retrying further")
        if time.monotonic() >= deadline:
            raise LandError(f"{GATE} still pending after {WAIT_CI_TIMEOUT}s")
        time.sleep(15)


def verdict_passed(repo: str, number: int, head: str) -> dict:
    output = run([sys.executable, "-m", "reverse_agent.landing_review", "verdict",
                        "--repository", repo, "--pr", str(number), "--head", head,
                        "--auth-source", "gh"], timeout=300)
    try:
        result = json.loads(output)
    except ValueError:
        raise LandError("landing_review verdict returned invalid JSON") from None
    if not isinstance(result, dict) or type(result.get("passed")) is not bool:
        raise LandError("landing_review verdict JSON has no boolean 'passed' field")
    return result


def land(number: int, head: str, wait_ci: bool) -> dict:
    head = check_sha(head)
    repo = repository()
    fetch_head_and_main(number, head)
    before = run(["git", "rev-parse", "origin/main"]).strip()
    pr = pull_request(number)
    if pr.get("headRefOid", "").lower() != head:
        raise LandError(f"the PR's live head {pr.get('headRefOid')} is not {head}")
    if pr.get("isDraft"):
        run(["gh", "pr", "ready", str(number)])
    if wait_ci:
        wait_for_checks(number, head)
    else:
        rerun_failed_gate_once(number, head)
    verdict = verdict_passed(repo, number, head)
    if not verdict["passed"]:
        raise LandError(f"verdict gate refused the merge: {verdict.get('reason', '')}")
    run(["gh", "pr", "merge", str(number), "--merge", "--match-head-commit", head], timeout=300)
    run(["git", "fetch", "origin", "main"])
    after = run(["git", "rev-parse", "origin/main"]).strip()
    if after == before:
        raise LandError("main did not advance after the merge")
    parents = run(["git", "show", "-s", "--format=%P", after]).split()
    if head not in [parent.lower() for parent in parents]:
        raise LandError(f"main advanced to {after}, which is not the merge of {head}")
    return {"ok": True, "pr": number, "head": head, "merge_commit": after,
            "verdict": verdict.get("reason", "")}


# --- command line ---------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="supervisor_land", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare-review")
    prepare.add_argument("--pr", type=int, required=True)
    prepare.add_argument("--out", required=True)
    verdict_cmd = sub.add_parser("post-verdict")
    verdict_cmd.add_argument("--pr", type=int, required=True)
    verdict_cmd.add_argument("--head", required=True)
    verdict_cmd.add_argument("--verdict", required=True, choices=("ACCEPT", "REJECT"))
    verdict_cmd.add_argument("--operation", required=True)
    verdict_cmd.add_argument("--body-file", required=True)
    resolution = sub.add_parser("post-resolution")
    resolution.add_argument("--pr", type=int, required=True)
    resolution.add_argument("--resolved", action="append", required=True)
    resolution.add_argument("--body-file", required=True)
    land_cmd = sub.add_parser("land")
    land_cmd.add_argument("--pr", type=int, required=True)
    land_cmd.add_argument("--head", required=True)
    land_cmd.add_argument("--wait-ci", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare-review":
            result = prepare_review(args.pr, args.out)
        elif args.command == "post-verdict":
            result = post_verdict(args.pr, args.head, args.verdict, args.operation, args.body_file)
        elif args.command == "post-resolution":
            result = post_resolution(args.pr, args.resolved, args.body_file)
        else:
            result = land(args.pr, args.head, args.wait_ci)
    except LandError as exc:
        print(json.dumps({"ok": False, "command": args.command, "error": str(exc)},
                         ensure_ascii=False, indent=1))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
