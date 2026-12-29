"""Local one-shot handoffs. No provider, desktop, shell picker or external project."""
from types import SimpleNamespace

import pytest

from test_task_diff import change, git
from test_desktop_interruption import active, _fail_single, setup
from reverse_agent.platform_v1 import local_drafts
from reverse_agent.platform_v1.control_store import PlatformControlStore
from reverse_agent.platform_v1.goal_service import GoalService
from reverse_agent.platform_v1.run_store import TaskStoreError
from reverse_agent.platform_v1.task_diff import task_file_diff


def _failed(change, monkeypatch):
    store, tid, registry, root, repo, entry = change
    control = PlatformControlStore(store)
    monkeypatch.setattr(control, "single_run_for_task", lambda *a, **k: True)
    monkeypatch.setattr(control, "get_window", lambda *_: SimpleNamespace(stop_reason="once_ended"))
    monkeypatch.setattr(control, "goal_id_for_task", lambda *_: "source")
    old_get = control.get_goal
    monkeypatch.setattr(control, "get_goal", lambda key: SimpleNamespace(status="BLOCKED", window_id="window") if key == "source" else old_get(key))
    store._conn.execute("UPDATE tasks SET status='FAILED',executor_kind='claude_code',branch=?,"
                        "failure_classification='claude_code_turn_failed' WHERE id=?",
                        (git(repo, "rev-parse", "HEAD"), tid))
    # A native executor can report no changed files after abort.
    store.set_changed_files(tid, [])
    return control, store.get_task(tid), root, repo, registry


@pytest.mark.parametrize("custom_title", ["", "交稿前检查"])
def test_editing_a_followup_refreshes_only_the_generated_title(change, monkeypatch, custom_title):
    control, failed, root, _, _ = _failed(change, monkeypatch)
    local_drafts.preserve_desktop_draft(control, failed, root)
    service = GoalService(store=control.task_store, control_store=control)
    original = "检查空文件。  " + "打包前别误报一致。" * 10
    edited = "列出多带的原稿。\n  " + "请给出压缩包内路径。" * 9
    draft = service.create({"repository": failed.repository, "executor_kind": "codex", "binding_ref": "another",
                            "objective": original, "title": custom_title, "orchestration_mode": "single",
                            "idempotency_key": "refine-draft", "continue_from": failed.id})
    source = control.local_goal_source(draft.id)
    assert source["draft_tree"]
    assert draft.title == (custom_title or service._title_from_objective(original))
    updated = service.amend(draft.id, expected_revision=1, objective=edited, repository=draft.repository,
                            executor_kind="codex", binding_ref="another", orchestration_mode="single")
    assert updated.title == (custom_title or service._title_from_objective(edited))
    assert control.get_goal(draft.id) == updated
    assert updated.status == "DRAFT" and updated.revision == 2
    assert control.local_goal_source(draft.id) == source
    with pytest.raises(TaskStoreError, match="goal_revision_mismatch"):
        service.amend(draft.id, expected_revision=1, objective=original)
    planned = service.plan(draft.id, expected_revision=2).goal
    step = service._normalize_task(planned.tasks[0], seq=0)
    execution = service._execution_title(planned, step)
    assert execution.startswith(f"[{updated.title}]")
    assert "检查空文件" not in execution and "列出多带的原稿" in execution
    assert control.local_goal_source(planned.id) == source


def test_unfinished_files_survive_a_fresh_task_and_a_later_workspace_change(change, monkeypatch):
    control, failed, root, repo, registry = _failed(change, monkeypatch)
    store = control.task_store
    local_drafts.preserve_desktop_draft(control, failed, root)
    saved = store.get_task(failed.id)
    record = local_drafts.draft_record(saved)
    assert record and len(record["paths"]) == len(saved.changed_files) == 4
    assert saved.status == "FAILED"
    assert {row["path"]: row["status"] for row in saved.changed_files} == {
        "清单.txt": "modified", "new.txt": "added", "刚加入.py": "added", "old.txt": "deleted"}
    assert git(repo, "status", "--porcelain") == ""
    (root / failed.id / "new.txt").write_bytes(b"later mutation")
    preview = task_file_diff(saved, record["paths"].index("new.txt"), registry, root)
    assert preview["source"] == "draft" and "+hello" in preview["diff"]
    assert all(row["category"] != "LocalDelivery" for row in saved.evidence_refs)

    goals = GoalService(store=store, control_store=control)
    data = {"repository": saved.repository, "executor_kind": "codex", "binding_ref": "another",
            "objective": "Finish the existing change", "orchestration_mode": "single",
            "idempotency_key": "continue-1", "continue_from": saved.id}
    draft = goals.create(data)
    assert draft == goals.create(data)
    with pytest.raises(TaskStoreError):
        goals.create({**data, "repository": "other/project"})
    with pytest.raises(TaskStoreError):
        goals.create({k: v for k, v in data.items() if k != "continue_from"})
    start = control.local_goal_source(draft.id)
    assert start["base_sha"] == saved.branch
    new_task = store.create_task(title="Continue", repository=saved.repository, executor_kind="codex",
                                 binding_ref="another", branch=saved.branch)
    store._bind_artifact_evidence(new_task.id, category="LocalStart", label=new_task.execution_id, document=start)
    destination = root / new_task.id
    git(repo, "worktree", "add", "--detach", str(destination), saved.branch)
    lease = SimpleNamespace(run_id="test", owner="o", epoch=1)
    monkeypatch.setattr(store, "_validate_durable_lease", lambda *args: None)
    for _ in range(2):
        local_drafts.restore_desktop_draft(store, new_task.id, worktree=destination, lease=lease)
        assert (destination / "new.txt").read_bytes() == b"hello"
        assert not (destination / "old.txt").exists()
        assert (destination / "刚加入.py").is_file()
    (destination / "new.txt").write_bytes(b"my later work")
    with pytest.raises(TaskStoreError):
        local_drafts.restore_desktop_draft(store, new_task.id, worktree=destination, lease=lease)
    assert (destination / "new.txt").read_bytes() == b"my later work"
    assert (root / failed.id / "new.txt").read_bytes() == b"later mutation"
    git(repo, "update-ref", local_drafts._ref(failed), saved.branch)
    with pytest.raises(TaskStoreError):
        goals.create(data)


@pytest.mark.parametrize("reason", ["uncertain", "foreign", "private", "different_base", "continuous"])
def test_never_reuses_an_unconfirmed_or_unrelated_workspace(change, monkeypatch, reason):
    control, failed, root, repo, registry = _failed(change, monkeypatch)
    store = control.task_store
    if reason == "uncertain":
        store._conn.execute("UPDATE tasks SET failure_classification='cleanup_unconfirmed' WHERE id=?", (failed.id,))
    if reason == "foreign":
        root = repo
    if reason == "private":
        (root / failed.id / ".env").write_text("placeholder")
    if reason == "different_base":
        store._conn.execute("UPDATE tasks SET branch=? WHERE id=?", ("f"*40, failed.id))
    if reason == "continuous":
        monkeypatch.setattr(control, "single_run_for_task", lambda *a, **k: False)
    local_drafts.preserve_desktop_draft(control, store.get_task(failed.id), root)
    assert not local_drafts.draft_record(store.get_task(failed.id))
    with pytest.raises(TaskStoreError):
        local_drafts.local_source(control, failed.id, failed.repository)


def test_followup_uses_receipt_and_ignores_mutable_checkout_and_worktree(change, tmp_path):
    from reverse_agent.platform_v1.local_delivery import deliver_local_workspace

    store, tid, registry, root, repo, entry = change
    control = PlatformControlStore(store)
    service = GoalService(store=store, control_store=control)
    result = deliver_local_workspace(store, task_id=tid, goal_id="goal-1", worktree_path=root / tid, repo_dir=repo,
        delivery_root=tmp_path / "delivery", validation_commands=entry.validation_commands)
    assert result.status == "DELIVERED"
    (root / tid / "new.txt").write_text("changed again")
    assert git(repo, "rev-parse", "HEAD") != result.commit_sha
    data = {"repository": entry.repository, "executor_kind": "codex", "binding_ref": "another",
            "objective": "Make a change to the saved version", "orchestration_mode": "single",
            "idempotency_key": "use-saved-1", "continue_from": tid}
    goal = service.create(data)
    planned = service.plan(goal.id, expected_revision=1).goal
    assert local_drafts.checked_source(control, planned) == {
        "source_task_id": tid, "base_sha": result.commit_sha, "draft_tree": ""}
    assert git(repo, "show", result.commit_sha + ":new.txt") == "hello"
    with pytest.raises(TaskStoreError):
        service.create({**data, "orchestration_mode": "agent_team"})


def test_trial_needs_a_validated_receipt_and_explicit_native_confirmation(change, tmp_path, monkeypatch):
    from reverse_agent.platform_v1 import local_versions
    from reverse_agent.platform_v1.local_delivery import deliver_local_workspace
    from reverse_agent.platform_v1.repository_workspace import RepositoryWorkspaceError

    store, tid, registry, root, repo, entry = change
    wt = root / tid
    (wt / "试用.pyw").write_bytes(b"print('example')\n")
    from reverse_agent.platform_v1.opencode_executor import _collect_changed_files
    store.set_changed_files(tid, _collect_changed_files(wt))
    result = deliver_local_workspace(store, task_id=tid, goal_id="goal-1", worktree_path=wt, repo_dir=repo,
        delivery_root=tmp_path / "delivery", validation_commands=entry.validation_commands)
    assert result.status == "DELIVERED"
    task = store.get_task(tid)
    (wt / "试用.pyw").write_bytes(b"changed after delivery")
    seen = []
    monkeypatch.setattr(local_versions, "_WINDOWS", True)
    def decline(*args):
        seen.append(args)
        return False
    assert local_versions.try_local_version(task, registry, decline) == {"cancelled": True}
    assert seen == [(str(repo.resolve()), result.commit_sha[:8], "试用.pyw")]
    assert not (registry.parent / "trials").exists()
    from dataclasses import replace
    with pytest.raises(RepositoryWorkspaceError):
        local_versions.try_local_version(replace(task, status="FAILED"), registry, decline)
    assert len(seen) == 1


@pytest.fixture
def detail_get(request):
    import json
    from http.server import ThreadingHTTPServer
    from threading import Thread
    from urllib.request import Request, urlopen
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    from reverse_agent.platform_v1.task_service import _handler_factory

    if "active" in request.fixturenames:
        a = request.getfixturevalue("active")
        store, root = a.store, a.root
    else:
        store, _, _, root, _, _ = request.getfixturevalue("change")
    origin = "http://127.0.0.1:4173"
    handler = _handler_factory(store, ExecutorRouter(), workspace_root=str(root), allowed_origin=origin,
        local_client_session=SimpleNamespace(accepts=lambda token: token == "test"))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()

        def get(path=""):
            before = store._conn.total_changes
            request = Request(f"http://127.0.0.1:{server.server_port}/api/tasks{path}",
                              headers={"Origin": origin, "X-Nerelan-Client-Capability": "test"})
            with urlopen(request, timeout=10) as response:
                body = json.load(response)
            assert store._conn.total_changes == before
            return body

        try:
            yield get
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_detail_draft_capture_and_original_preview_index(change, detail_get, monkeypatch):
    control, failed, root, _, _ = _failed(change, monkeypatch)
    local_drafts.preserve_desktop_draft(control, failed, root)
    path = "/" + failed.id
    body = detail_get(path)
    assert body["change_capture"] == {"state": "captured_partial", "source": "local_draft", "count": 4}
    assert "change_capture" not in detail_get()["tasks"][0]
    index = [f["path"] for f in body["changed_files"]].index("new.txt")
    preview = detail_get(f"{path}/changes/{index}")
    assert preview["source"] == "draft" and preview["path"] == "new.txt" and "+hello" in preview["diff"]


@pytest.mark.parametrize("case", [
    "empty", "interrupted", "absent", "digest", "execution", "repository", "base", "duplicate",
    "non_string", "tree", "empty_tree", "invalid_tree", "conflict", "stale", "duplicate_rows", "running", "cancelled",
])
def test_detail_stopped_capture_requires_exact_receipt(change, detail_get, monkeypatch, case):
    control, task, *_ = _failed(change, monkeypatch)
    store = control.task_store
    status = {"interrupted": "INTERRUPTED", "empty": "BLOCKED", "running": "RUNNING",
              "cancelled": "CANCELLED"}.get(case, "FAILED")
    store._conn.execute("UPDATE tasks SET status=? WHERE id=?", (status, task.id))
    paths = [] if case in {"empty", "stale", "tree"} else ["new.txt"]
    rows = [] if case in {"empty", "tree"} else [{"path": "new.txt", "status": "added"}]
    if case == "duplicate_rows":
        rows *= 2
    store.set_changed_files(task.id, rows)
    record = dict(task_id=task.id, repository=task.repository, base_sha=task.branch,
                  paths=paths, draft_tree="a" * 40 if paths else "")
    record.update({
        "repository": {"repository": "other/repo"}, "base": {"base_sha": "b" * 40},
        "duplicate": {"paths": paths * 2}, "non_string": {"paths": [1]},
        "tree": {"draft_tree": "a" * 40}, "empty_tree": {"draft_tree": ""},
        "invalid_tree": {"draft_tree": "x" * 40}, "conflict": {"paths": ["different.txt"]},
    }.get(case, {}))
    if case != "absent":
        store._bind_artifact_evidence(task.id, category="LocalDraft",
            label=task.execution_id, document=record)
    if case == "execution":
        store._conn.execute("UPDATE task_evidence SET label='other' WHERE category='LocalDraft'")
    if case == "digest":
        store._conn.execute("UPDATE task_evidence SET raw_json_digest='bad' WHERE category='LocalDraft'")
    body = detail_get("/" + task.id)
    assert body["status"] == status and body["validation_exit_code"] is None
    assert [f["path"] for f in body["changed_files"]] == [f["path"] for f in rows]
    if case == "empty":
        assert body["change_capture"] == {"state": "captured_empty", "source": "local_draft", "count": len(rows)}
    else:
        assert body["change_capture"] == {"state": "unknown", "source": None, "count": None}


@pytest.mark.parametrize("case", ["digest", "malformed", "legacy_empty", "legacy_partial"])
def test_linked_detail_keeps_recovery_separate_from_capture(active, detail_get, monkeypatch, case):
    from reverse_agent.platform_v1.artifact_handoff import _digest
    import json

    a = active
    if case == "legacy_empty":
        (a.wt / "partial.txt").unlink()
    reason = "desktop_stopped" if case == "legacy_empty" else "codex_timeout"
    _fail_single(a, monkeypatch, reason, False)
    local_drafts.preserve_desktop_draft(a.control, a.store.get_task(a.tid), str(a.root))
    a.control.complete_task_claim(window_id=a.window.id, task_id=a.tid, owner=a.owner, epoch=a.epoch, result="failed")
    a.goals.detail(a.goal.id)
    before = detail_get("/" + a.tid)
    assert before["change_capture"]["state"] == ("captured_empty" if case == "legacy_empty" else "captured_partial")
    if case == "digest":
        a.store._conn.execute("UPDATE task_evidence SET raw_json_digest='bad' WHERE category='LocalDraft'")
    elif case == "malformed":
        record = local_drafts.draft_record(a.store.get_task(a.tid))
        record["paths"] = None
        digest = _digest(record)
        a.store._conn.execute("UPDATE task_evidence SET detail=?, value=?, raw_json_digest=? WHERE category='LocalDraft'",
                              (json.dumps(record), digest, digest))
    else:
        a.store.set_changed_files(a.tid, [{"path": "old.txt", "status": "added"}])
    body = detail_get("/" + a.tid)
    assert body["goal_id"] == a.goal.id and body["status"] == "FAILED"
    assert body["failure_classification"] == reason and body["validation_exit_code"] is None
    assert body["change_capture"] == {"state": "unknown", "source": None, "count": None}
    if case.startswith("legacy"):
        assert body["changed_files"][0]["path"] == "old.txt"
        assert body["frontend_task"]["nextAction"] == before["frontend_task"]["nextAction"]
        assert body.get("has_local_draft") == before.get("has_local_draft")
        assert a.goals.detail(a.goal.id)["assistant_recovery"]["source_task_id"] == a.tid
    else:
        assert "has_local_draft" not in body and body["frontend_task"]["nextAction"] != "Check assistant"
        assert body["changed_files"][0]["path"] == "partial.txt"
