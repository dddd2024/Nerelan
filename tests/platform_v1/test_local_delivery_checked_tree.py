"""Exercise host-configured checks through the real local Save handler."""
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from reverse_agent.platform_v1.repository_workspace import register_project_workspace
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.task_runtime import ExecutorRouter
from reverse_agent.platform_v1.task_service import _handler_factory


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


@pytest.mark.parametrize(("code", "out", "err", "allowed"), [
    (1, "", "warning: no hooks found for event 'post-index-change'\n", True),
    (0, "configured\n", "", False),
    (0, "disabled\tconfigured\n", "", False),
    (0, "", "", False),
    (1, "", "", False),
    (1, "", "warning: no hooks found for event 'pre-commit'\n", False),
    (1, "", "warning: no hooks found for event 'post-index-change'\nextra\n", False),
    (1, " ", "warning: no hooks found for event 'post-index-change'\n", False),
    (128, "", "warning: no hooks found for event 'post-index-change'\n", False),
])
def test_hook_list_requires_exact_absence(tmp_path, monkeypatch, code, out, err, allowed):
    from reverse_agent.platform_v1 import local_delivery

    git(tmp_path, "init")
    run = local_delivery._run_git
    seen = []

    def probe(args, **kwargs):
        if args == ["--version"]:
            return subprocess.CompletedProcess(args, 0, "git version 2.56.1\n", "")
        if args[:2] != ["hook", "list"]:
            return run(args, **kwargs)
        name = args[2]
        seen.append(name)
        if name == "post-index-change":
            return subprocess.CompletedProcess(args, code, out, err)
        return subprocess.CompletedProcess(args, 1, "", f"warning: no hooks found for event '{name}'\n")

    monkeypatch.setattr(local_delivery, "_run_git", probe)
    assert local_delivery._automatic_commit_supported(tmp_path) is allowed
    assert seen == ["pre-commit", "prepare-commit-msg", "commit-msg", "post-commit", "post-index-change"]


def test_index_lock_prevents_automatic_commit(tmp_path):
    from reverse_agent.platform_v1 import local_delivery

    git(tmp_path, "init")
    assert local_delivery._automatic_commit_supported(tmp_path)
    (tmp_path / ".git" / "index.lock").touch()
    assert not local_delivery._automatic_commit_supported(tmp_path)


@pytest.mark.parametrize("case", [
    "clean", "report", "edit", "other", "restore", "hook", "dirty_resume",
    "pre-commit", "commit-msg", "prepare-commit-msg", "post-commit", "post-index-change",
    "signing", "merge", "rebase", "cherry", "veto", "head_lock", "sample", "gitlink",
    "new", "ignored", "delete", "runtime_before", "runtime_after", "runtime_staged",
    "runtime_report", "attach", "attach_after_config", "attach_before_commit",
])
def test_save_checks_exact_delivery_tree(tmp_path, monkeypatch, case):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    git(repo, "config", "core.autocrlf", "false")
    for name in ("ANSWER", "OTHER"):
        (repo / name).write_bytes(b"base\n")
    runtime = Path(".pytest_cache/result")
    if case in ("runtime_before", "runtime_after"):
        (repo / runtime.parent).mkdir()
        (repo / runtime).write_bytes(b"base")
    if case == "ignored":
        (repo / ".gitignore").write_bytes(b"NEW\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    registry = tmp_path / "projects.json"
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(registry))
    checks = ["assert Path('ANSWER').read_bytes() == b'checked\\n'"]
    if case in ("runtime_after", "runtime_report"):
        checks.append("Path('.pytest_cache/result').write_bytes(b'report')")
    if case == "attach":
        checks.append("import subprocess; subprocess.run(['git', 'switch', 'review'], check=True)")
        checks.append("Path('later').touch()")
    if case == "report":
        checks.append("Path('check-report.txt').write_bytes(b'ok')")
    if case in ("edit", "other", "restore"):
        name = "OTHER" if case == "other" else "ANSWER"
        checks.append(f"Path('{name}').write_bytes(b'formatted\\n')")
    if case == "restore":
        checks.append("Path('ANSWER').write_bytes(b'checked\\n')")
    register_project_workspace(registry, repository="local/example", repo_dir=repo, mode="local",
                               validation_commands=[[sys.executable, "-c", "from pathlib import Path; " + c]
                                                    for c in checks])
    store = TaskStore(tmp_path / "tasks.db")
    task = store.create_task(title="Save", repository="local/example", executor_kind="deterministic_fixture")
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
    wt = tmp_path / "work" / task.id
    git(repo, "worktree", "add", "--detach", str(wt), "HEAD")
    branch = "nerelan/example"
    if case == "dirty_resume":
        (wt / "ANSWER").write_bytes(b"old\n")
        git(wt, "commit", "-am", f"nerelan({task.id}): deliver task {task.id}",
            "-m", f"Nerelan-Delivery-Branch: {branch}")
    original = git(wt, "rev-parse", "HEAD")
    (wt / "ANSWER").write_bytes(b"checked\n")
    if case in ("new", "ignored"):
        (wt / "NEW").write_bytes(b"new")
        if case == "ignored":
            git(wt, "check-ignore", "NEW")
            git(wt, "add", "-f", "--", "NEW")
    if case == "delete":
        (wt / "OTHER").unlink()
    if case.startswith("runtime_"):
        (wt / runtime.parent).mkdir(exist_ok=True)
        if case in ("runtime_before", "runtime_staged"):
            (wt / runtime).write_bytes(b"scratch")
            if case == "runtime_staged":
                git(wt, "add", "-f", "--", runtime.as_posix())
    if case.startswith("attach"):
        git(wt, "branch", "review")
        git(wt, "add", "ANSWER")
    if case == "attach_after_config":
        # Existing switch fixture now trips the earlier pre-reservation identity guard.
        from reverse_agent.platform_v1 import local_delivery
        original_git = local_delivery._run_git

        def switch_after_config(args, **kwargs):
            result = original_git(args, **kwargs)
            if args == ["config", "--get", "user.email"]:
                git(wt, "switch", "review")
            return result

        monkeypatch.setattr(local_delivery, "_run_git", switch_after_config)
    if case == "attach_before_commit":
        # Still exercise update-ref after the identity guard, before it locks HEAD.
        from reverse_agent.platform_v1 import local_delivery
        publish = local_delivery._publish_detached

        def switch_before_prepare(*args):
            git(wt, "switch", "review")
            return publish(*args)

        monkeypatch.setattr(local_delivery, "_publish_detached", switch_before_prepare)
    manual = case in ("hook", "pre-commit", "commit-msg", "prepare-commit-msg",
                      "post-commit", "post-index-change", "signing", "merge", "rebase", "cherry")
    gitdir = Path(git(wt, "rev-parse", "--absolute-git-dir"))
    if case == "head_lock":
        (gitdir / "HEAD.lock").touch()
    if case in ("merge", "cherry"):
        (gitdir / ("MERGE_HEAD" if case == "merge" else "CHERRY_PICK_HEAD")).write_text(original + "\n")
    if case == "rebase":
        (gitdir / "rebase-merge").mkdir()
    if case == "gitlink":
        git(repo, "clone", "--local", str(repo), str(wt / "component"))
        git(wt, "add", "--", "component")
    if case == "signing":
        git(repo, "config", "gpg.program", str(tmp_path / "no-signer"))
        git(repo, "config", "commit.gpgsign", "true")
    if case in ("hook", "pre-commit", "commit-msg", "prepare-commit-msg", "post-commit",
                "post-index-change", "sample", "veto"):
        hooks = repo / ".git" / "hooks"
        if case != "pre-commit":
            hooks = tmp_path / "hooks"
            git(repo, "config", "core.hooksPath", hooks.as_posix())
        hooks.mkdir(exist_ok=True)
        event = {"hook": "pre-commit", "sample": "pre-commit.sample",
                 "veto": "reference-transaction"}.get(case, case)
        script = "echo ran > hook-ran"
        if case == "hook":
            git(wt, "branch", "review")
            script += "\ngit symbolic-ref HEAD refs/heads/review"
        if case == "veto":
            script = 'if test "$1" = prepared; then echo veto > veto-seen; exit 1; fi'
        hook = hooks / event
        hook.write_text("#!/bin/sh\n" + script + "\n", newline="\n")
        hook.chmod(0o755)
    original_index = git(wt, "ls-files", "--stage")

    handler = _handler_factory(
        store=store, router=ExecutorRouter(), workspace_root=str(wt.parent),
        allowed_origin="http://127.0.0.1:4173",
        local_client_session=type("Session", (), {"accepts": staticmethod(lambda v: v == "fixture")})(),
    )
    try:
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            try:
                conn = HTTPConnection(*server.server_address, timeout=30)
                conn.request("POST", f"/api/tasks/{task.id}/deliver-local", json.dumps({"target_branch": branch}),
                             {"Content-Type": "application/json", "Origin": "http://127.0.0.1:4173",
                              "X-Nerelan-Client-Capability": "fixture"})
                response = conn.getresponse()
                body = json.loads(response.read())
                conn.close()
            finally:
                server.shutdown()
                thread.join()
        evidence = store.get_task(task.id).evidence_refs
        assert git(repo, "rev-parse", "HEAD") == git(repo, "rev-parse", "main")
        if case in ("clean", "report", "new", "ignored", "delete", "runtime_staged", "runtime_report", "sample", "gitlink"):
            assert response.status == 200 and body["status"] == "DELIVERED", body
            assert git(repo, "show", branch + ":ANSWER") == "checked"
            assert git(wt, "show", ":ANSWER") == "checked"
            assert git(wt, "rev-parse", "HEAD") == git(repo, "rev-parse", branch)
            expected = {"ANSWER", "OTHER"}
            if case == "gitlink":
                expected.add("component")
                assert git(repo, "ls-tree", branch, "component").startswith("160000 commit ")
            if case == "sample":
                assert not (wt / "hook-ran").exists()
            if case in ("new", "ignored"):
                expected.add("NEW")
                assert git(repo, "show", branch + ":NEW") == "new"
            if case == "ignored":
                expected.add(".gitignore")
            if case == "delete":
                expected.remove("OTHER")
            if case == "runtime_staged":
                assert git(wt, "show", ":" + runtime.as_posix()) == "scratch"
            if case == "runtime_report":
                assert (wt / runtime).read_bytes() == b"report"
            assert set(git(repo, "ls-tree", "--name-only", branch).splitlines()) == expected
            assert Path(body["manifest_path"]).is_file()
            assert len([e for e in evidence if e["category"] == "ValidationCommand"]) == len(checks)
            if case == "report":
                assert (wt / "check-report.txt").read_bytes() == b"ok"
        else:
            reason = "delivery_identity_changed"
            if manual:
                reason = "delivery_git_manual_required"
                assert not (wt / "hook-ran").exists()
                assert not evidence
                if case == "hook":
                    assert git(wt, "rev-parse", "review") == original
            if case in ("head_lock", "veto", "attach_before_commit"):
                reason = "delivery_ref_not_updated"
                if case == "veto":
                    assert (wt / "veto-seen").exists()
            if case == "dirty_resume":
                reason = "delivery_ref_uncertain"
                assert not evidence and body["validations"] == []
            if case == "attach_after_config":
                assert not store._conn.execute(
                    "SELECT 1 FROM task_evidence WHERE task_id=? AND category='LocalDeliveryIntent'",
                    (task.id,),
                ).fetchone()
            if manual or case in ("head_lock", "veto", "dirty_resume"):
                assert git(wt, "ls-files", "--stage") == original_index
                assert (wt / "ANSWER").read_bytes() == b"checked\n"
            if case.startswith("attach"):
                assert git(wt, "symbolic-ref", "HEAD") == "refs/heads/review"
                assert git(wt, "rev-parse", "review") == original
                assert git(wt, "show", ":ANSWER") == "checked"
                assert (wt / "ANSWER").read_bytes() == b"checked\n"
                assert not (wt / "later").exists()
            assert response.status == 409 and body["reason"] == reason, body
            assert not git(repo, "branch", "--list", branch)
            assert git(wt, "rev-parse", "HEAD") == original
            assert not (tmp_path / "deliveries").exists()
            assert not any(e["category"] == "LocalDelivery" or
                           (e["category"] == "ValidationCommand" and e["status"] == "PASSED") for e in evidence)
            if case == "restore":
                assert (wt / "ANSWER").read_bytes() == b"formatted\n"
    finally:
        store._conn.close()

@pytest.mark.parametrize("case", ["stale", "attached", "detached"])
def test_real_head_transaction(tmp_path, case):
    from reverse_agent.platform_v1.local_delivery import _publish_detached

    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.name", "Fixture")
    git(tmp_path, "config", "user.email", "fixture@example.invalid")
    git(tmp_path, "commit", "--allow-empty", "-m", "initial")
    old = git(tmp_path, "rev-parse", "HEAD")
    new = git(tmp_path, "commit-tree", "HEAD^{tree}", "-p", old, "-m", "candidate")
    if case != "attached":
        git(tmp_path, "switch", "--detach")
    expected = new if case == "stale" else old
    result = _publish_detached(tmp_path, expected, new)
    assert result == ("" if case == "detached" else "delivery_ref_not_updated")
    assert git(tmp_path, "rev-parse", "main") == old
    assert git(tmp_path, "rev-parse", "HEAD") == (new if case == "detached" else old)
    assert git(tmp_path, "rev-parse", "--abbrev-ref", "HEAD") == ("main" if case == "attached" else "HEAD")
    assert not (tmp_path / ".git/HEAD.lock").exists()


def test_projection_never_recurses_into_replacement_directory(tmp_path):
    from reverse_agent.platform_v1.local_delivery import _delivery_tree

    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.name", "Fixture")
    git(tmp_path, "config", "user.email", "fixture@example.invalid")
    git(tmp_path, "commit", "--allow-empty", "-m", "initial")
    git(tmp_path, "switch", "--detach")
    base = git(tmp_path, "rev-parse", "HEAD")
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "report").write_bytes(b"excluded")
    tree = _delivery_tree(tmp_path, base, ["folder"])
    assert not tree or not git(tmp_path, "ls-tree", "-r", tree)


def test_projection_preserves_directory_symlink(tmp_path):
    from reverse_agent.platform_v1.local_delivery import _delivery_tree

    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.name", "Fixture")
    git(tmp_path, "config", "user.email", "fixture@example.invalid")
    git(tmp_path, "config", "core.symlinks", "true")
    git(tmp_path, "commit", "--allow-empty", "-m", "initial")
    git(tmp_path, "switch", "--detach")
    base = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "folder").mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to("folder", target_is_directory=True)
    except OSError:
        pytest.skip("OS directory symlinks unavailable")
    tree = _delivery_tree(tmp_path, base, ["link"])
    assert tree and git(tmp_path, "ls-tree", tree, "link").startswith("120000 blob ")


@pytest.mark.parametrize("case, profile", [
    (case, profile)
    for case in ("pending", "restaged", "synced", "runtime", "recorded", "diff_error", "corrupt", "late_error")
    for profile in (False, True)
] + [("index_success", False), ("index_failure", False), ("visible_runtime", True)])
def test_retry_after_head_publication_checks_real_index(tmp_path, monkeypatch, case, profile):
    from reverse_agent.platform_v1 import local_delivery

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "ANSWER").write_bytes(b"base\n")
    git(repo, "add", "ANSWER")
    git(repo, "commit", "-m", "base")
    registry = tmp_path / "projects.json"
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(registry))
    counter = tmp_path / "calls"
    if profile:
        from reverse_agent.platform_v1 import functional_validation
        from reverse_agent.platform_v1.repository_workspace import register_desktop_project

        (repo / "test_answer.py").write_bytes(b"def test_ok(): assert True\n")
        if case == "runtime":
            # The profile snapshots every nonignored working file, independently
            # of the real index. Only the unrelated staged entry should differ.
            (repo / ".gitignore").write_bytes(b".coverage\n")
            git(repo, "add", ".gitignore")
        git(repo, "add", "test_answer.py")
        git(repo, "commit", "-m", "profile fixture")
        project = register_desktop_project(registry, str(repo), "python_pytest")
        check = functional_validation.check_local_delivery

        def counted(*args, **kwargs):
            with counter.open("ab") as stream:
                stream.write(b"x")
            return check(*args, **kwargs)

        monkeypatch.setattr(functional_validation, "check_local_delivery", counted)
    else:
        script = ("from pathlib import Path; import sys; p = Path(sys.argv[1]); "
                  "p.open('ab').write(b'x'); raise SystemExit(int(sys.argv[2] == 'pending' and p.stat().st_size > 1))")
        commands = [[sys.executable, "-c", script, str(counter), case]]
        if case in ("index_success", "index_failure"):
            # Only on retry: stage the parent version without modifying the file.
            script = (
                "from pathlib import Path; import subprocess, sys; p = Path(sys.argv[1]); "
                "p.open('ab').write(b'x'); retry = p.stat().st_size > 1; "
                "retry and subprocess.run(['git','reset','-q','HEAD^','--','ANSWER'],check=True); "
                "raise SystemExit(int(retry and sys.argv[2] == 'index_failure'))"
            )
            commands = [
                [sys.executable, "-c", script, str(counter), case],
                [sys.executable, "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).open('ab').write(b'y')",
                 str(tmp_path / "second")],
            ]
        project = register_project_workspace(
            registry, repository="local/example", repo_dir=repo, mode="local",
            validation_commands=commands,
        )
    store = TaskStore(tmp_path / "tasks.db")
    task = store.create_task(title="Save", repository=project.repository, executor_kind="deterministic_fixture")
    store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
    wt = tmp_path / "work" / task.id
    git(repo, "worktree", "add", "--detach", str(wt), "HEAD")
    (wt / "ANSWER").write_bytes(b"checked\n")
    branch = "nerelan/example"
    handler = _handler_factory(
        store=store, router=ExecutorRouter(), workspace_root=str(wt.parent),
        allowed_origin="http://127.0.0.1:4173",
        local_client_session=type("Session", (), {"accepts": staticmethod(lambda v: v == "fixture")})(),
    )

    # Keep legacy branch-only callers for unresolved and unsafe states.
    # Explicit recovery requires a real ID bound at the original Save.
    attempt = "fixture-attempt-123456789"
    explicit = case in ("recorded", "late_error", "index_success", "index_failure", "synced",
                        "runtime", "visible_runtime")
    payload = {"target_branch": branch}
    if explicit:
        payload["save_attempt_id"] = attempt

    def save(recovery=None):
        conn = HTTPConnection(*server.server_address, timeout=30)
        try:
            route = "delivery-recovery" if recovery else "deliver-local"
            conn.request("POST", f"/api/tasks/{task.id}/{route}", json.dumps(recovery or payload),
                         {"Content-Type": "application/json", "Origin": "http://127.0.0.1:4173",
                          "X-Nerelan-Client-Capability": "fixture"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    real_git = local_delivery._run_git

    def interrupted(args, **kwargs):
        if args[:2] == ["--literal-pathspecs", "reset"]:
            raise OSError("simulated interruption before index synchronization")
        return real_git(args, **kwargs)

    probes = []

    def unreadable(args, **kwargs):
        if "diff" in args and "--cached" in args:
            probes.append(1)
            if case != "late_error" or counter.read_bytes() == b"xx":
                raise OSError("simulated index read error")
        return real_git(args, **kwargs)

    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            if case == "recorded":
                assert save()[0] == 200
            else:
                with monkeypatch.context() as patch:
                    patch.setattr(local_delivery, "_run_git", interrupted)
                    status, body = save()
                assert status == 409 and body["reason"] == "delivery_index_uncertain"
                assert git(wt, "show", ":ANSWER") == "base"
                initial = store.get_task(task.id).evidence_refs
                assert [(e["category"], e["status"]) for e in initial] == (
                    [("ValidationCommand", "PASSED")] if profile else []
                )
            head = git(wt, "rev-parse", "HEAD")
            assert git(wt, "show", "HEAD:ANSWER") == "checked"
            if case in ("restaged", "recorded"):
                (wt / "ANSWER").write_bytes(b"my pending edit\n")
                git(wt, "add", "ANSWER")
                (wt / "ANSWER").write_bytes(b"checked\n")
            if case in ("synced", "runtime", "visible_runtime", "diff_error", "late_error", "corrupt", "index_success", "index_failure"):
                git(wt, "add", "ANSWER")
            if case in ("runtime", "visible_runtime"):
                (wt / ".coverage").write_bytes(b"scratch")
                git(wt, "add", "-f", ".coverage")
            if case in ("diff_error", "late_error"):
                monkeypatch.setattr(local_delivery, "_run_git", unreadable)
            index = git(wt, "ls-files", "--stage")
            gitdir = Path(git(wt, "rev-parse", "--absolute-git-dir"))
            if case == "corrupt":
                (gitdir / "index").write_bytes(b"truncated")

            def snapshot():
                return (
                    (gitdir / "HEAD").read_bytes(), (gitdir / "index").read_bytes(),
                    git(repo, "show-ref"), store.get_task(task.id).evidence_refs,
                    {p.relative_to(wt): p.read_bytes() for p in wt.rglob("*") if p.is_file()},
                    {p: (p.read_bytes(), p.stat().st_mtime_ns)
                     for p in (tmp_path / "deliveries").rglob("*") if p.is_file()},
                    store._conn.total_changes,
                )

            forbidden = []

            def no_publish(*args, **kwargs):
                forbidden.append("publish")
                raise AssertionError("must not publish again")

            guarded = local_delivery._run_git

            def no_reset(args, **kwargs):
                if "reset" in args:
                    forbidden.append("reset")
                    raise AssertionError("must not reset again")
                return guarded(args, **kwargs)

            monkeypatch.setattr(local_delivery, "_publish_detached", no_publish)
            monkeypatch.setattr(local_delivery, "_run_git", no_reset)
            before = snapshot()
            status, body = save()
            assert not forbidden and counter.read_bytes() == b"x"
            assert snapshot() == before
            assert git(wt, "rev-parse", "HEAD") == head
            if case != "corrupt":
                assert git(wt, "ls-files", "--stage") == index
            assert (wt / "ANSWER").read_bytes() == b"checked\n"
            if case == "recorded":
                assert status == 200 and body["commit_sha"] == head
                assert git(repo, "rev-parse", branch) == head
                assert len(before[5]) == 2
                return

            assert status == 409 and body["validations"] == []
            unsafe = case in ("pending", "restaged", "diff_error", "corrupt")
            assert body["reason"] == ("delivery_index_uncertain" if unsafe else "delivery_ref_uncertain")
            assert not git(repo, "branch", "--list", branch)
            assert not (tmp_path / "deliveries").exists()
            if case == "diff_error":
                assert probes
            if not explicit:
                return

            # Only the second owner action may revalidate the existing candidate.
            prepare = {"action": "prepare", "save_attempt_id": attempt}
            code, challenge = save(prepare)
            if case in ("runtime", "visible_runtime"):
                assert code == 409 and challenge == {
                    "error": "delivery_recovery_unverified", "error_class": "conflict", "retryable": False,
                }
                assert snapshot() == before and counter.read_bytes() == b"x" and not forbidden
                return
            assert code == 200 and challenge["state"] == "CONFIRM_REQUIRED", challenge
            assert snapshot() == before and counter.read_bytes() == b"x"
            code, result = save(dict(prepare, action="resume", confirm=True,
                                     nonce=challenge["nonce"], binding=challenge["binding"]))
            assert not forbidden and counter.read_bytes() == b"xx", result
            assert git(wt, "rev-parse", "HEAD") == head
            after = snapshot()
            assert after[0] == before[0] and after[4] == before[4]
            if case == "synced":
                assert (code, result) == (200, {"status": "DELIVERED", "commit_sha": head})
                assert git(repo, "rev-parse", branch) == head
                assert after[1] == before[1] and len(after[5]) == 2
                assert sum(e["category"] == "LocalDelivery" for e in after[3]) == 1
                return
            assert code == 409
            assert after[2] == before[2] and not after[5]
            assert not (tmp_path / "deliveries").exists()
            if case == "late_error":
                assert probes and result["error"] == "delivery_index_uncertain"
                assert after == before
            else:
                assert result["error"] == ("delivery_index_uncertain" if case == "index_failure"
                                           else "delivery_recovery_unverified")
                assert (tmp_path / "second").read_bytes() == b"y"
                assert git(wt, "show", ":ANSWER") == "base"
                assert [(e["category"], e["status"]) for e in after[3]] == (
                    [("ValidationCommand", "FAILED")] if case == "index_failure" else []
                )
        finally:
            server.shutdown()
            thread.join()
            store._conn.close()
