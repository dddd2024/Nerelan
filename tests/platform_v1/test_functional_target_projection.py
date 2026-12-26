"""Read-only projection of ordinary, separately scoped pytest results."""
from dataclasses import asdict
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1 import functional_validation as fv
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.task_service import _map_task_to_frontend


TARGETS = ("test_first.py", "test_second.py")


def scoped_result(tmp_path: Path, value: int) -> dict:
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Local check fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("remote", "add", "origin", "https://github.com/owner/sample.git")
    (repo / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    (repo / "app.py").write_text("value = 1\n", encoding="utf-8")
    for name, comparison in zip(TARGETS, (">= 2", "== 2"), strict=True):
        (repo / name).write_text(
            f"from app import value\n\ndef test_result():\n    assert value {comparison}\n", encoding="utf-8",
        )
    git("add", ".")
    git("commit", "-qm", "local functional baseline")
    base = git("rev-parse", "HEAD")
    store = TaskStore(str(tmp_path / "fixture.sqlite3"))
    try:
        task = store.create_task(title="Two scoped checks", repository="owner/sample", executor_kind="opencode")
        goal = SimpleNamespace(id="goal-scoped", revision=1, artifact_digest="a" * 64)
        plan = SimpleNamespace(id="T001", capability="execute_task", validation_checks=tuple(
            {"profile_id": "python_pytest", "working_directory": ".", "targets": [name]} for name in TARGETS
        ))
        fv.freeze_contract(store, task, goal=goal, plan_task=plan, base_commit=base)
        (repo / "app.py").write_text(f"value = {value}\n", encoding="utf-8")
        result = fv.validate_functional(store.get_task(task.id), worktree=repo, base_commit=base,
                                        execution_id="local-check-fixture")
        assert result is not None
        assert result["verified"] == (value == 2), result["reason"]
        key = fv.digest(result)
        store.add_evidence(task.id, category=fv.RESULT_CATEGORY, label=fv.FUNCTIONAL_COMMAND_ID,
                           value=key, status=result["status"], detail=fv.canonical(result), raw_json_digest=key)
        row = asdict(store.get_task(task.id))
    finally:
        store._conn.close()
    # The caller normally binds this after validation. The fixture creates no
    # model session and projects the actual local test-process evidence.
    row.update(status="READY_FOR_REVIEW" if value == 2 else "FAILED",
               execution_id="local-check-fixture", validation_command_id=fv.FUNCTIONAL_COMMAND_ID,
               validation_exit_code=0 if value == 2 else 1, validation_output_digest=key)
    row["frontend_task"] = _map_task_to_frontend(row)
    return row


@pytest.mark.parametrize("value", [2, 3])
def test_scoped_user_checks_keep_their_labels_and_host_status(tmp_path, value):
    row = scoped_result(tmp_path, value)
    proof = row["frontend_task"]["functionalValidation"]
    checks = proof["checks"]
    assert proof["verified"] is (value == 2)
    assert row["frontend_task"]["testStatus"] == ("PASS" if value == 2 else "FAIL")
    assert all(item["working_directory"] == "." for item in checks)
    assert [item["exit_code"] for item in checks] == ([0, 0] if value == 2 else [0, 1])
    assert [item["targets"] for item in checks] == [[target] for target in TARGETS]
    assert all("argv" not in item and "output_tail" not in item for item in checks)
    # Review, context and acceptance consumers keep exactly the old projection.
    ordinary = fv.functional_evidence(row)
    assert ordinary == {**proof, "checks": [
        {key: item for key, item in result.items() if key != "targets"} for result in checks
    ]}
    stale = fv.functional_evidence({**row, "execution_id": "a-new-execution"}, include_check_targets=True)
    assert stale["verified"] is False and not stale.get("checks")
