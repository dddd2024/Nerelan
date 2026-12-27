"""Historical receipts must carry the same identity used by saved-version export."""
import json
from types import SimpleNamespace

import pytest

from test_task_diff import change

from reverse_agent.platform_v1.local_versions import _delivery_receipt
from reverse_agent.platform_v1.repository_workspace import RepositoryWorkspaceError
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.window_report import _goal_acceptance_basis


@pytest.mark.parametrize("case", [
    "empty", "syntax", "wrong_task", "wrong_repo", "wrong_ref", "wrong_value",
    "bad_base", "bad_saved", "null_sha", "missing_base", "same_commit", "valid_early", "valid_offline",
])
def test_historical_identity(tmp_path, case):
    store = TaskStore(tmp_path / "history.db")
    try:
        task = store.create_task(title="Old save", repository="local/demo",
                                 executor_kind="deterministic_fixture")
        store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
        branch, value = "nerelan/history", "a" * 40
        doc = dict(goal_id="g", task_id=task.id, repository=task.repository, branch=branch,
                   commit_sha=value, base_sha="b" * 40, changed_files=["app.py"],
                   patch_path="demo.patch", manifest_path="demo.manifest.json", validations=[])
        if case == "empty":
            doc = {}
        elif case == "wrong_task":
            doc["task_id"] = "different"
        elif case == "wrong_repo":
            doc["repository"] = "local/another"
        elif case == "wrong_ref":
            doc["branch"] = "nerelan/different"
        elif case == "wrong_value":
            value = "c" * 40
        elif case == "bad_base":
            doc["base_sha"] = "broken"
        elif case == "bad_saved":
            value = doc["commit_sha"] = "bad"
        elif case == "null_sha":
            doc["base_sha"] = "0" * 40
        elif case == "missing_base":
            del doc["base_sha"]
        elif case == "same_commit":
            doc["base_sha"] = value
        elif case == "valid_offline":
            doc["first_version"] = True
        store._conn.execute(
            "INSERT INTO task_evidence (id,task_id,category,label,value,status,detail,raw_json_digest) "
            "VALUES ('legacy',?,'LocalDelivery',?,?,'DELIVERED',?,'')",
            (task.id, branch, value, "{" if case == "syntax" else json.dumps(doc)))
        store.add_evidence(task.id, category="ValidationCommand", label="fixture", value="rc=0", status="PASSED")
        before = store._conn.total_changes
        store._conn.execute("PRAGMA query_only=ON")
        loaded = store.get_task(task.id)
        valid = case.startswith("valid_")
        assert store.local_delivery_state(loaded) == ("LEGACY" if valid else "UNKNOWN")
        categories = [e["category"] for e in loaded.evidence_refs]
        assert ("LocalDelivery" in categories) == valid and "ValidationCommand" in categories
        basis = _goal_acceptance_basis(store, SimpleNamespace(id="g", status="COMPLETED", revision=1),
            [dict(active=True, task_id=task.id, goal_revision=1, status=loaded.status)])
        assert (basis == "local_delivery") == valid
        if valid:
            assert _delivery_receipt(loaded) == doc
        else:
            with pytest.raises(RepositoryWorkspaceError):
                _delivery_receipt(loaded)
        assert store._conn.total_changes == before
    finally:
        store._conn.close()


def test_valid_looking_history_requires_actual_parent_before_export(change, tmp_path):
    from reverse_agent.platform_v1.local_versions import _saved_version, export_local_version
    from test_project_versions import deliver

    store, tid, registry, root, repo, project = change
    sha = deliver(store, tid, root, repo, project, tmp_path / "saved")
    store._conn.execute("DELETE FROM task_evidence WHERE task_id=? AND category IN "
                        "('LocalDeliveryIntent','RefObservation','LocalDeliveryResolution')", (tid,))
    task = store.get_task(tid)
    assert store.local_delivery_state(task) == "LEGACY"
    assert _saved_version(task, registry, "saved")[1] == sha
    store._conn.execute("UPDATE task_evidence SET detail=json_set(detail,'$.base_sha',?) "
                        "WHERE task_id=? AND category='LocalDelivery'", ("e" * 40, tid))
    with pytest.raises(RepositoryWorkspaceError, match="local_version_unavailable"):
        export_local_version(store.get_task(tid), registry, "saved", lambda _: pytest.fail("picker"))
