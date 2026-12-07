"""Stage 4 E1: native-baseline economic benchmark runner (#1925).

Each task is a merged change frozen at its first parent. Every arm gets the same
snapshot (a fresh single-commit repository, so no future history leaks), the same
task text, the same visible test paths and the same timeout. The PR's own test
files at the merge commit are the hidden verifier: no arm sees them, and they are
copied over the workspace only after the arm has finished.

Arms run here are the native ones (``codex``, ``claude``). The Nerelan arms are
submitted through the production host and recorded into the same row shape with
``record``. Usage that a CLI does not report stays ``None``, never 0.

    python scripts/econ_bench.py prepare --task T1 --arm codex
    python scripts/econ_bench.py run --task T1 --arm codex
    python scripts/econ_bench.py verify --task T1 --arm codex
    python scripts/econ_bench.py report
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / "benchmarks" / "econ" / "tasks.json"
BENCH_HOME = Path(os.environ.get("NERELAN_ECON_HOME", "D:/nerelan-econ"))
TIMEOUT_SECONDS = 45 * 60
USAGE_KEYS = ("input_units", "cache_read_units", "cache_write_units", "output_units", "reasoning_units")

ARMS = {
    "codex": {"executor": "codex", "model": "gpt-6.1-sol"},
    "claude": {"executor": "claude_code", "model": "sonnet"},
    "claude-opus": {"executor": "claude_code", "model": "opus"},
    # The untouched base: the hidden verifier must fail here, or the task does not discriminate.
    "null": {"executor": "none", "model": None},
    # Nerelan arms: prepared and verified here, run through the production host (``record``).
    "nerelan": {"executor": "host", "model": None},
}


def load_tasks(path: Path = TASKS) -> dict[str, dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {task["id"]: task for task in data["tasks"]}


def git(*args: str, cwd: Path, data: bytes | None = None) -> bytes:
    return subprocess.run(["git", *args], cwd=cwd, input=data, capture_output=True, check=True).stdout


def task_prompt(task: Mapping[str, Any]) -> str:
    tests = " ".join(task["visible_tests"])
    return (
        "You are working in a Python repository (the current directory).\n\n"
        f"## Task\n\n{task['statement'].strip()}\n\n"
        "## Rules\n\n"
        "- Implement the change in the product code and add or update focused tests.\n"
        f"- Relevant existing test files: {tests}. Run them with `python -m pytest {tests} -q`.\n"
        "- Do not commit, push or create branches. Do not edit unrelated files.\n"
        "- Finish with a short summary of what you changed."
    )


def arm_dir(task_id: str, arm: str) -> Path:
    return BENCH_HOME / "runs" / task_id / arm


def prepare(task: Mapping[str, Any], arm: str) -> Path:
    base = git("rev-parse", task["merge"] + "^1", cwd=ROOT).decode().strip()
    target = arm_dir(task["id"], arm)
    if target.exists():
        raise SystemExit(f"{target} exists; remove it to re-run")
    repo = target / "repo"
    repo.mkdir(parents=True)
    archive = git("archive", "--format=tar", base, cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(repo, filter="data")
    for args in (("init", "-q"), ("add", "-A"), ("-c", "user.name=bench", "-c", "user.email=bench@localhost",
                                                  "commit", "-q", "-m", "frozen base")):
        git(*args, cwd=repo)
    hidden = BENCH_HOME / "hidden" / task["id"]
    if not hidden.exists():
        for rel in task["hidden_tests"]:
            out = hidden / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(git("show", f"{task['merge']}:{rel}", cwd=ROOT))
    (target / "meta.json").write_text(json.dumps({"task": task["id"], "arm": arm, "base": base,
                                                  "prompt": task_prompt(task)}, indent=2), encoding="utf-8")
    return repo


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def codex_usage(lines: Iterable[str]) -> dict[str, Any]:
    """Sum ``turn.completed`` usage from ``codex exec --json``; absent fields stay None."""
    totals: dict[str, int | None] = {key: None for key in USAGE_KEYS}
    turns = 0
    mapping = {"input_tokens": "input_units", "cached_input_tokens": "cache_read_units",
               "output_tokens": "output_units", "reasoning_output_tokens": "reasoning_units"}
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "turn.completed":
            continue
        usage = event.get("usage")
        if not isinstance(usage, dict):
            continue
        turns += 1
        for source, key in mapping.items():
            value = _int(usage.get(source))
            if value is not None:
                totals[key] = (totals[key] or 0) + value
    # Codex reports input including the cached part; keep uncached input separately.
    if totals["input_units"] is not None and totals["cache_read_units"] is not None:
        totals["input_units"] -= totals["cache_read_units"]
    return {"usage": totals, "turns": turns, "list_price_usd": None}


def claude_usage(document: Mapping[str, Any]) -> dict[str, Any]:
    usage = document.get("usage") if isinstance(document.get("usage"), dict) else {}
    totals = {"input_units": _int(usage.get("input_tokens")),
              "cache_read_units": _int(usage.get("cache_read_input_tokens")),
              "cache_write_units": _int(usage.get("cache_creation_input_tokens")),
              "output_units": _int(usage.get("output_tokens")),
              # Thinking tokens are part of output_tokens; reported separately when present.
              "reasoning_units": _int((usage.get("output_tokens_details") or {}).get("thinking_tokens"))}
    price = document.get("total_cost_usd")
    return {"usage": totals, "turns": _int(document.get("num_turns")),
            "list_price_usd": price if isinstance(price, (int, float)) and not isinstance(price, bool) else None,
            "is_error": bool(document.get("is_error"))}


def quota_snapshot(executor: str) -> dict[str, Any] | None:
    try:
        sys.path.insert(0, str(ROOT))
        from reverse_agent.model_access import subscription_quota as sq
        state = sq.codex_quota() if executor == "codex" else sq.claude_quota(None)
        return {"observed_at": state.get("observed_at"), "state": state.get("state"),
                "windows": [{k: w.get(k) for k in ("window", "used_percent", "resets_at")}
                            for w in state.get("windows") or []]}
    except Exception as exc:  # noqa: BLE001 - quota is evidence, never a blocker
        return {"error": type(exc).__name__}


def run(task: Mapping[str, Any], arm: str) -> dict[str, Any]:
    spec = ARMS[arm]
    target = arm_dir(task["id"], arm)
    repo = target / "repo"
    prompt = task_prompt(task)
    before = quota_snapshot(spec["executor"])
    started = time.time()
    if spec["executor"] == "codex":
        command = ["codex", "exec", "--json", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
                   "-s", "workspace-write", "-m", spec["model"], "-C", str(repo),
                   # The same overrides Nerelan's codex executor uses, so both arms get one sandbox.
                   "-c", 'approval_policy="never"', "-c", 'model_provider="openai"',
                   *(["-c", 'windows.sandbox="elevated"'] if os.name == "nt" else []), "-"]
    else:
        command = ["claude", "-p", "--output-format", "json", "--model", spec["model"],
                   "--no-session-persistence", "--permission-mode", "acceptEdits",
                   "--allowedTools", "Read", "Edit", "Write", "Glob", "Grep",
                   "Bash(python -m pytest:*)", "Bash(python:*)", "Bash(git diff:*)", "Bash(git status:*)"]
    try:
        proc = subprocess.run(command, cwd=repo, input=prompt.encode(), capture_output=True,
                              timeout=TIMEOUT_SECONDS)
        stdout, code, timed_out = proc.stdout.decode("utf-8", "replace"), proc.returncode, False
        stderr = proc.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as exc:
        stdout = (exc.stdout or b"").decode("utf-8", "replace")
        stderr, code, timed_out = (exc.stderr or b"").decode("utf-8", "replace"), None, True
    wall = time.time() - started
    (target / "stdout.txt").write_text(stdout, encoding="utf-8")
    (target / "stderr.txt").write_text(stderr[-20000:], encoding="utf-8")
    if spec["executor"] == "codex":
        parsed = codex_usage(stdout.splitlines())
    else:
        try:
            parsed = claude_usage(json.loads(stdout))
        except ValueError:
            parsed = {"usage": {key: None for key in USAGE_KEYS}, "turns": None, "list_price_usd": None}
    row = {"task": task["id"], "arm": arm, "executor": spec["executor"], "model": spec["model"],
           "exit_code": code, "timed_out": timed_out, "wall_seconds": round(wall, 1),
           "quota_before": before, "quota_after": quota_snapshot(spec["executor"]), **parsed}
    (target / "run.json").write_text(json.dumps(row, indent=2), encoding="utf-8")
    return row


_SUMMARY = re.compile(r"(\d+) (passed|failed|error|errors)")


def pytest_counts(output: str) -> dict[str, int]:
    counts = {"passed": 0, "failed": 0, "error": 0}
    tail = output.strip().splitlines()[-1] if output.strip() else ""
    for number, word in _SUMMARY.findall(tail):
        counts["error" if word.startswith("error") else word] += int(number)
    return counts


def verify(task: Mapping[str, Any], arm: str) -> dict[str, Any]:
    target = arm_dir(task["id"], arm)
    repo = target / "repo"
    git("add", "-A", cwd=repo)
    diff_stat = git("diff", "--cached", "--shortstat", cwd=repo).decode().strip()
    changed = git("diff", "--cached", "--name-only", cwd=repo).decode().split()
    (target / "arm.diff").write_bytes(git("diff", "--cached", cwd=repo))
    hidden = BENCH_HOME / "hidden" / task["id"]
    for rel in task["hidden_tests"]:
        shutil.copyfile(hidden / rel, repo / rel)
    started = time.time()
    proc = subprocess.run([sys.executable, "-m", "pytest", *task["hidden_tests"], "-q", "-p", "no:cacheprovider"],
                          cwd=repo, capture_output=True, timeout=1800)
    output = proc.stdout.decode("utf-8", "replace")
    (target / "verify.txt").write_text(output[-40000:], encoding="utf-8")
    result = {"task": task["id"], "arm": arm, "hidden_pass": proc.returncode == 0,
              "counts": pytest_counts(output), "verify_seconds": round(time.time() - started, 1),
              "diff_stat": diff_stat, "changed_files": changed,
              "touched_product": any(not path.startswith("tests/") for path in changed)}
    (target / "verify.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def record(task_id: str, arm: str, document: Mapping[str, Any]) -> None:
    """Store a row produced elsewhere (the Nerelan arms) next to the native rows."""
    target = arm_dir(task_id, arm)
    target.mkdir(parents=True, exist_ok=True)
    (target / "run.json").write_text(json.dumps({"task": task_id, "arm": arm, **document}, indent=2),
                                     encoding="utf-8")


def report() -> list[dict[str, Any]]:
    rows = []
    for run_file in sorted((BENCH_HOME / "runs").glob("*/*/run.json")):
        row = json.loads(run_file.read_text(encoding="utf-8"))
        verify_file = run_file.with_name("verify.json")
        row["verify"] = json.loads(verify_file.read_text(encoding="utf-8")) if verify_file.exists() else None
        rows.append(row)
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=["prepare", "run", "verify", "all", "report"])
    parser.add_argument("--task")
    parser.add_argument("--arm", choices=sorted(ARMS))
    args = parser.parse_args(argv)
    if args.action == "report":
        print(json.dumps(report(), indent=2))
        return 0
    task = load_tasks()[args.task]
    if args.action in ("prepare", "all"):
        print(prepare(task, args.arm))
    if args.action in ("run", "all"):
        print(json.dumps(run(task, args.arm), indent=2))
    if args.action in ("verify", "all"):
        print(json.dumps(verify(task, args.arm), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
