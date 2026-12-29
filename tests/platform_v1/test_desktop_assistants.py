"""The front door only uses trusted native status and existing model-store rules."""
import json
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from reverse_agent.model_access.store import ModelProfileStore
from reverse_agent.platform_v1 import desktop_assistants as desktop
from reverse_agent.platform_v1.owner_window import live_pool, resolve_pool
from reverse_agent.platform_v1.project_picker import suggest_check
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError
from reverse_agent.platform_v1.task_runtime import ExecutorRouter
from reverse_agent.platform_v1.task_service import _handler_factory


@pytest.fixture
def setup(monkeypatch):
    store = ModelProfileStore()
    calls = []
    def probe():
        calls.append(1)
        return "managed_login_ready"
    monkeypatch.setattr(desktop, "list_chatgpt_models", lambda **_: ["default", "other"])
    monkeypatch.setattr(desktop.pricing, "lookup_price", lambda model, *args: ("openai", {"input": 1, "output": 2}))
    return desktop.DesktopAssistants(store, codex=probe, claude=probe, alias_estimable=lambda *_: True), store, calls


@pytest.mark.parametrize(("executor", "provider", "model"), [
    ("codex", "codex", "default"), ("claude_code", "claude-code", "sonnet"),
])
def test_opt_in_is_idempotent_and_never_dispatches(setup, executor, provider, model):
    service, store, calls = setup
    assert set(service.status()) == {"codex", "claude_code"}
    assert not calls and not store.list_connections_public()
    first = service.use(executor)
    assert first == service.use(executor)
    assert len(calls) == 2
    [account] = store.list_connections_public()
    [binding] = store.list_bindings_public()
    assert account["executor_provider_id"] == provider
    assert account["auth_method"] == "external_cli_session"
    assert account["external_session_status"] == "available"
    assert binding["executor_id"] == executor and not binding["dispatch_block"]
    assert first == {"executor_kind": executor, "binding_ref": binding["binding_id"], "model_id": model}
    pool, _, _ = resolve_pool(store, {})
    assert [(m["executor_id"], m["binding_ref"], m["model_id"]) for m in pool] == [
        (executor, first["binding_ref"], model),
    ]
    if executor == "codex":
        assert binding["native_codex_catalog_authority"]


@pytest.mark.parametrize("failure", ["managed_login_unavailable", "cli_unavailable", "cli_incompatible",
                                     "probe_output_invalid", "not_probed"])
def test_unavailable_claude_does_not_create_or_change_an_account(setup, failure):
    service, store, _ = setup
    service.probes["claude_code"] = lambda: failure
    with pytest.raises(TaskStoreError, match="assistant_" + failure):
        service.use("claude_code")
    assert store.list_connections_public() == store.list_bindings_public() == []


def test_claude_login_then_logout_refreshes_only_claude(setup):
    service, store, _ = setup
    service.use("codex")
    service.use("claude_code")
    service.probes["claude_code"] = lambda: "managed_login_unavailable"
    with pytest.raises(TaskStoreError, match="assistant_managed_login_unavailable"):
        service.use("claude_code")
    pool, _, _ = resolve_pool(store, {})
    assert [item["executor_id"] for item in pool] == ["codex"]
    assert {c["executor_provider_id"]: c["external_session_status"] for c in store.list_connections_public()} == {
        "claude-code": "missing", "codex": "available",
    }


def test_codex_selection_allows_one_slow_account_and_catalog_read(setup, monkeypatch):
    service, store, probes = setup
    reads = []

    def catalog(*, timeout, prefer_default):
        reads.append((timeout, prefer_default))
        # Windows account/read returned after 11 s, then model/list at 16–17 s.
        return ["offered"] if timeout > 17 else None

    monkeypatch.setattr(desktop, "list_chatgpt_models", catalog)
    assert service.use("codex")["model_id"] == "offered"
    assert len(probes) == len(reads) == 1
    assert reads[0][0] <= 30 and reads[0][1] is True
    assert len(store.list_bindings_public()) == 1


def test_discovery_never_guesses_a_model_or_uses_stale_membership(setup, monkeypatch):
    service, store, _ = setup
    monkeypatch.setattr(desktop, "list_chatgpt_models", lambda **_: [])
    with pytest.raises(TaskStoreError, match="assistant_catalog_unavailable"):
        service.use("codex")
    assert not store.list_bindings_public()

    def changed(**_):
        store.upsert_connection({"connection_id": "other", "name": "Other", "provider": "codex",
                                 "auth_method": "external_cli_session", "base_url": "https://chatgpt.com"})
        return ["changed"]

    monkeypatch.setattr(desktop, "list_chatgpt_models", changed)
    with pytest.raises(TaskStoreError, match="assistant_account_conflict"):
        service.use("codex")
    assert not store.list_bindings_public()


def test_quick_choice_skips_unknown_cost_in_cli_order_without_changing_limits(setup, monkeypatch):
    service, store, _ = setup
    monkeypatch.setattr(desktop.pricing, "lookup_price", lambda model: ("openai", None if model == "default" else {}))
    assert service.use("codex")["model_id"] == "other"
    store.bind_discovered_catalog("desktop-codex")
    assert service.use("codex")["model_id"] == "other"
    before = store.list_bindings_public()
    monkeypatch.setattr(desktop.pricing, "lookup_price", lambda model: ("openai", None))
    with pytest.raises(TaskStoreError, match="assistant_estimate_unknown"):
        service.use("codex")
    assert store.list_bindings_public() == before


def test_no_automatic_reenable_or_overwrite(setup):
    service, store, _ = setup
    service.use("claude_code")
    [binding] = store.list_bindings_public()
    store.upsert_binding({**binding, "enabled": False})
    with pytest.raises(TaskStoreError, match="assistant_binding_unavailable"):
        service.use("claude_code")
    assert not store.get_binding_public(binding["binding_id"])["enabled"]
    store.upsert_connection({"connection_id": "desktop-codex", "name": "Mine", "provider": "codex",
                             "auth_method": "external_cli_session", "base_url": "https://chatgpt.com", "enabled": False})
    with pytest.raises(TaskStoreError, match="assistant_disabled"):
        service.use("codex")
    assert not store.get_connection_public("desktop-codex")["enabled"]


def test_authenticated_request_cannot_specify_connection_or_model(setup):
    service, store, calls = setup
    tasks = TaskStore()
    origin = "http://127.0.0.1:4173"
    session = type("TestSession", (), {"accepts": staticmethod(lambda x: x == "test-cap")})()
    handler = _handler_factory(tasks, ExecutorRouter(), allowed_origin=origin, local_client_session=session,
                               desktop_assistants=service)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def send(path, data=None, cap="test-cap"):
            req = Request(f"http://127.0.0.1:{server.server_port}/api/{path}",
                          data=json.dumps(data).encode() if data is not None else None,
                          headers={"Origin": origin, "X-Nerelan-Client-Capability": cap})
            try:
                with urlopen(req, timeout=5) as response:
                    return response.status, json.load(response)
            except HTTPError as exc:
                return exc.code, json.load(exc)
        try:
            assert send("platform/status")[1]["desktop_assistants"] == service.status()
            path = "desktop-assistants/claude_code"
            assert send(path, {}, "other")[0] == 401
            for fields in ({"model_id": "x"}, {"connection_id": "x"}, {"base_url": "x"}, {"enabled": True}):
                assert send(path, fields)[0] == 400
            assert send(path + "?other=1", {})[0] == 400
            assert send("desktop-assistants/opencode", {})[0] == 400
            assert not calls and not store.list_connections_public()
            code, info = send(path, {})
            assert code == 200 and info["executor_kind"] == "claude_code"
            assert not tasks.count_tasks()
        finally:
            server.shutdown()
            thread.join(timeout=3)
            tasks._conn.close()


def test_suggestion_needs_an_unambiguous_supported_project(tmp_path):
    assert suggest_check(str(tmp_path)) == ""
    (tmp_path / "test_report.py").write_text("raise AssertionError('never run')")
    assert suggest_check(str(tmp_path)) == "python_pytest"
    package = tmp_path / "package.json"
    package.write_text('{"scripts":{"test":"node --test"}}')
    assert suggest_check(str(tmp_path)) == ""
    (tmp_path / "test_report.py").unlink()
    assert suggest_check(str(tmp_path)) == "npm_test"
    package.write_text('{"scripts":{"test":"unknown"}}')
    assert suggest_check(str(tmp_path)) == ""


@pytest.mark.parametrize("calibrated,preset", [
    (True, "empty"), (True, "account"), (True, "alias"), (True, "concrete"),
    (False, "empty"), (False, "account"), (False, "alias"),
])
def test_claude_shortcut_through_quota_admission(calibrated, preset):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from reverse_agent.platform_v1 import quota_reservation
    from reverse_agent.platform_v1.goal_service import PlannedTask
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    store = ModelProfileStore()
    store.set_native_readiness("claude_code", "managed_login_ready")
    account = "desktop-claude-code" if preset == "empty" else "my-claude"
    if preset != "empty":
        store.upsert_connection({"connection_id": account, "provider": "claude-code", "name": "Local",
                                 "base_url": "https://claude.ai", "auth_method": "external_cli_session"})
    if preset in {"alias", "concrete"}:
        models = ["sonnet", "claude-sonnet-4-6"] if preset == "concrete" else ["sonnet"]
        store.bind_connection_models(account, models, "claude_code")
    now = datetime.now(timezone.utc)
    evidence = {
        "account_ref": account, "state": "OBSERVED", "provenance": "OFFICIAL_VIA_CLI",
        "source": "cli", "observed_at": now.isoformat(),
        "windows": [{"window": name, "used_percent": 5, "resets_at": (now + timedelta(hours=3)).isoformat(),
                     **({"capacity_units": {"low": 100}} if calibrated else {})} for name in ("five_hour", "weekly")],
    }
    host = CombinedTrustedHost.__new__(CombinedTrustedHost)
    host._store = store
    host._control_store = SimpleNamespace(quota_calibration_record=lambda _: ({}, {}))
    host._native_quota_evidence = lambda _: evidence
    service = desktop.DesktopAssistants(store, codex=None, claude=lambda: "managed_login_ready",
                                        alias_estimable=host._desktop_alias_estimable)
    task = PlannedTask("T001", "Update", "Update")
    before = store.list_bindings_public()

    def admission(binding):
        need = host._account_task_need(binding, task, evidence, [])
        return quota_reservation.admission(evidence, need)["decision"]

    if calibrated and before:
        assert admission(before[0]) == "quota_wait"
    if calibrated and preset != "concrete":
        accounts, pool = store.list_connections_public(), live_pool(store)
        with pytest.raises(TaskStoreError, match="assistant_estimate_unknown"):
            service.use("claude_code")
        assert live_pool(store) == pool
        assert store.list_bindings_public() == before
        assert store.list_connections_public() == accounts
    else:
        chosen = service.use("claude_code")
        assert chosen["model_id"] == ("claude-sonnet-4-6" if preset == "concrete" else "sonnet")
        assert admission(store.get_binding_public(chosen["binding_ref"])) == "ok"
        assert chosen["binding_ref"] in {entry["binding_ref"] for entry in live_pool(store)}
        assert len(store.list_bindings_public()) == (len(before) or 1)


@pytest.mark.parametrize("change", ["logout", "selection"])
def test_claude_setup_respects_changes_during_estimate(change):
    store = ModelProfileStore()

    def during_estimate(connection, model):
        assert model == "sonnet" and not store.list_connections_public() and not live_pool(store)
        if change == "logout":
            store.set_native_readiness("claude_code", "managed_login_unavailable")
        else:
            store.upsert_connection({"connection_id": connection.connection_id, "provider": "claude-code",
                                     "name": "Claude Code", "auth_method": "external_cli_session",
                                     "base_url": "https://claude.ai"})
            store.bind_connection_models(connection.connection_id, ["claude-sonnet-4-6"], "claude_code")
        return True

    service = desktop.DesktopAssistants(store, codex=None, claude=lambda: "managed_login_ready",
                                        alias_estimable=during_estimate)
    reason = "assistant_managed_login_unavailable" if change == "logout" else "assistant_account_conflict"
    with pytest.raises(TaskStoreError, match=reason):
        service.use("claude_code")
    if change == "logout":
        assert not store.list_connections_public() and not live_pool(store)
    else:
        assert [item["model_id"] for item in live_pool(store)] == ["claude-sonnet-4-6"]


def test_codex_prefers_only_an_offered_default_for_desktop():
    from io import BytesIO
    from queue import Queue
    from time import monotonic
    from types import SimpleNamespace
    from reverse_agent.model_access.codex_catalog import _list_models

    def listing(prefer):
        responses = Queue()
        for i, response in enumerate([{}, {"account": {"type": "chatgpt"}}, {"data": [
            {"model": "hidden", "isDefault": True, "hidden": True},
            {"model": "first"}, {"model": "preferred", "isDefault": True},
        ]}]):
            responses.put(json.dumps({"id": i, "result": response}).encode())
        return _list_models(SimpleNamespace(stdin=BytesIO()), monotonic() + 5, responses, prefer_default=prefer)

    assert listing(True) == ["preferred", "first"]
    assert listing(False) == ["first", "preferred"]


@pytest.mark.parametrize("change", ["valid", "denied", "different_pool", "spent", "missing_reset", "unknown_window"])
def test_codex_account_read_is_a_bounded_observation_not_an_inference(change):
    from io import BytesIO
    from queue import Queue
    from time import monotonic, time
    from types import SimpleNamespace

    from reverse_agent.model_access.codex_catalog import _read_quota
    from reverse_agent.platform_v1 import quota_reservation

    week = {"windowDurationMins": 10080, "usedPercent": 12, "resetsAt": int(time()) + 86400}
    limits = {"limitId": "codex", "planType": "pro", "primary": week, "spendControlReached": False}
    reply = {"ordinaryUsageAllowed": True, "rateLimits": limits, "accountId": "not-retained"}
    if change == "denied":
        reply["ordinaryUsageAllowed"] = False
    if change == "different_pool":
        limits["limitId"] = "another"
    if change == "spent":
        limits["spendControlReached"] = True
    if change == "missing_reset":
        week.pop("resetsAt")
    if change == "unknown_window":
        week["windowDurationMins"] = 123
    proc, frames = SimpleNamespace(stdin=BytesIO()), Queue()
    for i, result in enumerate([{}, {"account": {"type": "chatgpt"}}, reply]):
        frames.put(json.dumps({"id": i, "result": result}).encode())
    read = _read_quota(proc, monotonic() + 5, frames)
    assert [json.loads(line)["method"] for line in proc.stdin.getvalue().splitlines()] == [
        "initialize", "initialized", "account/read", "account/rateLimits/read"]
    if change != "valid":
        assert read is None
        return
    assert "not-retained" not in json.dumps(read)
    assert read["source"] == "codex_app_server"
    need = {"windows": {"weekly": {"p80": 5}}}
    observed = dict(read, account_ref="desktop")
    assert quota_reservation.admission(observed, need)["decision"] == "ok"
    assert quota_reservation.admission(observed, need, now=time() + 900)["decision"] == "quota_wait"
    observed["windows"][0]["used_percent"] = 97
    assert quota_reservation.admission(observed, need)["decision"] == "quota_wait"


def test_ensure_git_ready_non_git_cancel_and_confirm(tmp_path):
    from unittest.mock import patch
    import subprocess
    from reverse_agent.platform_v1 import project_picker

    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "hello.txt").write_text("hi", encoding="utf-8")

    with patch("tkinter.messagebox.askyesno", return_value=False) as ask:
        # Clicking "No" keeps the folder selected without creating .git.
        assert project_picker._ensure_git_ready(str(plain), None) is True
        assert ask.call_args.kwargs.get("default") == "no"
        assert not (plain / ".git").exists()

    with patch("tkinter.messagebox.askyesno", return_value=True):
        assert project_picker._ensure_git_ready(str(plain), None) is True
        assert (plain / ".git").exists()
        head_tree = subprocess.check_output(
            ["git", "-C", str(plain), "show", "-s", "--format=%T", "HEAD"], text=True,
        ).strip()
        assert head_tree == project_picker.EMPTY_TREE_OID
        status = subprocess.check_output(
            ["git", "-C", str(plain), "status", "--short"], text=True,
        ).strip()
        assert status == "?? hello.txt"

    # Existing repo with HEAD returns True without prompting.
    with patch("tkinter.messagebox.askyesno") as ask_again:
        assert project_picker._ensure_git_ready(str(plain), None) is True
        ask_again.assert_not_called()


def test_register_desktop_project_allows_non_git_directory_without_dot_git(tmp_path):
    from reverse_agent.platform_v1.repository_workspace import register_desktop_project

    folder = tmp_path / "web开发"
    folder.mkdir()
    (folder / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    registry = tmp_path / "projects.json"

    entry = register_desktop_project(registry, str(folder), "python_pytest")
    assert entry.mode == "directory"
    assert entry.default_branch == "directory"
    assert entry.validation_profile == ""
    assert entry.repo_dir == folder.resolve()
    assert not (folder / ".git").exists()

    # Re-selecting the same non-Git directory keeps it idempotent.
    again = register_desktop_project(registry, str(folder), "")
    assert again.repository == entry.repository
    assert again.mode == "directory"
    assert not (folder / ".git").exists()


def test_register_desktop_project_rejects_git_subdirectory(tmp_path):
    import subprocess
    import pytest
    from reverse_agent.platform_v1.repository_workspace import RepositoryWorkspaceError, register_desktop_project

    repo = tmp_path / "repo"
    sub = repo / "nested"
    sub.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True)
    registry = tmp_path / "projects.json"

    with pytest.raises(RepositoryWorkspaceError, match="repository_workspace_invalid"):
        register_desktop_project(registry, str(sub), "")


def test_ensure_git_ready_no_head_with_staged_file_keeps_root_commit_empty(tmp_path):
    from unittest.mock import patch
    import subprocess
    from reverse_agent.platform_v1 import project_picker

    repo = tmp_path / "no_head"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    (repo / "secret.txt").write_text("keep-out", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "secret.txt"], check=True, capture_output=True)

    with patch("tkinter.messagebox.askyesno", return_value=True):
        assert project_picker._ensure_git_ready(str(repo), None) is True

    files_in_head = subprocess.check_output(
        ["git", "-C", str(repo), "ls-tree", "-r", "--name-only", "HEAD"], text=True,
    ).strip()
    assert files_in_head == ""


def test_ensure_git_ready_rejects_subdirectory_of_existing_repo(tmp_path):
    from unittest.mock import patch
    import subprocess
    from reverse_agent.platform_v1 import project_picker

    repo = tmp_path / "parent"
    sub = repo / "child"
    sub.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)

    with patch("tkinter.messagebox.showwarning") as warn, patch("tkinter.messagebox.askyesno") as ask:
        assert project_picker._ensure_git_ready(str(sub), None) is False
        warn.assert_called_once()
        ask.assert_not_called()
        assert not (sub / ".git").exists()
