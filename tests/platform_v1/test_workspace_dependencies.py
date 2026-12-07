"""Dependency trees in a checked directory are matched without regard to case (#1605)."""
import os
import subprocess

import pytest

from reverse_agent.platform_v1 import workspace_dependencies as wd


@pytest.mark.parametrize("name,expected", [
    ("node_modules", True), ("Node_Modules", True), ("NODE_MODULES", True),
    ("node_modules_backup", False), ("modules", False)])
def test_node_modules_name_ignores_case(name, expected):
    assert wd.is_node_modules(name) is expected


def test_differently_cased_node_modules_is_removed(tmp_path):
    # Separate parents: on a case-insensitive file system these names are one directory.
    for parent, name in (("a", "Node_Modules"), ("b", "NODE_MODULES"), ("c/nested", "node_modules")):
        package = tmp_path / parent / name / "vitest"
        package.mkdir(parents=True)
        (package / "package.json").write_text('{"name":"vitest"}\n', encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.js").write_text("export {};\n", encoding="utf-8")
    (tmp_path / ".git" / "node_modules").mkdir(parents=True)

    assert wd.remove_node_modules(tmp_path) == ["a/Node_Modules", "b/NODE_MODULES", "c/nested/node_modules"]
    assert not (tmp_path / "a" / "Node_Modules").exists()
    assert not (tmp_path / "b" / "NODE_MODULES").exists()
    assert not (tmp_path / "c" / "nested" / "node_modules").exists()
    assert (tmp_path / "src" / "app.js").is_file()
    assert (tmp_path / ".git" / "node_modules").is_dir()
    assert wd.remove_node_modules(tmp_path) == []


def test_a_linked_node_modules_is_unlinked_not_followed(tmp_path):
    shared = tmp_path / "shared"
    (shared / "vitest").mkdir(parents=True)
    (shared / "vitest" / "package.json").write_text('{"name":"vitest"}\n', encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    link = work / "Node_Modules"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(shared)], check=True, capture_output=True)
    else:
        link.symlink_to(shared, target_is_directory=True)
    assert wd.remove_node_modules(work) == ["Node_Modules"]
    assert not os.path.lexists(link)
    assert (shared / "vitest" / "package.json").is_file()
