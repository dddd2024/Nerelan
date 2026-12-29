"""Project local command outcomes without changing stored evidence or acceptance."""
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading

import pytest

from reverse_agent.platform_v1.repository_workspace import register_project_workspace
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.task_runtime import ExecutorRouter
from reverse_agent.platform_v1.task_service import _handler_factory, _map_frontend_evidence
from tests.platform_v1.test_multiproject_local_delivery import _git, _init_repo


def test_only_exact_validation_statuses_are_promoted():
    cases = [
        ("ValidationCommand", "PASSED", "pass"), ("ValidationCommand", "FAILED", "fail"),
        ("FunctionalValidation", "FAILED", "info"), ("FunctionalValidation", "VERIFIED", "info"),
        ("Info", "PASSED", "info"), ("Info", "FAILED", "info"),
        ("validationcommand", "FAILED", "info"), ("LocalDelivery", "DELIVERED", "info"),
        ("ValidationCommand", "passed", "info"), ("ValidationCommand", "UNKNOWN", "info"),
        ("ValidationCommand", "pending", "pending"), ("ValidationCommand", "pass", "pass"),
        ("Info", "fail", "fail"), ("Info", "pending", "pending"),
    ]
    assert _map_frontend_evidence([]) == []
    items = [{"category": category, "status": status} for category, status, _ in cases]
    assert _map_frontend_evidence([{"category": "ValidationCommand"}])[0]["status"] == "info"
    assert [e["status"] for e in _map_frontend_evidence(items)] == [expected for _, _, expected in cases]


@pytest.mark.parametrize("case, codes, expected", [
    ("later_failure", [0, 1], ["PASSED", "FAILED"]),
    ("success", [0], ["PASSED"]),
    ("success", [0, 0], ["PASSED", "PASSED"]),
    ("edit", [0, 0], []),
    ("fail_after_edit", [0, 1], ["PASSED", "FAILED"]),
    ("persist_error", [0, 1], []),
])
def test_delivery_evidence_on_detail_reload(tmp_path, monkeypatch, case, codes, expected):
    repo = _init_repo(tmp_path / "repo")
    registry = tmp_path / "projects.json"
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(registry))
    fail = case != "success"
    scripts = [f"raise SystemExit({rc})" for rc in codes]
    sentinel = tmp_path / "unobserved"
    if case == "later_failure":
        scripts.append(f"from pathlib import Path; Path({str(sentinel)!r}).touch()")
    if case in ("edit", "fail_after_edit"):
        scripts[1] = "from pathlib import Path; Path('answer.txt').write_bytes(b'edited')"
        if case == "fail_after_edit":
            scripts[1] += "; raise SystemExit(1)"
    register_project_workspace(
        registry, repository="local/example", repo_dir=repo, mode="local",
        validation_commands=[[sys.executable, "-c", script] for script in scripts],
    )
    store = TaskStore(tmp_path / "tasks.db")
    task = store.create_task(title="Local checks", repository="local/example", executor_kind="deterministic_fixture")
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
    if case == "persist_error":
        store._conn.execute(
            "CREATE TEMP TRIGGER reject_failure BEFORE INSERT ON task_evidence "
            "WHEN NEW.status='FAILED' BEGIN SELECT RAISE(ABORT, 'fixture error'); END"
        )
    wt = tmp_path / "work" / task.id
    _git(["worktree", "add", "--detach", str(wt), "HEAD"], repo)
    base = _git(["rev-parse", "HEAD"], wt)
    (wt / "answer.txt").write_bytes(b"answer\n")
    origin = "http://127.0.0.1:4173"
    handler = _handler_factory(
        store=store, router=ExecutorRouter(), workspace_root=str(wt.parent), allowed_origin=origin,
        local_client_session=type("Session", (), {"accepts": staticmethod(lambda v: v == "fixture")})(),
    )
    path = f"/api/tasks/{task.id}"

    def request(method, url):
        conn = HTTPConnection(*server.server_address, timeout=20)
        try:
            conn.request(method, url, "{}" if method == "POST" else None, {
                "Origin": origin, "Content-Type": "application/json", "X-Nerelan-Client-Capability": "fixture",
            })
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    try:
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            try:
                code, before = request("GET", path)
                assert code == 200 and not before["evidence"]
                code, delivery = request("POST", path + "/deliver-local")
                assert code == (409 if fail else 200), delivery
                raw = list(store.get_task(task.id).evidence_refs)
                code, detail = request("GET", path)
                assert code == 200 and detail["evidence"] == raw == list(store.get_task(task.id).evidence_refs)
            finally:
                server.shutdown()
                thread.join()
        projected = detail["frontend_task"]["evidence"]
        assert [e["id"] for e in projected] == [e["id"] for e in raw]
        for key in ("status", "validation_exit_code", "validation_command_id", "validation_output_digest"):
            assert detail[key] == before[key]
        for key in ("functionalValidation", "testStatus"):
            assert detail["frontend_task"][key] == before["frontend_task"][key]
        assert detail["frontend_task"]["functionalValidation"]["verified"] is False
        assert not sentinel.exists()
        if case == "later_failure":
            assert [v["returncode"] for v in delivery["validations"]] == [0, 1]
        checks = [e for e in raw if e["category"] == "ValidationCommand"]
        assert [e["status"] for e in checks] == expected
        if expected:
            assert [json.loads(e["detail"])["returncode"] for e in checks] == codes
        if fail:
            assert delivery["reason"] == {
                "edit": "delivery_identity_changed",
                "persist_error": "validation_evidence_persist_failed",
            }.get(case, "validation_command_failed")
            if case in ("edit", "fail_after_edit"):
                assert (wt / "answer.txt").read_bytes() == b"edited"
            assert not _git(["branch", "--list", "nerelan/*"], repo)
            assert _git(["rev-parse", "HEAD"], wt) == base
            assert not any(e["category"] == "LocalDelivery" for e in raw)
        else:
            assert delivery["status"] == "DELIVERED"
            assert Path(delivery["manifest_path"]).is_file() and Path(delivery["patch_path"]).is_file()
            assert [e["status"] for e in raw if e["category"] == "LocalDelivery"] == ["DELIVERED"]
            assert [e["status"] for e in projected if e["category"] == "LocalDelivery"] == ["info"]
        counts = [sum(e["status"] == status for e in projected) for status in ("pass", "fail")]
        assert counts == [expected.count("PASSED"), expected.count("FAILED")]
    finally:
        store._conn.close()
