"""Stage 4 E1: native-baseline economic benchmark runner (#1925).

Each task is a merged change frozen at its first parent. Every arm gets the same
snapshot (a fresh single-commit repository, so no future history leaks), the same
task text, the same visible test paths and the same timeout. The PR's own test
files at the merge commit are the hidden verifier: no arm sees them, and they are
copied over the workspace only after the arm has finished.

Arms run here are the native ones (``codex``, ``claude``). The Nerelan arms require
an authorized isolated host and enter the same row shape through ``record``.
Native T2 run and all are unavailable until a qualified protected launcher can
verify the frozen input and enforce evaluator isolation. Preparation, verification
and historical reporting remain available separately.
Usage that a CLI does not report stays ``None``, never 0.

    python scripts/econ_bench.py prepare --task T1 --arm codex
    python scripts/econ_bench.py run --task T1 --arm codex
    python scripts/econ_bench.py verify --task T1 --arm codex
    python scripts/econ_bench.py prepare --task T2 --arm nerelan-single
    python scripts/econ_bench.py record --task T2 --arm nerelan-single --receipt receipt.json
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
import tempfile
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
    # Preserve the historical undifferentiated arm while separating new host trials.
    "nerelan": {"executor": "host", "model": None},
    "nerelan-single": {"executor": "host", "model": None, "orchestration_mode": "single"},
    "nerelan-multi": {"executor": "host", "model": None, "orchestration_mode": "agent_team"},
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
    # The hidden verifier is never written to disk before the arm has finished (see verify).
    metadata = {"task": task["id"], "arm": arm, "base": base, "prompt": task_prompt(task)}
    mode = ARMS.get(arm, {}).get("orchestration_mode")
    if mode is not None:
        metadata["orchestration_mode"] = mode
    (target / "meta.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    return repo


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def codex_usage(lines: Iterable[str]) -> dict[str, Any]:
    """Sum ``turn.completed`` usage from ``codex exec --json``.

    A counter is known only if every turn reported it: one turn without a figure makes
    the total UNKNOWN (None), never a partial sum that reads as a smaller real number.
    """
    totals: dict[str, int | None] = {key: None for key in USAGE_KEYS}
    reported = {key: 0 for key in USAGE_KEYS}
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
        # Every completed turn counts; one without a usage object leaves all counters short.
        turns += 1
        usage = event.get("usage")
        if not isinstance(usage, dict):
            continue
        for source, key in mapping.items():
            value = _int(usage.get(source))
            if value is not None:
                totals[key] = (totals[key] or 0) + value
                reported[key] += 1
    for key in USAGE_KEYS:
        if not turns or reported[key] != turns:
            totals[key] = None
    # Codex reports input including the cached part. Uncached input is known only when
    # both totals are; the cache-inclusive figure is kept under its own name.
    inclusive = totals["input_units"]
    if inclusive is not None and totals["cache_read_units"] is not None:
        totals["input_units"] = inclusive - totals["cache_read_units"]
    else:
        totals["input_units"] = None
    return {"usage": totals, "input_inclusive_units": inclusive, "turns": turns, "list_price_usd": None}


def claude_result(stdout: str) -> dict[str, Any]:
    """The final ``result`` event of ``--output-format stream-json`` (or a single JSON document)."""
    for line in reversed(stdout.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            return event
    raise ValueError("no result event")


_ABS_PATH = re.compile(r"(?i)(?:[a-z]:[\\/]|\\\\|(?<![\w.])/(?:[a-z]/|home/|users/|tmp/|etc/))[^\s\"'`]*")


def outside_paths(stdout: str, repo: Path) -> list[str]:
    """Absolute paths an arm's commands or tool calls named outside its own repository.

    Isolation is not enforced by an OS sandbox on this host, and the audit is
    incomplete: relative paths and code the arm runs through pytest are not seen. A
    non-empty list marks the row suspect; an empty one proves nothing.
    """
    root = os.path.normcase(os.path.normpath(str(repo)))
    found = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        for match in _ABS_PATH.findall(chr(10).join(_strings(_tool_inputs(event)))):
            path = os.path.normcase(os.path.normpath(match.rstrip(".,;:)]}")))
            if not (path == root or path.startswith(root + os.sep)) and path not in found:
                found.append(path)
    return found


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return []


def _tool_inputs(event: Any) -> list[Any]:
    """Commands and tool inputs only (model prose and tool output are not access)."""
    if not isinstance(event, dict):
        return []
    item = event.get("item")
    if isinstance(item, dict) and item.get("type") == "command_execution":
        return [item.get("command")]
    message = event.get("message")
    if event.get("type") == "assistant" and isinstance(message, dict):
        return [block.get("input") for block in message.get("content") or []
                if isinstance(block, dict) and block.get("type") == "tool_use"]
    return []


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


def _require_native_launcher(task: Mapping[str, Any], arm: str) -> None:
    # #1987: the task identity, not editable workspace metadata, selects protection.
    # The legacy CLI cannot attest the prepared arm/base/tree/prompt or enforce
    # evaluator isolation. Refuse before even reading the account's quota.
    if task["id"].casefold() == "t2" and ARMS[arm]["executor"] in ("codex", "claude_code"):
        raise SystemExit(
            "benchmark_native_protected_launcher_unavailable: T2 requires a qualified launcher "
            "for frozen input verification and evaluator isolation. No native run was started."
        )


def run(task: Mapping[str, Any], arm: str) -> dict[str, Any]:
    spec = ARMS[arm]
    if spec["executor"] not in ("codex", "claude_code"):
        raise SystemExit(f"arm {arm} has no native run: the null arm is never run and host arms run "
                         "through an authorized isolated host (record)")
    _require_native_launcher(task, arm)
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
        # No general shell or interpreter: file tools (confined to the working directory
        # in non-interactive mode), the test runner and read-only git.
        command = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--model", spec["model"],
                   "--no-session-persistence", "--permission-mode", "acceptEdits",
                   "--allowedTools", "Read", "Edit", "Write", "Glob", "Grep",
                   "Bash(python -m pytest:*)", "Bash(git diff:*)", "Bash(git status:*)"]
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
            parsed = claude_usage(claude_result(stdout))
        except ValueError:
            parsed = {"usage": {key: None for key in USAGE_KEYS}, "turns": None, "list_price_usd": None}
    row = {"task": task["id"], "arm": arm, "executor": spec["executor"], "model": spec["model"],
           "exit_code": code, "timed_out": timed_out, "wall_seconds": round(wall, 1),
           "quota_before": before, "quota_after": quota_snapshot(spec["executor"]),
           "isolation": "not_enforced_audited", "outside_paths": outside_paths(stdout, repo), **parsed}
    (target / "run.json").write_text(json.dumps(row, indent=2), encoding="utf-8")
    return row


_SUMMARY = re.compile(r"(\d+) (passed|failed|errors|error|skipped|xfailed|xpassed|deselected)")
# Files that change how pytest collects or runs tests. An arm may not bring its own.
_TEST_INFRASTRUCTURE = re.compile(r"(^|/)(conftest\.py|pytest\.ini|pyproject\.toml|setup\.cfg|tox\.ini|"
                                  r"sitecustomize\.py|usercustomize\.py|[^/]+\.pth)$")


def pytest_counts(output: str) -> dict[str, int]:
    counts = {"passed": 0, "failed": 0, "error": 0, "skipped": 0}
    tail = output.strip().splitlines()[-1] if output.strip() else ""
    for number, word in _SUMMARY.findall(tail):
        key = "error" if word.startswith("error") else word
        if key in counts:
            counts[key] += int(number)
    return counts


def insert_workspace(path: list[str], root: str, site_dirs: Iterable[str]) -> list[str]:
    """Put the workspace after the standard library and before installed packages.

    An arm's module can then never shadow the stdlib, while the workspace's own
    package wins over an installed copy of the same name in site-packages.
    """
    def norm(entry: str) -> str:
        return os.path.normcase(os.path.abspath(entry or "."))
    sites = {norm(entry) for entry in site_dirs}
    index = next((i for i, entry in enumerate(path) if norm(entry) in sites), len(path))
    path.insert(index, root)
    return path


def preload_pytest_plugins() -> list[str]:
    """Import every installed pytest entry-point plugin before the workspace is on the path.

    pytest loads ``pytest11`` entry points inside ``pytest.main()``; by then the workspace
    is importable, so an arm-written module named like a plugin (``pytest_asyncio``,
    ``anyio``) could otherwise register hooks that change the verdict. Once imported here
    from the trusted installation, pytest reuses those modules from ``sys.modules``.
    """
    from importlib.metadata import entry_points
    loaded = []
    for entry in entry_points(group="pytest11"):
        try:
            entry.load()
        except Exception:  # a broken plugin fails the same way for every arm
            continue
        loaded.append(entry.module)
    return loaded


def trusted_pytest_args(plugins: Iterable[str], args: Iterable[str]) -> list[str]:
    """pytest arguments that register exactly the preloaded trusted plugins.

    Autoload is switched off by the caller, so entry-point metadata an arm writes into
    its workspace (a ``*.dist-info/entry_points.txt``) is never discovered.
    """
    explicit: list[str] = []
    for module in dict.fromkeys(plugins):
        explicit += ["-p", module]
    return [*explicit, *args]


# Run pytest from the benchmark interpreter's own installation: -E ignores PYTHON*
# variables and -P keeps the working directory off sys.path, so an arm-written pytest.py,
# _pytest/ or plugin module cannot replace the runner. The workspace joins sys.path only
# after pytest and its entry-point plugins are imported, ahead of site-packages (see
# preload_pytest_plugins and insert_workspace).
_TRUSTED_RUNNER = (
    "import sys, site, pytest; sys.path.insert(0, sys.argv[1]); import econ_bench; sys.path.pop(0); "
    "import os; plugins = econ_bench.preload_pytest_plugins(); "
    "os.environ['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] = '1'; "
    "econ_bench.insert_workspace(sys.path, sys.argv[2], "
    "[*site.getsitepackages(), site.getusersitepackages()]); "
    "sys.exit(pytest.main(econ_bench.trusted_pytest_args(plugins, sys.argv[3:])))"
)


def trusted_pytest_command(repo: Path, tests: Iterable[str]) -> list[str]:
    return [sys.executable, "-E", "-P", "-c", _TRUSTED_RUNNER, str(Path(__file__).resolve().parent), str(repo),
            *tests, "-q", "-p", "no:cacheprovider",
            "--rootdir", str(repo)]


def hidden_passed(returncode: int, counts: Mapping[str, int], reference: Mapping[str, int] | None) -> bool:
    """All verifier tests ran and passed: exactly as many passed as on the reference
    solution, nothing failed, and no more were skipped than there."""
    if returncode != 0 or counts["failed"] or counts["error"] or not counts["passed"]:
        return False
    if reference is None:
        raise ValueError("no reference inventory: the merged solution must be verified first")
    return (counts["skipped"] <= reference.get("skipped", 0)
            and counts["passed"] == reference.get("passed", 0))


def reference_counts(task: Mapping[str, Any]) -> dict[str, int]:
    """The verifier's test inventory, taken from the merged reference solution.

    The untouched base cannot supply it: a verifier that imports a name the base lacks
    fails at collection and reports one error in place of every test it holds.
    """
    target = BENCH_HOME / "reference" / task["id"]
    cached = target / "reference.json"
    if cached.exists():
        stored = json.loads(cached.read_text(encoding="utf-8"))
        # Reuse only an inventory of the same reference and the same verifier files.
        if stored.get("merge") == task["merge"] and stored.get("hidden_tests") == list(task["hidden_tests"]):
            return stored["counts"]
    repo = target / "repo"
    if repo.exists():
        shutil.rmtree(repo)
    repo.mkdir(parents=True)
    archive = git("archive", "--format=tar", task["merge"], cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(repo, filter="data")
    proc = subprocess.run(trusted_pytest_command(repo, task["hidden_tests"]), cwd=repo, capture_output=True,
                          timeout=1800)
    output = proc.stdout.decode("utf-8", "replace")
    counts = pytest_counts(output)
    shutil.rmtree(repo)
    if proc.returncode != 0 or counts["failed"] or counts["error"] or not counts["passed"]:
        (target / "reference.txt").write_text(output[-40000:], encoding="utf-8")
        raise SystemExit(f"the reference solution of {task['id']} does not pass its own verifier")
    cached.write_text(json.dumps({"task": task["id"], "merge": task["merge"],
                                  "hidden_tests": list(task["hidden_tests"]), "counts": counts}, indent=2),
                      encoding="utf-8")
    return counts


def verify(task: Mapping[str, Any], arm: str) -> dict[str, Any]:
    target = arm_dir(task["id"], arm)
    repo = target / "repo"
    # Refuse before touching the workspace: an arm is judged only against a base that
    # demonstrably fails the same verifier.
    baseline = None
    if arm != "null":
        null_file = arm_dir(task["id"], "null") / "verify.json"
        if not null_file.exists():
            raise SystemExit("verify the null arm of this task first")
        null = json.loads(null_file.read_text(encoding="utf-8"))
        if null.get("hidden_pass") is not False or not (null["counts"]["failed"] or null["counts"]["error"]):
            raise SystemExit("task does not discriminate: the untouched base passes its verifier")
        baseline = reference_counts(task)
    git("add", "-A", cwd=repo)
    diff_stat = git("diff", "--cached", "--shortstat", cwd=repo).decode().strip()
    changed = git("diff", "--cached", "--name-only", cwd=repo).decode().split()
    (target / "arm.diff").write_bytes(git("diff", "--cached", cwd=repo))
    # Restore trusted test infrastructure: an arm's conftest.py or pytest config could
    # skip or rewrite the verifier. Such changes are reverted and reported.
    tampered = [path for path in changed if _TEST_INFRASTRUCTURE.search(path)]
    for path in tampered:
        try:
            (repo / path).write_bytes(git("show", f"HEAD:{path}", cwd=repo))
        except subprocess.CalledProcessError:
            (repo / path).unlink(missing_ok=True)
    for rel in task["hidden_tests"]:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_bytes(git("show", f"{task['merge']}:{rel}", cwd=ROOT))
    started = time.time()
    proc = subprocess.run(trusted_pytest_command(repo, task["hidden_tests"]), cwd=repo, capture_output=True,
                          timeout=1800)
    output = proc.stdout.decode("utf-8", "replace")
    (target / "verify.txt").write_text(output[-40000:] + "\n--- stderr ---\n"
                                       + proc.stderr.decode("utf-8", "replace")[-10000:], encoding="utf-8")
    counts = pytest_counts(output)
    if arm == "null":
        # The untouched base must fail the verifier, or the task does not discriminate.
        passed: bool | None = proc.returncode == 0 and not counts["failed"] and not counts["error"]
    else:
        passed = hidden_passed(proc.returncode, counts, baseline)
    result = {"task": task["id"], "arm": arm, "hidden_pass": passed,
              "counts": counts, "reference_counts": baseline, "infrastructure_reverted": tampered,
              "verify_seconds": round(time.time() - started, 1),
              "diff_stat": diff_stat, "changed_files": changed,
              "touched_product": any(not path.startswith("tests/") for path in changed)}
    (target / "verify.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def record(task_id: str, arm: str, document: Mapping[str, Any]) -> None:
    """Import an external host receipt without changing historical rows."""
    identity = {"task": task_id, "arm": arm}
    mode = ARMS.get(arm, {}).get("orchestration_mode")
    if mode is not None:
        if document.get("task") != task_id:
            raise ValueError("Receipt must name the selected task")
        if document.get("orchestration_mode") != mode:
            raise ValueError("Receipt orchestration mode does not match the selected arm")
    if any(key in document and document[key] != expected for key, expected in identity.items()):
        raise ValueError("Receipt identity does not match the selected task and arm")
    row = {**document, **identity}
    rendered = json.dumps(row, indent=2, sort_keys=True, allow_nan=False)
    target = arm_dir(task_id, arm)
    target.mkdir(parents=True, exist_ok=True)
    path = target / "run.json"
    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=".receipt-", suffix=".tmp",
            dir=target, delete=False,
        ) as out:
            staged = Path(out.name)
            out.write(rendered)
            out.flush()
            os.fsync(out.fileno())
        # A reader can see only a complete receipt. The link also makes two
        # concurrent imports contend without replacing either author's record.
        os.link(staged, path)
    except FileExistsError:
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            if json.dumps(existing, indent=2, sort_keys=True, allow_nan=False) == rendered:
                return
        except (OSError, ValueError):
            pass
        raise ValueError(f"Existing receipt differs at {path}") from None
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def _mark_report_receipt_scope(row: dict[str, Any]) -> None:
    # Neither native completed turns nor imported rows inventory an arm's attempts.
    row["usage_scope"] = "reported_receipt"
    row["whole_arm_accounting_coverage"] = "unverified"
    usage = row.get("usage")
    observation_count = row.get("usage_observation_count")
    if isinstance(usage, dict):
        for field, metric in usage.items():
            if not isinstance(metric, dict) or "total" not in metric:
                continue
            projected = {**metric, "total": None}
            unknown = metric.get("unknown_observations")
            # Old summaries used sum([]) for the known subtotal. Keep a numeric
            # zero only when the old record shows at least one observed value.
            if (metric.get("known_total") == 0
                    and not (type(observation_count) is int and type(unknown) is int
                             and 0 <= unknown < observation_count)):
                projected["known_total"] = None
            usage[field] = projected
    if "cash_savings_fraction" in row:
        row["cash_savings_fraction"] = None
    for flag in ("comparable_cash_cost", "general_savings_claim"):
        if flag in row:
            row[flag] = False


def report() -> list[dict[str, Any]]:
    rows = []
    for run_file in sorted((BENCH_HOME / "runs").glob("*/*/run.json")):
        row = json.loads(run_file.read_text(encoding="utf-8"))
        verify_file = run_file.with_name("verify.json")
        row["verify"] = json.loads(verify_file.read_text(encoding="utf-8")) if verify_file.exists() else None
        _mark_report_receipt_scope(row)
        # No OS isolation: an arm can run arbitrary code through the test runner, so the
        # audit can show contamination but never prove its absence.
        row["contamination"] = "suspect" if row.get("outside_paths") else "unverified"
        rows.append(row)
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=["prepare", "run", "verify", "all", "record", "report"])
    parser.add_argument("--task")
    parser.add_argument("--arm", choices=sorted(ARMS))
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args(argv)
    if args.action == "report":
        print(json.dumps(report(), indent=2))
        return 0
    task = load_tasks()[args.task]
    if args.action == "record":
        if not args.receipt or not args.arm or ARMS[args.arm]["executor"] != "host":
            parser.error("record requires a host arm and a JSON receipt")
        try:
            document = json.loads(args.receipt.read_text(encoding="utf-8-sig"))
            if not isinstance(document, dict):
                raise ValueError("Receipt must be a JSON object")
            record(task["id"], args.arm, document)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        return 0
    if args.action == "all":
        _require_native_launcher(task, args.arm)  # Before prepare creates a workspace or runs Git.
    if args.action in ("prepare", "all"):
        print(prepare(task, args.arm))
    if args.action in ("run", "all"):
        print(json.dumps(run(task, args.arm), indent=2))
    if args.action in ("verify", "all"):
        print(json.dumps(verify(task, args.arm), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
