"""Check the blocking platform reports and their complement against a full collection."""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

from scripts.ci_test_summary import render_summary


PLATFORM_SHARDS = 4
PARTS = [(f"platform-{i}", i, PLATFORM_SHARDS) for i in range(PLATFORM_SHARDS)] + [("remaining", 0, 1)]
# A few parameter IDs include the collection time or an object's address. Keep
# parameter positions distinct even when two timestamps have the same shape.
_VOLATILE = re.compile(r"(?<=object at )0x[0-9a-fA-F]+(?=>)|\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?\+00:00")


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def _run() -> dict[str, str]:
    return {
        "head": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "run": os.environ["GITHUB_RUN_ID"],
        "attempt": os.environ["GITHUB_RUN_ATTEMPT"],
    }


def pytest_addoption(parser):
    parser.addoption("--nerelan-inventory", type=Path, required=True)


def pytest_collection_finish(session):
    """Record the final selection without modifying pytest's selection or JUnit."""
    # Match the installed pytest 8 JUnit writer, including parameter escaping.
    from _pytest.junitxml import bin_xml_escape, mangle_test_address

    config = session.config
    shard = config.getoption("ci_shard", default=None)
    cases = []
    platform = []
    for item in session.items:
        node = item.nodeid
        spec = getattr(item, "callspec", None)
        dynamic = spec is not None and _VOLATILE.search(spec.id)
        if dynamic:
            node = (_VOLATILE.sub("<dynamic>", node), sorted(spec.indices.items()))
        names = mangle_test_address(item.nodeid)
        xml = (".".join(names[:-1]), bin_xml_escape(names[-1]))
        # Raw JUnit names must match their own process, including dynamic IDs.
        # Across processes compare exact names for all non-dynamic cases too.
        cases.append((_digest(node), None if shard is None and dynamic else _digest(xml)))
        if shard is None and item.nodeid.startswith("tests/platform_v1/"):
            platform.append(cases[-1][0])
    data = {
        **_run(),
        "shard": shard,
        "total": config.getoption("ci_shard_total", default=1),
        "cases": cases,
    }
    if shard is None:
        # Also prevent a missing blocking test from being "covered" by the nonblocking job.
        data["platform"] = _digest(sorted(platform))
    config.getoption("nerelan_inventory").write_text(json.dumps(data), encoding="utf-8")


def _inventory(path: Path, run: dict[str, str], shard: int | None, total: int):
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError("invalid inventory")
    rows = data.pop("cases")
    platform = data.pop("platform") if shard is None else None
    expected = {**run, "shard": shard, "total": total}
    if data != expected or type(data["shard"]) is not type(shard) or type(data["total"]) is not int:
        raise ValueError("wrong commit, run, attempt or shard")
    if not isinstance(rows, list) or not rows:
        raise ValueError("empty selection")
    result = {}
    for row in rows:
        if not isinstance(row, list) or len(row) != 2:
            raise ValueError("invalid test identity")
        node, xml = row
        for key in ([node] if shard is None and xml is None else row):
            if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{64}", key):
                raise ValueError("invalid identity digest")
        if node in result:
            raise ValueError("duplicate test identity")
        result[node] = xml
    return result, platform


def _suite(path: Path, expected: dict[str, str | None]) -> ET.Element:
    root = ET.parse(path).getroot()
    if root.tag != "testsuites" or len(root) != 1 or root[0].tag != "testsuite":
        raise ValueError("invalid pytest JUnit structure")
    suite = root[0]
    cases = suite.findall("testcase")
    actual = Counter(_digest((c.attrib["classname"], c.attrib["name"])) for c in cases)
    if (actual != Counter(expected.values()) or len(actual) != len(cases)
            or len(root.findall(".//testcase")) != len(cases)):
        raise ValueError("missing, duplicate or unexpected JUnit cases")
    counts = {"tests": len(cases)}
    for field, tag in (("failures", "failure"), ("errors", "error"), ("skipped", "skipped")):
        counts[field] = len(suite.findall("testcase/" + tag))
        if len(root.findall(".//" + tag)) != counts[field]:
            raise ValueError("unexpected outcome outside a testcase")
    if any(int(suite.attrib[k]) != v for k, v in counts.items()):
        raise ValueError("JUnit counters disagree with case outcomes")
    return suite


def aggregate(reference: Path, directory: Path, report: Path, *, original=False) -> tuple[bool, list[str]]:
    run = _run()
    expected, expected_platform = _inventory(reference, run, None, 1)
    parts = [(str(i), i, 2) for i in range(2)] if original else PARTS
    prefix = "shard" if original else "part"
    folders = [directory / f"repository-diagnostic-{prefix}-{run['attempt']}-{name}" for name, _, _ in parts]
    if set(directory.iterdir()) != set(folders):
        raise ValueError("missing or unexpected shard")
    combined = ET.Element("testsuites")
    seen: set[str] = set()
    platform: set[str] = set()
    reported: set[str | None] = set()
    exits = []
    failed = False
    for (name, index, total), folder in zip(parts, folders, strict=True):
        selected, _ = _inventory(folder / "inventory.json", run, index, total)
        if seen.intersection(selected) or reported.intersection(selected.values()):
            raise ValueError("overlapping shard selections")
        if any(node not in expected or expected[node] not in (None, xml) for node, xml in selected.items()):
            raise ValueError("unexpected test or changed JUnit identity")
        seen.update(selected)
        if total == PLATFORM_SHARDS:
            platform.update(selected)
        reported.update(selected.values())
        suite = _suite(folder / "ci-diagnostic.xml", selected)
        code = (folder / "pytest-exit.txt").read_text(encoding="ascii").strip()
        if not re.fullmatch(r"0|[1-9][0-9]{0,2}", code):
            raise ValueError("invalid pytest exit code")
        exits.append(code)
        print(f"- {name} · {len(selected)} tests · pytest exit {code}")
        problems = int(suite.attrib["failures"]) + int(suite.attrib["errors"])
        if code != "0" and not problems:
            raise ValueError("nonzero pytest exit without recorded test failures")
        failed |= bool(problems)
        combined.append(suite)
    if seen != expected.keys():
        raise ValueError("combined selection differs from the unsharded collection")
    if not original and _digest(sorted(platform)) != expected_platform:
        raise ValueError("blocking platform selection differs from the unsharded collection")
    print(f"- Matched all {len(seen)} test identities exactly once · {_digest(sorted(seen))}\n")
    ET.ElementTree(combined).write(report, encoding="utf-8", xml_declaration=True)
    ran_tests = any(int(s.attrib["tests"]) > int(s.attrib["skipped"]) for s in combined)
    return not failed and ran_tests, exits


def main(reference: Path, directory: Path, report: Path, *, original=False) -> int:
    try:
        passed, exits = aggregate(reference, directory, report, original=original)
    except (OSError, ValueError, KeyError, TypeError, ET.ParseError, subprocess.CalledProcessError) as exc:
        print(f"**Diagnostic validation failed ({type(exc).__name__}). Test success is unproven.**")
        print(exc, file=sys.stderr)
        return 1
    exit_text = exits[0] if len(set(exits)) == 1 else ", ".join(exits)
    print(render_summary(report, exit_text, slowest=5))
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("complete=true", file=output)
            print(f"passed={str(passed).lower()}", file=output)
    return 0 if passed else 1


if __name__ == "__main__":
    original = sys.argv[1:2] == ["--original"]
    raise SystemExit(main(*(Path(arg) for arg in sys.argv[2 if original else 1:]), original=original))
