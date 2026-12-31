"""No login, browser or provider is required for the daily launcher's contracts."""
from contextlib import closing
import json
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from reverse_agent.platform_v1.task_service import _daily_version
from scripts.windows import NerelanDaily as launcher


def test_status_is_opt_in_and_only_exposes_matching_boot_identity(monkeypatch):
    a, b = "a" * 40, "b" * 40
    host = SimpleNamespace(host_code_version=a)
    monkeypatch.delenv("NERELAN_DAILY_LATEST", raising=False)
    assert _daily_version(host, a, a) == {}
    monkeypatch.setenv("NERELAN_DAILY_LATEST", b)
    assert _daily_version(host, a, a) == {"daily": {"running": a, "latest": b}}
    assert _daily_version(host, b, b)["daily"]["running"] is None
    assert _daily_version(host, a, b)["daily"]["running"] is None
    monkeypatch.setenv("NERELAN_DAILY_LATEST", "not a version")
    assert _daily_version(None, a, a) == {"daily": {"running": None, "latest": None}}


def test_isolation_clears_overrides(tmp_path, monkeypatch):
    for key in ("REVERSE_AGENT_EXECUTION_AUTHORITY_SHA", "REVERSE_AGENT_TASK_DB_PATH",
                "VITE_TASK_API_BASE", "GIT_DIR", "NODE_OPTIONS", "NERELAN_DAILY_LATEST"):
        monkeypatch.setenv(key, "inherited")
    env = launcher.environment(tmp_path)
    assert "inherited" not in env.values()
    assert env["REVERSE_AGENT_TASK_DB_DIR"] == str(tmp_path / "state")
    assert env["REVERSE_AGENT_ROUTING_PROBES"] == "0"


@pytest.fixture
def installed(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(source), "-c", "core.hooksPath=/dev/null",
                                        "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                        "-c", "commit.gpgSign=false", *args], text=True).strip()

    git("init", "--template=", "-b", "main")
    (source / ".gitignore").write_text(".platform_v1_runtime/\n", encoding="utf8")
    git("add", "--", ".gitignore")
    root = tmp_path / "日常 版"
    state = root / "state"
    state.mkdir(parents=True)
    with closing(sqlite3.connect(state / "tasks.sqlite3")) as db:
        for table in ["tasks", "platform_autonomous_windows", "platform_coordinator_claims", "platform_goals"]:
            db.execute("create table " + table + "(status text)")
        db.execute("insert into tasks values ('READY_FOR_REVIEW')")
        db.commit()
    (state / "project_workspaces.json").write_text("{}", encoding="utf8")
    refs = []
    for n in (1, 2):
        git("commit", "--allow-empty", "-m", "base")
        git("switch", "-q", "-c", f"test/{n}")
        (source / "version").write_text(str(n), encoding="utf8")
        git("add", "--", "version")
        git("commit", "-qm", f"version {n}")
        git("switch", "-q", "main")
        git("merge", "--no-ff", f"test/{n}", "-m", "merged")
        refs.append(git("rev-parse", "HEAD"))
    git("update-ref", "refs/remotes/origin/main", refs[1])
    git("worktree", "add", "--detach", str(root / "Nerelan"), refs[0])
    d = launcher.Daily(root)
    monkeypatch.setattr(d, "running", lambda sha: None)
    paths = []
    for n, sha in enumerate(refs):
        receipt = root / f"PR-{n}.json"
        receipt.write_text(json.dumps({"merge": sha, "head": git("rev-parse", sha + "^2"), "pr": 42,
            "tree": git("rev-parse", sha + "^{tree}"),
            "independentReview": ["https://github.com/dddd2024/Nerelan/pull/42#issuecomment-1"],
            "checks": [{"name": name, "result": "SUCCESS"} for name in
                       ("baseline", "state-gate", "landing-state-gate")]}), encoding="utf8")
        paths.append(receipt)
    d.register(paths[0], refs[0])
    return d, refs, paths


def test_fetching_main_never_admits_or_switches_it(installed):
    d, (a, b), (_, receipt) = installed
    assert d.status() == {"selected": a, "accepted": [a], "running": None}
    with pytest.raises(launcher.Refused):
        d.switch(b)
    r = launcher.read(receipt)
    for field, value in (("independentReview", []), ("checks", r["checks"][:2]), ("head", a), ("tree", a)):
        launcher.atomic(receipt, {**r, field: value})
        with pytest.raises(launcher.Refused):
            d.register(receipt, b)
    launcher.atomic(receipt, r)
    with pytest.raises(launcher.Refused):
        d.register(receipt, a)
    d.register(receipt, b)
    assert d.status() == {"selected": a, "accepted": [a, b], "running": None}
    d.git("switch", "--detach", b)
    with pytest.raises(launcher.Refused, match="已选版本"):
        d.status()


def test_switch_rollback_and_failed_start_preserve_new_history(installed, monkeypatch):
    d, (a, b), (_, receipt) = installed
    d.register(receipt, b)
    boots = []
    monkeypatch.setattr(d, "open", lambda: boots.append(d.checkout()))
    d.switch(b)
    with closing(sqlite3.connect(d.db)) as db:
        db.execute("insert into tasks values ('FAILED')")
        db.commit()
    d.switch(a)
    assert boots == [b, a] and d.catalog()["accepted"][-1] == b
    backups = sorted((d.root / "backups").glob("*/tasks.sqlite3"))
    assert len(backups) == 2
    for path, count in zip([*backups, d.db], [1, 2, 2], strict=True):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("select count(*) from tasks").fetchone()[0] == count
    def failed_open():
        assert d.checkout() == b
        raise OSError("launch failed")
    monkeypatch.setattr(d, "open", failed_open)
    with pytest.raises(launcher.Refused, match="回到原程序"):
        d.switch(b)
    assert d.checkout() == d.catalog()["selected"] == a


def test_busy_unknown_or_changed_installation_does_not_switch(installed, monkeypatch):
    d, (a, b), (_, receipt) = installed
    d.register(receipt, b)
    monkeypatch.setattr(d, "service", lambda *args: pytest.fail("must not stop/start"))
    for table, status in (("tasks", "RUNNING"), ("tasks", "VALIDATING"),
                          ("platform_autonomous_windows", "ACTIVE"), ("platform_coordinator_claims", "ACTIVE")):
        with closing(sqlite3.connect(d.db)) as db:
            db.execute(f"insert into {table} values (?)", (status,))
            db.commit()
            with pytest.raises(launcher.Refused, match="未结束"):
                d.switch(b)
            db.execute(f"delete from {table} where status=?", (status,))
            db.commit()
    monkeypatch.setattr(d, "running", lambda sha: {"client_ui_ready": True})
    with pytest.raises(launcher.Refused, match="关闭"):
        d.switch(b)
    (d.repo / "version").write_text("unfinished", encoding="utf8")
    with pytest.raises(launcher.Refused, match="改动"):
        d.switch(b)
    assert (d.repo / "version").read_text() == "unfinished"
    assert d.catalog()["selected"] == a


def test_stale_background_or_wrong_store_never_reused(installed, monkeypatch):
    d, (a, b), _ = installed
    monkeypatch.setattr(d, "running", launcher.Daily.running.__get__(d))
    monkeypatch.setattr(d, "verify_listeners", lambda: None)

    class Listening:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def settimeout(self, timeout): pass
        def connect_ex(self, address): return 0
    monkeypatch.setattr(launcher.socket, "socket", Listening)
    d.runtime.parent.mkdir()
    launcher.atomic(d.runtime, {"repo_dir": str(d.repo), "source_dir": str(d.repo),
                    "checkout_tracked_clean_at_start": True, "client_metadata_external": True,
                    "checkout_revision_at_start": a, "client_reopen_id": "launch-a",
                    "metadata": dict(zip(("frontend_url", "task_api_url", "model_control_url"),
                                         [f"http://127.0.0.1:{p}" for p in launcher.PORTS], strict=True))})
    meta = {"execution_authority_sha": a, "planning_sha": a, "client_reopen_id": "launch-a",
            "task_api_url": "http://127.0.0.1:9266", "model_control_url": "http://127.0.0.1:9265"}
    for bad in [{"planning_sha": b}, {"execution_authority_sha": b}, {"client_reopen_id": "other"},
                {"task_api_url": "http://127.0.0.1:8766"}]:
        launcher.atomic(d.state / "trusted_host_meta.json", {**meta, **bad})
        with pytest.raises(launcher.Refused):
            d.status()
    launcher.atomic(d.state / "trusted_host_meta.json", meta)
    attempts = []
    monkeypatch.setattr(d, "verify_listeners", lambda reveal_client=0: attempts.append(reveal_client))
    launcher.atomic(d.state / "trusted_host_meta.json", {**meta, "client_ui_ready": True, "client_process_pid": 421})
    assert d.status()["running"] == a
    d.running(a, reveal=True)
    assert attempts == [0, 421]
    launcher.atomic(d.state / "trusted_host_meta.json", {**meta, "client_ui_ready": False, "client_process_pid": 421})
    d.running(a, reveal=True)
    assert attempts[-1] == 0

    def foreign_listener():
        raise launcher.Refused("unknown process")

    monkeypatch.setattr(d, "verify_listeners", foreign_listener)
    monkeypatch.setattr(d, "service", lambda *args: pytest.fail("do not reuse"))
    with pytest.raises(launcher.Refused, match="unknown process"):
        d.open()


def cleanup_record(d, count):
    # dev-up's failure cleanup omits stopped_at. It writes only the groups
    # actually created, in order, with their Windows job shutdown receipts.
    children = []
    for pid, name in enumerate(["combined-trusted-host", "frontend-vite"][:count], 31):
        job = f"Local\\Nerelan-devup-{pid}-134431751275613663-" + "c" * 32
        birth = "2026-12-31T03:18:47.5613663-04:00"
        children.append({"name": name, "pid": pid, "expected_exe": "cmd.exe", "wrapped": True,
                         "start_time": birth, "job_name": job, "outcome": "stopped",
                         "stop_diagnostics": {"stop_method": "windows_job", "completed": True, "job_name": job,
                                              "root_pid": pid, "root_start_time": birth,
                                              "active_remaining": 0, "error": None}})
    return {"repo_dir": str(d.repo), "source_dir": str(d.repo), "children": children}


@pytest.mark.parametrize("count", [1, 2])
def test_start_failure_cleanup_restores_program_and_preserves_history(installed, monkeypatch, count):
    d, (a, b), (_, receipt) = installed
    d.register(receipt, b)
    d.runtime.parent.mkdir()

    def failed():
        assert d.checkout() == b
        launcher.atomic(d.runtime, cleanup_record(d, count))
        raise launcher.Refused("startup failed")

    monkeypatch.setattr(d, "open", failed)
    with pytest.raises(launcher.Refused, match="回到原程序"):
        d.switch(b)
    assert d.checkout() == d.catalog()["selected"] == a
    with closing(d.database()) as db:
        assert db.execute("select status from tasks").fetchall() == [("READY_FOR_REVIEW",)]
    assert d.stopped(a)
    monkeypatch.setattr(d, "open", lambda: None)
    d.switch(b)
    d.switch(a)
    assert d.checkout() == d.catalog()["selected"] == a


def test_stop_receipt_rejects_incomplete_or_foreign_groups(installed, monkeypatch):
    d, (a, _), _ = installed
    d.runtime.parent.mkdir()
    for level, key, value in [
        (0, "repo_dir", str(d.root)), (0, "source_dir", str(d.root)), (0, "children", []),
        (1, "wrapped", False), (1, "name", "unknown"), (1, "outcome", "stop_failed"),
        (2, "job_name", "another job"), (2, "completed", False), (2, "root_pid", 999),
        (2, "active_remaining", 1), (2, "active_remaining", None), (2, "root_start_time", ""),
    ]:
        r = cleanup_record(d, 2)
        r["stopped_at"] = "2026-12-31"
        (r, r["children"][1], r["children"][1]["stop_diagnostics"])[level][key] = value
        launcher.atomic(d.runtime, r)
        assert not d.stopped(a), key
    launcher.atomic(d.runtime, cleanup_record(d, 1))
    monkeypatch.setattr(d, "running", lambda sha: {"client_ui_ready": True})
    assert not d.stopped(a)

def test_checkout_rejects_branch_with_identical_head_and_untracked_files(installed):
    d, (a, _), _ = installed
    assert d.checkout() == a
    d.git("switch", "-c", "trial/not-detached")
    with pytest.raises(launcher.Refused):
        d.status()
    d.git("switch", "--detach", a)
    (d.repo / "untracked").write_text("keep", encoding="utf8")
    with pytest.raises(launcher.Refused):
        d.status()
    assert (d.repo / "untracked").read_text(encoding="utf8") == "keep"


def test_manager_keeps_upgrade_and_selected_version_visible_in_long_history():
    from scripts.windows.NerelanDailyWindow import version_choices

    catalog = [str(i) * 40 for i in range(9)]
    before = catalog.copy()
    rows = version_choices(catalog, catalog[2])
    assert [row[0] for row in rows] == [catalog[8], catalog[2], *catalog[7:2:-1], *catalog[1::-1]]
    assert rows[0][2] == "使用最新已验收版"
    assert "已选" in rows[1][1] and rows[1][2] == "打开日常版"
    assert rows[2][2] == "切换并打开" and rows[-1][2] == "回滚并打开"
    assert version_choices(catalog, catalog[-1])[0][2] == "打开日常版"
    assert len(version_choices([catalog[0]], catalog[0])) == 1
    assert catalog == before
