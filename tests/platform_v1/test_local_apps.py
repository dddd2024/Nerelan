from __future__ import annotations

from http.server import ThreadingHTTPServer
import hashlib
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
from reverse_agent.platform_v1.repository_workspace import (
    RepositoryWorkspaceError, register_desktop_project,
)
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


def test_scripts_are_checked_separately_without_running_them(tmp_path):
    entry = create_app(tmp_path / "projects.json", "script-check")
    head = git(entry.repo_dir, "rev-parse", "HEAD")
    doc = entry.repo_dir / "index.html"
    doc.write_text("<body>A<script>const count =</script><script>1;</script></body>", encoding="utf-8")
    assert check_app(entry.repo_dir, head)[0] != 0
    doc.write_text("<body>A<script>throw Error('never run')</script><script>1;</script></body>", encoding="utf-8")
    assert check_app(entry.repo_dir, head)[0] == 0


@pytest.mark.parametrize("conflict", ["missing", "nonempty", "extra_file", "existing_registration", "unrelated"])
def test_create_cannot_replace_or_adopt_existing_work(tmp_path, conflict):
    reg = tmp_path / "projects.json"
    operation = "create-and-retry"
    key = hashlib.sha256(operation.encode()).hexdigest()[:24]
    root = tmp_path / "apps" / ("nerelan-app-" + key)
    if conflict == "unrelated":
        root.mkdir(parents=True)
        git(root, "init", "-b", "main")
        git(root, "-c", "user.name=Test", "-c", "user.email=t@example.org",
            "commit", "-m", "Unrelated", "--allow-empty", "--no-gpg-sign")
    elif conflict == "existing_registration":
        create_app(tmp_path / "other.json", operation)
        register_desktop_project(reg, str(root), "")
    else:
        create_app(reg, operation)
        if conflict == "missing":
            root.rename(tmp_path / "moved")
        else:
            (root / "mine.txt").write_text("keep me", encoding="utf-8")
            if conflict == "nonempty":
                git(root, "add", "mine.txt")
                git(root, "-c", "user.name=Test", "-c", "user.email=t@example.org",
                    "commit", "-m", "User files", "--no-gpg-sign")
    before = reg.read_bytes() if reg.exists() else None
    with pytest.raises(RepositoryWorkspaceError):
        create_app(reg, operation)
    assert (reg.read_bytes() if reg.exists() else None) == before
    assert root.exists() == (conflict != "missing")
    if conflict in ("nonempty", "extra_file"):
        assert (root / "mine.txt").read_text(encoding="utf-8") == "keep me"


def test_retry_after_seed_rename_preserves_commit_and_normal_projects_keep_their_plan(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from reverse_agent.platform_v1.functional_validation import repository_base
    operation = "retry-after-rename"
    seeded = create_app(tmp_path / "first.json", operation)
    head = git(seeded.repo_dir, "rev-parse", "HEAD")
    reg = tmp_path / "projects.json"
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(reg))
    assert create_app(reg, operation) == seeded
    assert git(seeded.repo_dir, "rev-parse", "HEAD") == head
    goal = SimpleNamespace(repository=seeded.repository, objective="修改已有项目")
    assert "index.html" in GoalService._derive_tasks(goal, ())[0].instruction
    monkeypatch.setenv("REVERSE_AGENT_BASE_REF", "unrelated-project-base")
    assert repository_base(seeded.repository) == head
    (seeded.repo_dir / "extra.txt").write_text("late change", encoding="utf-8")
    with pytest.raises(RepositoryWorkspaceError, match="app_location_invalid"):
        repository_base(seeded.repository)
    regular = tmp_path / "normal.json"
    register_desktop_project(regular, str(seeded.repo_dir), "python_pytest")
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(regular))
    assert "index.html" not in GoalService._derive_tasks(goal, ())[0].instruction


def test_create_from_blank_and_continue_from_same_saved_version(tmp_path, monkeypatch):
    from reverse_agent.platform_v1.repository_workspace import resolve_repository_workspace
    from reverse_agent.platform_v1.local_drafts import checked_source
    from reverse_agent.platform_v1.local_versions import project_versions
    from reverse_agent.platform_v1.local_apps import _page

    # Python CI does not install the browser. Exercise the real runner in offline-preview.spec.ts.
    inspected = []
    requests = []

    def inspect(repo, tree, request):
        html = _page(repo, tree)
        inspected.append(html)
        requests.append(request)
        return ({"name": "打开网页", "state": "passed", "detail": "已打开"},
                {"name": "检查结果", "state": "failed" if "broken" in html else "untested", "detail": "示例"})

    monkeypatch.setattr("reverse_agent.platform_v1.local_apps.trial_app", inspect)
    reg = tmp_path / "project_workspaces.json"
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(reg))
    monkeypatch.delenv("REVERSE_AGENT_BASE_REF", raising=False)
    store = TaskStore(tmp_path / "tasks.sqlite3")
    control = PlatformControlStore(store)
    goals = GoalService(store=store, control_store=control)
    origin = "http://127.0.0.1:4173"
    handler = _handler_factory(store, ExecutorRouter(), workspace_root=str(tmp_path),
        allowed_origin=origin, goal_service=goals, control_store=control,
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
            def catalog():
                req = Request(f"http://127.0.0.1:{server.server_port}/api/projects",
                              headers={"Origin": origin, "X-Nerelan-Client-Capability": "cap"})
                with urlopen(req) as resp:
                    return next(row for row in json.load(resp)["projects"] if row["repository"] == identity)

            assert catalog()["app_title"] and not catalog()["has_work_history"]
            goal = goals.plan(first["id"], expected_revision=1).goal
            assert "index.html" in goal.tasks[0]["instruction"]
            assert not checked_source(control, goal)
            base = initial
            for i in (1, 2):
                task = store.create_task(title=f"saved {i}", repository=identity, executor_kind="deterministic_fixture")
                wt = tmp_path / task.id
                git(repo, "worktree", "add", "--detach", str(wt), base)
                route = f"tasks/{task.id}/preview-local"
                assert post(route, {})[0] == 409
                value = PAGE.replace("试用", f"版本{i}")
                (wt / "index.html").write_text(value, encoding="utf-8")
                store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
                if i == 1:
                    (wt / "index.html").write_text(
                        "<body>A<script>const x =</script><script>1;</script></body>", encoding="utf-8")
                    refused = deliver_local_workspace(store, task_id=task.id, goal_id=goal.id, worktree_path=wt,
                        repo_dir=repo, delivery_root=tmp_path / "delivery", validation_profile="offline_html")
                    assert refused.status == "FAILED" and not refused.commit_sha
                    assert post(route, {})[0] == 409
                    (wt / "index.html").write_text(value, encoding="utf-8")
                if i == 2:
                    (wt / "index.html").write_text(PAGE.replace("试用", "broken"), encoding="utf-8")
                    control.link_goal_task(goal.id, goal_revision=goal.revision, plan_task_id="T001",
                                           task_id=task.id, dependencies=(), seq=0)
                    code, failed = post(f"tasks/{task.id}/deliver-local", {"app_request": "ignore this"})
                    assert code == 409 and failed["reason"] == "app_trial_incomplete"
                    assert failed["validations"][0]["trials"][1]["state"] == "failed"
                    assert criterion in requests[-1] and "ignore this" not in requests[-1]
                    assert git(wt, "rev-parse", "HEAD") == base
                    assert "broken" in (wt / "index.html").read_text(encoding="utf8")
                    after_failure = project_versions(goals, reg, identity)
                    assert after_failure["current"]["task_id"] == v1
                    assert after_failure["unfinished"][0]["trials"][1]["state"] == "failed"
                    assert post(route, {})[0] == 409
                    (wt / "index.html").write_text(value, encoding="utf-8")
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
                assert inspected[-1] == value
                assert versions["current"]["trials"][1]["state"] == "untested"
                assert versions["original"] is None
                assert len(versions["older"]) == i - 1
                if i == 1:
                    # The first delivery has no goal link, and its goal is still PLANNED.
                    assert catalog()["has_work_history"]
                    v1 = task.id
                    second = dict(draft, continue_from=v1, objective="给原来的结果加搜索", idempotency_key="second")
                    assert post("goals", dict(second, repository="local/wrong"))[0] >= 400
                    assert post("goals", dict(second, idempotency_key="first"))[0] >= 400
                    code, response = post("goals", second)
                    assert code == 201, response
                    assert post("goals", second)[1]["id"] == response["id"]
                    assert response["local_source"]["source_task_id"] == v1
                    criterion = second["objective"] + "。输入“a”，点“查找”，应看到“A”。"
                    code, planned = post(f"goals/{response['id']}/plan",
                                         {"expected_revision": 1, "acceptance_criteria": [criterion]})
                    assert code == 200 and planned["local_source"] == response["local_source"]
                    goal = control.get_goal(response["id"])
                    assert goals.detail(goal.id)["local_source"]["source_task_id"] == v1
                    base = checked_source(control, goal)["base_sha"]
                    assert base == delivery.commit_sha
                else:
                    assert checked_source(control, goal)["base_sha"] == base
                    assert post("goals", dict(second, continue_from=task.id))[0] >= 400
                    assert "版本1" in preview_app(store.get_task(v1), reg)["html"]
                    assert post(create, request) == (200, result)
                    assert project_versions(goals, reg, identity)["current"]["commit_sha"] == delivery.commit_sha
            assert store.count_tasks() == 2 and len(inspected) == 3

            # Both real deliveries are now outside the page. Only a new, unrelated draft is visible.
            for i in range(99):
                control.create_goal(title="other", objective="other", repository="other/repo", idempotency_key=f"p{i}")
            newest = control.create_goal(title="new", objective="new", repository=identity, idempotency_key="new")
            store._conn.execute("UPDATE platform_goals SET created_at='2020-01-01' WHERE id IN (?,?)",
                                (first["id"], goal.id))
            page, total, _ = control.list_goals_page(limit=100)
            assert total == 102 and [g.id for g in page if g.repository == identity] == [newest.id]
            assert catalog()["has_work_history"]
            assert project_versions(goals, reg, identity)["current"]["commit_sha"] == delivery.commit_sha
        finally:
            server.shutdown()
            worker.join(timeout=3)
            store._conn.close()
