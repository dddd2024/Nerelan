from __future__ import annotations

from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.goal_service import GoalService
from reverse_agent.platform_v1.local_apps import check_app, create_app, preview_app
from reverse_agent.platform_v1.local_delivery import deliver_local_workspace
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.task_runtime import ExecutorRouter
from reverse_agent.platform_v1.task_service import _handler_factory

PAGE = '<!doctype html><html><body><button>试用</button><script>const a = 1;</script></body></html>\n'


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], encoding="utf-8").strip()


@pytest.mark.parametrize("html", ["", "<html><body></body></html>", '<body><img src="network.jpg"></body>',
                                  '<body>文本<script>var = ;</script></body>', '<body><iframe></iframe></body>'])
def test_page_check_rejects_incomplete_artifacts(tmp_path, html):
    entry = create_app(tmp_path / "projects.json", "valid-operation")
    (entry.repo_dir / "index.html").write_text(html, encoding="utf-8")
    code, _, _, checked = check_app(entry.repo_dir, git(entry.repo_dir, "rev-parse", "HEAD"))
    assert code != 0 and not checked


def test_create_from_blank_and_continue_from_same_saved_version(tmp_path, monkeypatch):
    from reverse_agent.platform_v1.repository_workspace import resolve_repository_workspace
    from reverse_agent.platform_v1.local_drafts import checked_source
    from reverse_agent.platform_v1.local_versions import project_versions
    reg = tmp_path / "project_workspaces.json"
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(reg))
    monkeypatch.delenv("REVERSE_AGENT_BASE_REF", raising=False)
    store = TaskStore(tmp_path / "tasks.sqlite3")
    control = PlatformControlStore(store)
    goals = GoalService(store=store, control_store=control)
    origin = "http://127.0.0.1:4173"
    handler = _handler_factory(store, ExecutorRouter(), allowed_origin=origin, goal_service=goals, control_store=control,
        version_picker=lambda _: None, project_picker=lambda: None,
        local_client_session=type("Session", (), {"accepts": staticmethod(lambda value: value == "cap")})())
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def post(path, body, cap="cap"):
            req = Request(f"http://127.0.0.1:{server.server_port}/api/{path}", data=json.dumps(body).encode(),
                          headers={"Origin": origin, "Content-Type": "application/json", "X-Nerelan-Client-Capability": cap})
            try:
                with urlopen(req, timeout=30) as resp:
                    return resp.status, json.load(resp)
            except HTTPError as exc:
                return exc.code, json.load(exc)
        try:
            create = "projects/create-app"
            request = {"operation_id": "test-app-start"}
            assert post(create, request, "bad")[0] == 401
            assert post(create, dict(request, path="wrong"))[0] >= 400
            assert post(create, {"operation_id": "../outside"})[0] >= 400
            assert not reg.exists()
            code, result = post(create, request)
            assert code == 200, result
            assert post(create, request) == (200, result)
            project = result["project"]
            repo = Path(project["repo_dir"])
            identity = project["repository"]
            assert project["validation_profile"] == "offline_html"
            assert resolve_repository_workspace(identity).mode == "local"
            assert git(repo, "ls-tree", "--name-only", "HEAD") == ""
            initial = git(repo, "rev-parse", "HEAD")
            draft = {"objective": "做一个核对附件的小工具", "repository": identity,
                     "executor_kind": "codex", "binding_ref": "chosen", "orchestration_mode": "single",
                     "idempotency_key": "first"}
            code, first = post("goals", draft)
            assert code == 201
            goal = goals.plan(first["id"], expected_revision=1).goal
            assert "index.html" in goal.tasks[0]["instruction"]
            assert not checked_source(control, goal)
            base = initial
            for i in (1, 2):
                task = store.create_task(title=f"saved {i}", repository=identity, executor_kind="deterministic_fixture")
                wt = tmp_path / f"task{i}"
                git(repo, "worktree", "add", "--detach", str(wt), base)
                route = f"tasks/{task.id}/preview-local"
                assert post(route, {})[0] == 409
                value = PAGE.replace("试用", f"版本{i}")
                (wt / "index.html").write_text(value, encoding="utf-8")
                store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
                delivery = deliver_local_workspace(store, task_id=task.id, goal_id=goal.id, worktree_path=wt,
                    repo_dir=repo, delivery_root=tmp_path / "delivery", validation_profile="offline_html")
                assert delivery.status == "DELIVERED", delivery
                assert delivery.first_version == (i == 1)
                assert post(route, {}, "bad")[0] == 401
                assert post(route, {"html": "anything"})[0] >= 400
                assert post(route, {}) == (200, {"task_id": task.id, "commit_sha": delivery.commit_sha, "html": value})
                assert git(repo, "rev-parse", "HEAD") == initial
                assert git(repo, "rev-parse", delivery.commit_sha + "^") == base
                versions = project_versions(goals, reg, identity)
                assert versions["current"]["can_try"] and versions["current"]["number"] == i
                assert versions["original"] is None
                assert len(versions["older"]) == i - 1
                if i == 1:
                    v1 = task.id
                    second = dict(draft, continue_from=v1, objective="给原来的结果加搜索", idempotency_key="second")
                    assert post("goals", dict(second, repository="local/wrong"))[0] >= 400
                    assert post("goals", dict(second, idempotency_key="first"))[0] >= 400
                    code, response = post("goals", second)
                    assert code == 201, response
                    assert post("goals", second)[1]["id"] == response["id"]
                    assert response["local_source"]["source_task_id"] == v1
                    code, planned = post(f"goals/{response['id']}/plan", {"expected_revision": 1})
                    assert code == 200 and planned["local_source"] == response["local_source"]
                    goal = control.get_goal(response["id"])
                    assert goals.detail(goal.id)["local_source"]["source_task_id"] == v1
                    base = checked_source(control, goal)["base_sha"]
                    assert base == delivery.commit_sha
                else:
                    assert checked_source(control, goal)["base_sha"] == base
                    assert post("goals", dict(second, continue_from=task.id))[0] >= 400
                    assert "版本1" in preview_app(store.get_task(v1), reg)["html"]
            assert store.count_tasks() == 2
        finally:
            server.shutdown()
            worker.join(timeout=3)
            store._conn.close()
