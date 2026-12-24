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
        ("Info", "PASSED", "info"), ("Info", "FAILED", "info"),
        ("validationcommand", "FAILED", "info"), ("LocalDelivery", "DELIVERED", "info"),
        ("ValidationCommand", "passed", "info"), ("ValidationCommand", "UNKNOWN", "info"),
        ("ValidationCommand", "pending", "pending"), ("ValidationCommand", "pass", "pass"),
        ("Info", "fail", "fail"), ("Info", "pending", "pending"),
    ]
    items = [{"category": category, "status": status} for category, status, _ in cases]
    assert [e["status"] for e in _map_frontend_evidence(items)] == [expected for _, _, expected in cases]


@pytest.mark.parametrize("fail", [True, False])
def test_delivery_evidence_on_detail_reload(tmp_path, monkeypatch, fail):
    repo = _init_repo(tmp_path / "repo")
    registry = tmp_path / "projects.json"
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(registry))
    codes = [0, 1] if fail else [0]
    register_project_workspace(
        registry, repository="local/example", repo_dir=repo, mode="local",
        validation_commands=[[sys.executable, "-c", f"raise SystemExit({rc})"] for rc in codes],
    )
    store = TaskStore(tmp_path / "tasks.db")
    task = store.create_task(title="Local checks", repository="local/example", executor_kind="deterministic_fixture")
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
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
        assert [e["status"] for e in raw if e["category"] == "ValidationCommand"] == [
            "PASSED", *(["FAILED"] if fail else [])]
        if fail:
            assert delivery["reason"] == "validation_command_failed"
            assert not _git(["branch", "--list", "nerelan/*"], repo)
            assert _git(["rev-parse", "HEAD"], wt) == base
            assert not any(e["category"] == "LocalDelivery" for e in raw)
        else:
            assert delivery["status"] == "DELIVERED"
            assert Path(delivery["manifest_path"]).is_file() and Path(delivery["patch_path"]).is_file()
            assert [e["status"] for e in raw if e["category"] == "LocalDelivery"] == ["DELIVERED"]
            assert [e["status"] for e in projected if e["category"] == "LocalDelivery"] == ["info"]
        counts = [sum(e["status"] == status for e in projected) for status in ("pass", "fail")]
        assert counts == [1, int(fail)]
    finally:
        store._conn.close()
