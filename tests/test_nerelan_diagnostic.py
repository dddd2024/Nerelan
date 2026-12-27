"""Offline integration and negative controls for the two diagnostic workers."""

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
    """Three independent pytest processes, the real selector and the real JUnit writer."""
    tmp = tmp_path_factory.mktemp("diagnostic")
    source = tmp / "tests"
    source.mkdir()
    (source / "test_a.py").write_text(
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
    (source / "test_b.py").write_text(
        """import pytest

@pytest.mark.parametrize("value", [object(), "a::b<&>"], ids=repr)
def test_param(value):
    assert value

@pytest.mark.skip(reason="control")
def test_skipped():
    pass
""", encoding="utf-8")
    env = dict(os.environ, GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="1",
               PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTEST_ADDOPTS", None)
    for shard in (None, 0, 1):
        command = [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                   "--rootdir", str(tmp), "-m", "not installed_opencode", "-p", "scripts.nerelan_diagnostic"]
        if shard is None:
            command += ["--collect-only", f"--nerelan-inventory={tmp / 'expected.json'}"]
        else:
            folder = tmp / "parts" / f"repository-diagnostic-shard-1-{shard}"
            folder.mkdir(parents=True)
            command += ["-p", "tests.ci_shard_plugin", f"--ci-shard={shard}", "--ci-shard-total=2",
                        f"--nerelan-inventory={folder / 'inventory.json'}", f"--junitxml={folder / 'ci-diagnostic.xml'}"]
        result = subprocess.run([*command, str(source)], cwd=ROOT, env=env,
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
    assert "Matched all 5 test identities exactly once" in text
    assert "Selected tests passed" in text and "### Slowest tests" in text
    assert all(path.read_bytes() == before for path, before in originals.items())
    combined = ET.parse(report)
    assert len(combined.findall("testsuite")) == 2
    assert len(list(combined.iter("testcase"))) == 5
    assert len(list(combined.iter("skipped"))) == 1
    assert "test_excluded" not in report.read_text(encoding="utf-8")
    assert (report.parent / "outputs").read_text().splitlines() == ["complete=true", "passed=true"]


@pytest.mark.parametrize("fault", [
    "missing-shard", "extra-shard", "missing-xml", "bad-xml", "missing-inventory",
    "missing-exit", "nonzero-exit", "invalid-exit", "head", "run", "attempt", "shard",
    "duplicate", "overlap", "lost-case", "wrong-case", "duplicate-xml", "wrong-counter", "hidden-failure",
])
def test_incomplete_or_mismatched_reports_never_pass(package, fault, capsys):
    ref, parts, report = package
    first, second = sorted(parts.iterdir())
    xml = first / "ci-diagnostic.xml"
    status = first / "pytest-exit.txt"
    inventory = first / "inventory.json"
    if fault == "missing-shard":
        first.rename(parts.parent / "outside")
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


@pytest.mark.parametrize("kind,code", [("failure", "1"), ("error", "0")])
def test_complete_but_failing_suite_retains_failure_without_success(package, capsys, kind, code):
    ref, parts, report = package
    shard = sorted(parts.iterdir())[0]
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
