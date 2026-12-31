"""Historical receipts must carry the same identity used by saved-version export."""
import json
from types import SimpleNamespace

import pytest

from test_task_diff import change

from reverse_agent.platform_v1.local_versions import _delivery_receipt, recorded_goal_save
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

def test_recorded_save_only_reports_this_goals_checked_receipt():
    sha = "1" * 40
    first = dict(state="passed", name="打开网页", detail="private text")
    unknown = dict(state="untested", name="使用体验", detail="not yet confirmed")
    doc = dict(goal_id="g", task_id="t", repository="local/tool", branch="nerelan/save",
               commit_sha=sha, base_sha="2" * 40, validation_profile="offline_html")
    row = dict(category="LocalDelivery", value=sha, label="nerelan/save", status="DELIVERED")
    task = SimpleNamespace(id="t", repository="local/tool", status="READY_FOR_REVIEW", evidence_refs=[row])
    for trials in ([], [unknown], [dict(first, state="failed")], [first, {}], [first] * 21):
        row["detail"] = json.dumps(dict(doc, validations=[dict(returncode=0, trials=trials)]))
        assert recorded_goal_save(task, "g") is None
    for result in (1, False, "0"):
        row["detail"] = json.dumps(dict(doc, validations=[dict(returncode=result, trials=[first])]))
        assert recorded_goal_save(task, "g") is None
    row["detail"] = json.dumps(dict(doc, validations=[dict(returncode=0, trials=[first, unknown])]))
    assert recorded_goal_save(task, "wrong") is None
    assert recorded_goal_save(task, "g") == {"commit_sha": sha, "trials": {"passed": 1, "untested": 1}}
    row["detail"] = json.dumps(dict(doc, validation_profile="pytest", validations=[dict(returncode=0)]))
    assert recorded_goal_save(task, "g") == {"commit_sha": sha}
    task.evidence_refs.append(row)
    assert recorded_goal_save(task, "g") is None

def test_goal_and_task_list_use_same_save_without_leaking_receipt_paths():
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.goal_service import GoalService
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    from reverse_agent.platform_v1.task_service import _handler_factory

    store = TaskStore(":memory:")
    try:
        control = PlatformControlStore(store)
        service = GoalService(store=store, control_store=control)
        draft = service.create(dict(objective="Compare names", repository="local/demo", executor_kind="codex",
                                    binding_ref="native", orchestration_mode="single", idempotency_key="summary"))
        goal = service.plan(draft.id, expected_revision=1).goal
        task = store.create_task(title="Compare", repository=goal.repository, executor_kind="codex", binding_ref="native")
        control.link_goal_task(goal.id, goal_revision=goal.revision, plan_task_id="T001",
                               task_id=task.id, dependencies=(), seq=0)
        store._conn.execute("UPDATE platform_goals SET status='COMPLETED' WHERE id=?", (goal.id,))
        store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
        host = _handler_factory(store, ExecutorRouter(), allowed_origin="http://127.0.0.1:4173",
                                control_store=control, goal_service=service)
        handler = host.__new__(host)
        sha = "a" * 40
        doc = dict(goal_id=goal.id, task_id=task.id, repository=task.repository, branch="nerelan/save",
                   commit_sha=sha, base_sha="b" * 40, validations=[dict(returncode=0)], manifest_path="private-path")
        for correct in (False, True):
            row = dict(doc, goal_id=goal.id if correct else "unrelated")
            if not correct:
                store._conn.execute(
                    "INSERT INTO task_evidence (id,task_id,category,label,value,status,detail,raw_json_digest) "
                    "VALUES ('history',?,'LocalDelivery','nerelan/save',?,'DELIVERED',?,'')",
                    (task.id, sha, json.dumps(row)))
            else:
                store._conn.execute("UPDATE task_evidence SET detail=? WHERE task_id=? AND category='LocalDelivery'",
                                    (json.dumps(row), task.id))
            before = store._conn.total_changes
            snapshot = service.timeline_snapshot(goal.id)
            public = handler._task_response(store.get_task(task.id), list_view=True)
            assert public["status"] == "READY_FOR_REVIEW" and not public["evidence"]
            detail = handler._task_response(store.get_task(task.id))
            for result in [detail, public]:
                assert result["frontend_task"].get("savedCommit") == (sha if correct else None)
            assert snapshot["task_links"][0].get("local_save") == ({"commit_sha": sha} if correct else None)
            assert "private-path" not in json.dumps([public, snapshot])
            assert snapshot["remote_acceptance"] == "NOT_OBSERVED"
            assert store._conn.total_changes == before
    finally:
        store._conn.close()
