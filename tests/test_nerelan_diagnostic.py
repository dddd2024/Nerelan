"""Offline integration and negative controls for the platform reports and complement."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from scripts import nerelan_diagnostic as diagnostic


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def collected(tmp_path_factory):
    """Use the real selector and JUnit writer in six independent pytest processes."""
    tmp = tmp_path_factory.mktemp("diagnostic")
    source = tmp / "tests"
    platform = source / "platform_v1"
    platform.mkdir(parents=True)
    (platform / "test_a.py").write_text(
        """import pytest
from datetime import datetime, timedelta, timezone

now = datetime.now(timezone.utc)
@pytest.mark.parametrize("stamp", [(now + timedelta(hours=h)).isoformat() for h in (-2, 2)])
def test_times(stamp):
    assert stamp

@pytest.mark.installed_opencode
def test_excluded():
    pytest.fail("must remain excluded")
""", encoding="utf-8")
    (platform / "test_b.py").write_text(
        """import pytest

@pytest.mark.parametrize("value", [object(), "a::b<&>"], ids=repr)
def test_param(value):
    assert value
""", encoding="utf-8")
    for name in ("test_c.py", "test_d.py"):
        (platform / name).write_text("def test_first(): pass\ndef test_second(): pass\n", encoding="utf-8")
    # Keep the similarly named sibling in the complement, including its module fixture.
    (source / "platform_v1_extra").mkdir()
    (source / "platform_v1_extra" / "test_remaining.py").write_text(
        """import pytest

@pytest.fixture(scope="module")
def events():
    return []

def test_before(events):
    events.append("before")

def test_after(events):
    assert events == ["before"]

@pytest.mark.skip(reason="control")
def test_skipped():
    pass
""", encoding="utf-8")
    env = dict(os.environ, GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="1",
               PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTEST_ADDOPTS", None)
    for name, shard, total in [("reference", None, 1), *diagnostic.PARTS]:
        command = [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                   "--rootdir", str(tmp), "-p", "scripts.nerelan_diagnostic"]
        target = source
        if shard is None:
            command += ["--collect-only", "-m", "not installed_opencode", f"--nerelan-inventory={tmp / 'expected.json'}"]
        else:
            folder = tmp / "parts" / f"repository-diagnostic-part-1-{name}"
            folder.mkdir(parents=True)
            if name == "remaining":
                command += ["-m", "not installed_opencode", "--deselect=tests/platform_v1/"]
            else:
                target = platform
                command += ["--deselect=tests/platform_v1/test_a.py::test_excluded"]
            command += ["-p", "tests.ci_shard_plugin", f"--ci-shard={shard}", f"--ci-shard-total={total}",
                        f"--nerelan-inventory={folder / 'inventory.json'}", f"--junitxml={folder / 'ci-diagnostic.xml'}"]
        result = subprocess.run([*command, str(target)], cwd=ROOT, env=env,
                                capture_output=True, text=True, timeout=45)
        assert result.returncode == 0, result.stdout + result.stderr
        if shard is not None:
            (folder / "pytest-exit.txt").write_text(str(result.returncode), encoding="ascii")
    return tmp


@pytest.fixture
def package(collected, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    reference = tmp_path / "expected.json"
    shutil.copyfile(collected / "expected.json", reference)
    parts = shutil.copytree(collected / "parts", tmp_path / "parts")
    return reference, parts, tmp_path / "merged.xml"


def test_real_shards_cover_independent_selection_once(package, capsys):
    ref, parts, report = package
    originals = {p: p.read_bytes() for p in parts.glob("*/*.xml")}
    assert diagnostic.main(ref, parts, report) == 0
    text = capsys.readouterr().out
    assert "Matched all 11 test identities exactly once" in text
    assert "Selected tests passed" in text and "### Slowest tests" in text
    assert all(path.read_bytes() == before for path, before in originals.items())
    combined = ET.parse(report)
    assert [len(s.findall("testcase")) for s in combined.findall("testsuite")] == [2, 2, 2, 2, 3]
    assert [c.get("name") for c in combined.findall("testsuite")[-1].findall("testcase")] == [
        "test_before", "test_after", "test_skipped",
    ]
    assert len(list(combined.iter("skipped"))) == 1
    assert "test_excluded" not in report.read_text(encoding="utf-8")
    assert (report.parent / "outputs").read_text().splitlines() == ["complete=true", "passed=true"]


@pytest.mark.parametrize("fault", [
    "missing-shard", "extra-shard", "missing-xml", "bad-xml", "missing-inventory",
    "missing-exit", "nonzero-exit", "invalid-exit", "head", "run", "attempt", "shard",
    "duplicate", "overlap", "lost-case", "wrong-case", "duplicate-xml", "wrong-counter", "hidden-failure",
    "missing-remaining", "wrong-total", "swapped-roles", "wrong-platform",
])
def test_incomplete_or_mismatched_reports_never_pass(package, fault, capsys):
    ref, parts, report = package
    first, second, _, _, remaining = sorted(parts.iterdir())
    xml = first / "ci-diagnostic.xml"
    status = first / "pytest-exit.txt"
    inventory = first / "inventory.json"
    if fault == "missing-shard":
        first.rename(parts.parent / "outside")
    elif fault == "missing-remaining":
        remaining.rename(parts.parent / "outside")
    elif fault == "wrong-total":
        path = remaining / "inventory.json"
        data = json.loads(path.read_bytes())
        data["total"] = 4
        path.write_text(json.dumps(data), encoding="utf-8")
    elif fault == "swapped-roles":
        # The combined set, counts and JUnit identities are unchanged, but one
        # blocking file would now only be covered by a nonblocking execution.
        other = remaining / "inventory.json"
        left, right = json.loads(inventory.read_bytes()), json.loads(other.read_bytes())
        left["cases"], right["cases"] = right["cases"], left["cases"]
        inventory.write_text(json.dumps(left), encoding="utf-8")
        other.write_text(json.dumps(right), encoding="utf-8")
        raw = xml.read_bytes()
        shutil.copyfile(remaining / xml.name, xml)
        (remaining / xml.name).write_bytes(raw)
    elif fault == "wrong-platform":
        data = json.loads(ref.read_bytes())
        data["platform"] = "0" * 64
        ref.write_text(json.dumps(data), encoding="utf-8")
    elif fault == "extra-shard":
        (parts / "duplicate").mkdir()
    elif fault.startswith("missing-"):
        {"missing-exit": status, "missing-xml": xml, "missing-inventory": inventory}[fault].unlink()
    elif fault == "bad-xml":
        xml.write_text("<testsuites>", encoding="utf-8")
    elif fault in ("nonzero-exit", "invalid-exit"):
        status.write_text("2" if fault == "nonzero-exit" else "unknown", encoding="ascii")
    elif fault in ("head", "run", "attempt", "shard", "duplicate", "overlap", "lost-case"):
        path = ref if fault == "lost-case" else inventory
        data = json.loads(path.read_bytes())
        if fault == "duplicate":
            data["cases"].append(data["cases"][0])
        elif fault == "overlap":
            data["cases"] = json.loads((second / "inventory.json").read_bytes())["cases"]
            shutil.copyfile(second / xml.name, xml)
        elif fault == "lost-case":
            data["cases"].append(["0" * 64, "1" * 64])
        else:
            data[fault] = 1 if fault == "shard" else "stale"
        path.write_text(json.dumps(data), encoding="utf-8")
    else:
        tree = ET.parse(xml)
        suite = tree.getroot()[0]
        cases = suite.findall("testcase")
        if fault == "wrong-case":
            cases[0].set("name", "same count but different case")
        elif fault == "duplicate-xml":
            cases[0].attrib.update(cases[1].attrib)
        elif fault == "wrong-counter":
            suite.set("tests", "0")
        elif fault == "hidden-failure":
            ET.SubElement(cases[0], "failure")
        tree.write(xml)
    assert diagnostic.main(ref, parts, report) != 0
    assert "Selected tests passed" not in capsys.readouterr().out
    assert not report.exists()
    assert not (report.parent / "outputs").exists()


@pytest.mark.parametrize("index,kind,code", [(0, "failure", "1"), (0, "error", "0"), (-1, "failure", "1")])
def test_complete_but_failing_suite_retains_failure_without_success(package, capsys, index, kind, code):
    ref, parts, report = package
    shard = sorted(parts.iterdir())[index]
    path = shard / "ci-diagnostic.xml"
    tree = ET.parse(path)
    suite = tree.getroot()[0]
    suite.set(kind + "s", "1")
    ET.SubElement(suite.find("testcase"), kind, message="recorded problem")
    tree.write(path)
    (shard / "pytest-exit.txt").write_text(code, encoding="ascii")
    assert diagnostic.main(ref, parts, report) == 1
    assert "Selected tests passed" not in capsys.readouterr().out
    assert ET.parse(report).find(f".//{kind}").get("message") == "recorded problem"
    assert (report.parent / "outputs").read_text().splitlines() == ["complete=true", "passed=false"]
