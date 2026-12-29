"""Provider-free tests for multi-project workspace registry and GitHub-independent local delivery."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from reverse_agent.platform_v1.local_delivery import deliver_local_workspace
from reverse_agent.platform_v1.repository_workspace import (
    RepositoryWorkspaceError,
    list_project_workspaces,
    register_project_workspace,
    register_desktop_project,
    resolve_repository_workspace,
    unregister_project_workspace,
)
from reverse_agent.platform_v1.run_store import TaskStore


def _git(args: list[str], cwd: Path) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo(path: Path, *, origin_url: str | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(["init", "-b", "main"], path)
    _git(["config", "user.email", "test@nerelan.local"], path)
    _git(["config", "user.name", "Nerelan Test"], path)
    if origin_url:
        _git(["remote", "add", "origin", origin_url], path)
    (path / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (path / "test_app.py").write_text(
        "from app import add\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(["add", "."], path)
    _git(["commit", "-m", "init"], path)
    return path


def test_single_host_manages_multiple_independent_projects_github_and_local(tmp_path: Path):
    reg = tmp_path / "project_workspaces.json"
    gh_repo = _init_repo(tmp_path / "repo_gh", origin_url="https://github.com/dddd2024/Nerelan.git")
    local_repo = _init_repo(tmp_path / "repo_local", origin_url=None)  # No GitHub remote at all!
    other_repo = _init_repo(tmp_path / "repo_other", origin_url=None)

    register_project_workspace(reg, repository="dddd2024/Nerelan", repo_dir=gh_repo, mode="github")
    register_project_workspace(
        reg,
        repository="local/csvstats",
        repo_dir=local_repo,
        mode="local",
        validation_commands=[[sys.executable, "-m", "pytest", "-q"]],
    )

    listed = list_project_workspaces(reg)
    assert [e.repository for e in listed] == ["dddd2024/Nerelan", "local/csvstats"]

    env = {"REVERSE_AGENT_PROJECT_REGISTRY": str(reg)}
    b_gh = resolve_repository_workspace("dddd2024/Nerelan", environ=env)
    b_loc = resolve_repository_workspace("local/csvstats", environ=env)
    assert b_gh.repo_dir == gh_repo.resolve() and b_gh.mode == "github"
    assert b_loc.repo_dir == local_repo.resolve() and b_loc.mode == "local"

    # Linked worktree of local_repo is accepted via --git-common-dir proof
    wt = tmp_path / "wt_local"
    _git(["worktree", "add", "--detach", str(wt), "HEAD"], local_repo)
    try:
        b_wt = resolve_repository_workspace("local/csvstats", source_dir=wt, environ=env)
        assert b_wt.repo_dir == wt.resolve() and b_wt.mode == "local"
    finally:
        _git(["worktree", "remove", "--force", str(wt)], local_repo)

    # Unrelated local repo passed as source_dir is rejected (fail closed)
    with pytest.raises(RepositoryWorkspaceError) as exc:
        resolve_repository_workspace("local/csvstats", source_dir=other_repo, environ=env)
    assert exc.value.code == "repository_workspace_mismatch"

    # github mode refuses local repo without GitHub origin
    with pytest.raises(RepositoryWorkspaceError):
        register_project_workspace(reg, repository="local/no-origin", repo_dir=other_repo, mode="github")

    assert unregister_project_workspace(reg, "local/csvstats") is True
    assert [e.repository for e in list_project_workspaces(reg)] == ["dddd2024/Nerelan"]


@pytest.mark.parametrize(
    "autocrlf,existing,attributes,whitespace,content,expected",
    [
        pytest.param(False, False, "", None, b"new\r\n", b"new\r\n", id="new-crlf"),
        pytest.param(False, True, "", None, b"edit\r\n", b"edit\r\n", id="existing-crlf"),
        pytest.param(False, False, "", None, b"bad \r\n", None, id="trailing-space"),
        pytest.param(False, True, "", None, b"bad\t\r\n", None, id="trailing-tab"),
        pytest.param(True, False, "", None, b"new\r\n", b"new\n", id="normalized"),
        pytest.param(True, False, "-text", None, b"new\r\n", b"new\r\n", id="no-text"),
        pytest.param(False, False, "text eol=crlf", None, b"new\r\n", b"new\n", id="eol"),
        pytest.param(True, False, "binary", None, b"\x00new\r\n", b"\x00new\r\n", id="binary"),
        pytest.param(False, False, "whitespace=-cr-at-eol", None, b"new\r\n", None, id="path-policy"),
        pytest.param(False, False, "", "-cr-at-eol", b"new\r\n", None, id="explicit-policy"),
        pytest.param(False, False, "", "tab-in-indent", b"\tindent\n", None, id="indent-policy"),
    ],
)
def test_local_delivery_whitespace(tmp_path, monkeypatch, autocrlf, existing, attributes, whitespace, content, expected):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty.gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1" if whitespace is None else "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.autocrlf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(autocrlf).lower())
    if whitespace is not None:
        monkeypatch.setenv("GIT_CONFIG_KEY_1", "core.whitespace")
        monkeypatch.setenv("GIT_CONFIG_VALUE_1", whitespace)
    repo = _init_repo(tmp_path / "project")
    if existing:
        (repo / "sample.txt").write_bytes(b"original\r\n")
    if attributes:
        (repo / ".gitattributes").write_bytes(f"sample.txt {attributes}\n".encode())
    if existing or attributes:
        _git(["add", "."], repo)
        _git(["commit", "-m", "fixture"], repo)
    _check_whitespace_delivery(tmp_path, repo, content, expected)


def test_local_delivery_whitespace_lookup_error(tmp_path, monkeypatch):
    from reverse_agent.platform_v1 import local_delivery

    repo = _init_repo(tmp_path / "project")
    run = local_delivery._run_git
    lookups = []

    def fail_lookup(args, **kwargs):
        if args == ["config", "--get", "core.whitespace"]:
            lookups.append(args)
            return subprocess.CompletedProcess(args, 128, "", "config unreadable")
        return run(args, **kwargs)

    monkeypatch.setattr(local_delivery, "_run_git", fail_lookup)
    _check_whitespace_delivery(tmp_path, repo, b"clean\n", None)
    assert len(lookups) == 1


def _check_whitespace_delivery(tmp_path, repo, content, expected):
    store = TaskStore(tmp_path / "tasks.db")
    task = store.create_task(title="Save", repository="local/project", executor_kind="deterministic_fixture")
    base = _git(["rev-parse", "HEAD"], repo)
    config = repo / ".git" / "config"
    before = config.read_bytes()
    wt = tmp_path / task.id
    _git(["worktree", "add", "--detach", str(wt), base], repo)
    try:
        sample = wt / "sample.txt"
        sample.write_bytes(content)

        def snapshot():
            return (
                (Path(_git(["rev-parse", "--absolute-git-dir"], wt)) / "HEAD").read_bytes(),
                _git(["ls-files", "--stage", "-z"], wt),
                _git(["show-ref"], repo),
                {file.relative_to(wt): file.read_bytes() for file in wt.rglob("*") if file.is_file()},
                store.get_task(task.id).evidence_refs,
            )

        original = snapshot()
        result = deliver_local_workspace(
            store, task_id=task.id, goal_id="goal-test", worktree_path=wt, repo_dir=repo,
            delivery_root=tmp_path / "deliveries", validation_commands=[[sys.executable, "-IB", "-c", "pass"]],
        )
        assert config.read_bytes() == before
        assert sample.read_bytes() == content
        assert _git(["rev-parse", "main"], repo) == base
        receipts = [e for e in store.get_task(task.id).evidence_refs if e["category"] == "LocalDelivery"]
        if expected is None:
            assert (result.status, result.reason) == ("FAILED", "git_diff_check_failed")
            assert _git(["rev-parse", "HEAD"], wt) == base
            assert _git(["branch", "--format=%(refname:short)"], repo) == "main"
            assert not receipts
            assert snapshot() == original
            assert not (tmp_path / "deliveries").exists()
        else:
            assert result.status == "DELIVERED", result
            assert len(receipts) == 1
            assert _git(["rev-parse", result.branch], repo) == result.commit_sha
            blob = subprocess.check_output(["git", "show", f"{result.commit_sha}:sample.txt"], cwd=repo)
            assert blob == expected
            assert subprocess.check_output(["git", "show", ":sample.txt"], cwd=wt) == expected
    finally:
        store._conn.close()
        _git(["worktree", "remove", "--force", str(wt)], repo)


def test_local_delivery_validates_commits_branch_and_exports_applicable_patch(tmp_path: Path):
    repo = _init_repo(tmp_path / "csvstats", origin_url=None)
    (repo / "legacy.txt").write_bytes(b"caf\xe9 avant\n")
    _git(["add", "--", "legacy.txt"], repo)
    _git(["commit", "-m", "add legacy encoded text"], repo)
    store = TaskStore(tmp_path / "tasks.db")
    task = store.create_task(
        title="Add multiply",
        repository="local/csvstats",
        executor_kind="deterministic_fixture",
    )
    wt = tmp_path / "workspaces" / task.id
    _git(["worktree", "add", "--detach", str(wt), "HEAD"], repo)
    try:
        (wt / "app.py").write_text(
            "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
            encoding="utf-8",
        )
        (wt / "test_app.py").write_text(
            "from app import add, mul\n"
            "def test_add():\n    assert add(1, 2) == 3\n"
            "def test_mul():\n    assert mul(3, 4) == 12\n",
            encoding="utf-8",
        )
        (wt / "legacy.txt").write_bytes(b"caf\xe9 apr\xe8s\n")
        runtime = wt / ".platform_v1_runtime" / "scratch"
        runtime.parent.mkdir()
        runtime.write_text("staged runtime only\n", encoding="utf-8")
        _git(["add", "-f", "--", str(runtime.relative_to(wt))], wt)
        res = deliver_local_workspace(
            store,
            task_id=task.id,
            goal_id="goal-local-1",
            worktree_path=wt,
            repo_dir=repo,
            delivery_root=tmp_path / "deliveries",
            validation_commands=[[sys.executable, "-m", "pytest", "-q"]],
        )
        assert res.status == "DELIVERED"
        assert res.branch.startswith("nerelan/goal-local-1-")
        assert res.commit_sha
        assert set(res.changed_files) == {"app.py", "legacy.txt", "test_app.py"}
        assert len(res.validations) == 1 and res.validations[0].returncode == 0

        # Non-destructive: main in repo did NOT move, delivery branch points to commit_sha
        assert _git(["rev-parse", "main"], repo) != res.commit_sha
        assert _git(["rev-parse", res.branch], repo) == res.commit_sha

        # Exported patch applies cleanly to main, and manifest is valid JSON
        patch_file = Path(res.patch_path)
        manifest_file = Path(res.manifest_path)
        assert patch_file.exists() and manifest_file.exists()
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        assert manifest["commit_sha"] == res.commit_sha
        assert set(manifest["changed_files"]) == {"app.py", "legacy.txt", "test_app.py"}
        assert set(_git(["diff-tree", "--no-commit-id", "--name-only", "-r", res.commit_sha], wt).splitlines()) == {
            "app.py", "legacy.txt", "test_app.py",
        }
        patch = patch_file.read_bytes()
        assert b".platform_v1_runtime" not in patch
        assert b"caf\xe9 apr\xe8s" in patch
        assert _git(["diff", "--cached", "--name-only"], wt) == ".platform_v1_runtime/scratch"
        assert runtime.read_text(encoding="utf-8") == "staged runtime only\n"
        _git(["apply", "--check", str(patch_file)], repo)

        # TaskStore persisted BOTH ValidationCommand and LocalDelivery evidence
        updated = store.get_task(task.id)
        categories = {ev["category"] for ev in updated.evidence_refs}
        assert "ValidationCommand" in categories
        assert "LocalDelivery" in categories
    finally:
        _git(["worktree", "remove", "--force", str(wt)], repo)


def test_local_delivery_fails_closed_on_validation_failure_and_protected_branch(tmp_path: Path):
    repo = _init_repo(tmp_path / "broken", origin_url=None)
    store = TaskStore(tmp_path / "tasks.db")
    task = store.create_task(
        title="Broken change",
        repository="local/broken",
        executor_kind="deterministic_fixture",
    )
    wt = tmp_path / "workspaces" / task.id
    _git(["worktree", "add", "--detach", str(wt), "HEAD"], repo)
    try:
        # Protected branch refused immediately
        prot = deliver_local_workspace(
            store,
            task_id=task.id,
            goal_id="goal-b",
            worktree_path=wt,
            repo_dir=repo,
            delivery_root=tmp_path / "deliveries",
            target_branch="main",
        )
        assert prot.status == "FAILED" and prot.reason == "protected_or_invalid_delivery_branch"

        # Validation failure -> fail closed, no branch/patch created, failed evidence persisted
        (wt / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        res = deliver_local_workspace(
            store,
            task_id=task.id,
            goal_id="goal-b",
            worktree_path=wt,
            repo_dir=repo,
            delivery_root=tmp_path / "deliveries",
            validation_commands=[[sys.executable, "-m", "pytest", "-q"]],
        )
        assert res.status == "FAILED"
        assert res.reason == "validation_command_failed"
        assert not res.commit_sha
        assert not (tmp_path / "deliveries" / "goal-b").exists()
        updated = store.get_task(task.id)
        assert any(ev["category"] == "ValidationCommand" for ev in updated.evidence_refs)
    finally:
        _git(["worktree", "remove", "--force", str(wt)], repo)


def test_context_builder_accepts_registered_local_worktree_and_rejects_unrelated(tmp_path: Path, monkeypatch):
    from reverse_agent.platform_v1.context_builder import ContextBuilderError, _check_origin

    reg = tmp_path / "project_workspaces.json"
    local_repo = _init_repo(tmp_path / "local_proj", origin_url=None)
    other_repo = _init_repo(tmp_path / "other_proj", origin_url=None)
    register_project_workspace(reg, repository="local/proj", repo_dir=local_repo, mode="local")
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(reg))

    wt = tmp_path / "wt_proj"
    _git(["worktree", "add", "--detach", str(wt), "HEAD"], local_repo)
    try:
        # Both main repo and its linked worktree pass ContextBuilder origin check
        _check_origin(local_repo, "local/proj")
        _check_origin(wt, "local/proj")
        # Unrelated local repo still fails closed with context_repository_mismatch
        with pytest.raises(ContextBuilderError) as exc:
            _check_origin(other_repo, "local/proj")
        assert exc.value.code == "context_repository_mismatch"
    finally:
        _git(["worktree", "remove", "--force", str(wt)], local_repo)


def test_security_guards_downgrade_confinement_traversal_and_missing_validator(tmp_path: Path):
    reg = tmp_path / "project_workspaces.json"
    gh_repo = _init_repo(tmp_path / "gh_repo", origin_url="https://github.com/dddd2024/Nerelan.git")
    other_repo = _init_repo(tmp_path / "other_repo", origin_url=None)

    # 1. Downgrading a github registration to local is refused
    register_project_workspace(reg, repository="dddd2024/Nerelan", repo_dir=gh_repo, mode="github")
    with pytest.raises(RepositoryWorkspaceError) as exc:
        register_project_workspace(reg, repository="dddd2024/Nerelan", repo_dir=other_repo, mode="local")
    assert exc.value.code == "project_workspace_mode_downgrade_refused"

    store = TaskStore(tmp_path / "tasks.db")
    task = store.create_task(title="Sec test", repository="local/other", executor_kind="deterministic_fixture")

    # 2. Main checkout refused as worktree_path
    r_main = deliver_local_workspace(
        store, task_id=task.id, goal_id="goal-sec", worktree_path=other_repo,
        repo_dir=other_repo, delivery_root=tmp_path / "deliveries",
    )
    assert r_main.status == "FAILED" and r_main.reason == "worktree_cannot_be_main_checkout"

    # 3. Unrelated repo refused as worktree_path
    r_unrel = deliver_local_workspace(
        store, task_id=task.id, goal_id="goal-sec", worktree_path=gh_repo,
        repo_dir=other_repo, delivery_root=tmp_path / "deliveries",
    )
    assert r_unrel.status == "FAILED" and r_unrel.reason == "worktree_repository_mismatch"

    # 4. Path traversal goal_id refused
    wt = tmp_path / "wt_sec"
    _git(["worktree", "add", "--detach", str(wt), "HEAD"], other_repo)
    try:
        r_trav = deliver_local_workspace(
            store, task_id=task.id, goal_id="../escape", worktree_path=wt,
            repo_dir=other_repo, delivery_root=tmp_path / "deliveries",
        )
        assert r_trav.status == "FAILED" and r_trav.reason == "invalid_delivery_identifier"

        # 5. Non-nerelan/ target_branch and leading-dash target_branch refused
        for bad_branch in ("develop", "-f", "nerelan/../main"):
            r_br = deliver_local_workspace(
                store, task_id=task.id, goal_id="goal-sec", worktree_path=wt,
                repo_dir=other_repo, delivery_root=tmp_path / "deliveries",
                target_branch=bad_branch,
            )
            assert r_br.status == "FAILED" and r_br.reason == "protected_or_invalid_delivery_branch"

        # 6. Missing executable in validation_commands fails closed cleanly (no unhandled FileNotFoundError)
        (wt / "app.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
        r_missing = deliver_local_workspace(
            store, task_id=task.id, goal_id="goal-sec", worktree_path=wt,
            repo_dir=other_repo, delivery_root=tmp_path / "deliveries",
            validation_commands=[["nonexistent_binary_xyz_12345", "--version"]],
        )
        assert r_missing.status == "FAILED" and r_missing.reason == "validation_command_failed"
        assert len(r_missing.validations) == 1 and r_missing.validations[0].returncode == -1
    finally:
        _git(["worktree", "remove", "--force", str(wt)], other_repo)


def test_native_selection_preserves_identity_and_existing_checks(tmp_path: Path):
    reg = tmp_path / "projects.json"
    a, b = (_init_repo(tmp_path / name / "练习") for name in ("a", "b"))
    first = register_desktop_project(reg, str(a), "")
    second = register_desktop_project(reg, str(b), "npm_test")
    assert first.repository.startswith("local/") and second.repository != first.repository
    assert register_desktop_project(reg, str(a), "python_pytest").repository == first.repository
    assert register_desktop_project(reg, str(a), "").validation_profile == "python_pytest"
    before = reg.read_bytes()
    with pytest.raises(RepositoryWorkspaceError, match="project_workspace_conflict"):
        register_desktop_project(reg, str(a), "npm_test")
    with pytest.raises(RepositoryWorkspaceError, match="project_already_registered"):
        register_project_workspace(reg, repository=first.repository, repo_dir=b, create_only=True)
    with pytest.raises(RepositoryWorkspaceError, match="project_validation_unavailable"):
        register_desktop_project(reg, str(a), "custom")
    (a / "sub").mkdir()
    with pytest.raises(RepositoryWorkspaceError, match="repository_workspace_invalid"):
        register_desktop_project(reg, str(a / "sub"), "")
    _git(["init", "empty"], tmp_path)
    with pytest.raises(RepositoryWorkspaceError, match="local_project_head_required"):
        register_desktop_project(reg, str(tmp_path / "empty"), "")
    assert reg.read_bytes() == before


def test_native_selection_does_not_repurpose_registered_projects(tmp_path: Path):
    reg = tmp_path / "projects.json"
    a = _init_repo(tmp_path / "github", origin_url="https://github.com/test/demo.git")
    b = _init_repo(tmp_path / "app")
    register_project_workspace(reg, repository="test/demo", repo_dir=a, mode="github")
    existing = register_project_workspace(reg, repository="me/app", repo_dir=b, validation_commands=[["my-check"]])
    before = reg.read_bytes()
    for root in (a, b):
        with pytest.raises(RepositoryWorkspaceError, match="project_workspace_conflict"):
            register_desktop_project(reg, str(root), "python_pytest")
    assert register_desktop_project(reg, str(b), "") == existing
    assert reg.read_bytes() == before

    # Old records can omit the branch. Resolve it for the chooser without changing host settings.
    old = json.loads(reg.read_text(encoding="utf-8"))
    del old["projects"]["me/app"]["default_branch"]
    reg.write_text(json.dumps(old), encoding="utf-8")
    assert register_desktop_project(reg, str(b), "") == existing
    assert json.loads(reg.read_text(encoding="utf-8")) == old


def test_delivery_check_requires_real_tests_and_unchanged_result(tmp_path: Path):
    from reverse_agent.platform_v1.functional_validation import check_local_delivery

    repo = _init_repo(tmp_path / "app")
    head = _git(["rev-parse", "HEAD"], repo)
    (repo / "test_app.py").write_text("def test_skip():\n    import pytest\n    pytest.skip()\n")
    assert check_local_delivery("python_pytest", repo, head)[0] != 0
    (repo / "test_app.py").write_text("def test_edit():\n    open('app.py', 'w').close()\n")
    assert check_local_delivery("python_pytest", repo, head)[2] == "functional_artifact_changed_during_checks"


def test_local_pytest_excludes_only_verified_native_scratch(tmp_path: Path, monkeypatch):
    import os
    from reverse_agent.platform_v1.functional_validation import check_local_delivery

    repo = _init_repo(tmp_path / "app").resolve()
    head = _git(["rev-parse", "HEAD"], repo)
    scratch = repo / ".nt-0123456789ab"
    blocked = scratch / "pytest-of-user"
    blocked.mkdir(parents=True)
    (scratch / ".gitignore").write_text("*\n")
    (scratch / "test_noise.py").write_text("def test_noise(): assert False\n")
    # Even projects overriding pytest's default hidden directory exclusion must skip scratch.
    (repo / "pytest.ini").write_text("[pytest]\nnorecursedirs = .git\n")
    scan = os.scandir

    def windows_temp(path):
        if not isinstance(path, int) and Path(path) == blocked:
            raise PermissionError(13, "denied", str(path))
        return scan(path)

    monkeypatch.setattr(os, "scandir", windows_temp)
    rc, summary, reason, tree = check_local_delivery("python_pytest", repo, head)
    assert len(tree) == 40
    assert (rc, summary, reason) == (0, "通过 1，失败 0，跳过 0", "")
    (scratch / ".gitignore").write_text("pytest-of-user/\n")
    assert check_local_delivery("python_pytest", repo, head)[0] != 0


@pytest.mark.parametrize("phase", ["after_validation", "dirty_resume", "clean_resume"])
def test_profile_delivery_binds_receipt_to_checked_tree(tmp_path: Path, monkeypatch, phase):
    repo = _init_repo(tmp_path / "app")
    store = TaskStore(tmp_path / "tasks.db")
    task = store.create_task(title="Fix sum", repository="local/sum", executor_kind="deterministic_fixture")
    wt = tmp_path / "work" / task.id
    _git(["worktree", "add", "--detach", str(wt), "HEAD"], repo)
    branch = "nerelan/verified"
    valid = "def add(a, b): return b + a\n"
    invalid = "def add(a, b): return a - b\n"
    (wt / "app.py").write_text(valid, encoding="utf-8")
    if phase == "after_validation":
        persist = store.add_evidence

        def mutate(*args, **kwargs):
            result = persist(*args, **kwargs)
            if kwargs.get("category") == "ValidationCommand":
                (wt / "app.py").write_text(invalid, encoding="utf-8")
            return result

        monkeypatch.setattr(store, "add_evidence", mutate)
    else:
        if phase == "dirty_resume":
            (wt / "app.py").write_text(invalid, encoding="utf-8")
        _git(["commit", "-am", f"nerelan(g1): deliver task {task.id}",
              "-m", f"Nerelan-Delivery-Branch: {branch}"], wt)
        (wt / "app.py").write_text(valid, encoding="utf-8")

    result = deliver_local_workspace(store, task_id=task.id, goal_id="g1", worktree_path=wt, repo_dir=repo,
                                     delivery_root=tmp_path / "deliveries", target_branch=branch,
                                     validation_profile="python_pytest")
    # A delivery-looking commit alone does not establish authority, even when clean.
    assert result.status == "FAILED"
    assert result.reason == ("delivery_identity_changed" if phase == "after_validation" else "delivery_ref_uncertain")
    if phase != "after_validation":
        assert not result.validations and not store.get_task(task.id).evidence_refs
        assert (wt / "app.py").read_text(encoding="utf-8") == valid
    assert not _git(["branch", "--list", branch], repo)
    assert not (tmp_path / "deliveries").exists()
    assert not any(r["category"] == "LocalDelivery" for r in store.get_task(task.id).evidence_refs)


@pytest.mark.parametrize("use_picker", [True, False])
def test_http_projects_and_deliver_local_endpoints(tmp_path: Path, tmp_path_factory, monkeypatch, use_picker: bool):
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter
    from reverse_agent.platform_v1.task_service import _handler_factory

    repo = _init_repo(tmp_path / "http_proj", origin_url=None)
    store = TaskStore(tmp_path / "http.db")
    ws_root = tmp_path / "ws_http"
    ws_root.mkdir()
    reg = tmp_path / "project_workspaces.json"
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(reg))

    handler_cls = _handler_factory(
        store=store,
        router=ExecutorRouter(),
        allowed_origin="http://127.0.0.1:4173",
        local_client_session=type("S", (), {"accepts": staticmethod(lambda v: v == "test-cap")})(),
        workspace_root=str(ws_root),
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def req(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        r = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            method=method,
            headers={
                "Origin": "http://127.0.0.1:4173",
                "Content-Type": "application/json",
                "X-Nerelan-Client-Capability": "test-cap",
            },
        )
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    try:
        picker = "/api/projects/choose-local"
        assert req("GET", "/api/projects")[1]["can_choose_local"] is False
        assert req("POST", picker, {})[0] == 503
        code, body = req("POST", picker + "?path=x", {})
        assert code == 400 and body["error"] == "project_selection_host_only"
        assert req("POST", picker + "/extra", {})[0] == 404
        choices = iter([None, (str(repo), "python_pytest")])
        handler_cls.project_picker = staticmethod(lambda: next(choices))
        assert req("GET", "/api/projects")[1]["can_choose_local"] is True
        for key in ("repo_dir", "repository", "validation_profile", "validation_commands", "allow_unvalidated"):
            assert req("POST", picker, {key: "anything"})[0] == 400
        assert req("POST", picker, {}) == (200, {"project": None})
        assert not reg.exists()
        assert req("POST", "/api/projects", {"validation_profile": "python_pytest"})[0] == 403

        # 1. POST /api/projects rejects shell validation_commands from HTTP (403)
        code, body = req("POST", "/api/projects", {
            "repository": "local/httpproj",
            "repo_dir": str(repo),
            "mode": "local",
            "validation_commands": [["echo", "pwn"]],
        })
        assert code == 403 and body["error"] == "validation_commands_host_config_only"

        # 2. POST /api/projects registers local project cleanly (200) and GET lists it
        code, body = req("POST", "/api/projects", {
            "repository": "local/httpproj",
            "repo_dir": str(repo),
            "mode": "local",
        })
        assert code == 200 and body["project"]["repository"] == "local/httpproj"
        code, body = req("GET", "/api/projects")
        assert code == 200 and [p["repository"] for p in body["projects"]] == ["local/httpproj"]

        # 3. Create task in QUEUED -> deliver-local returns 409 task_not_deliverable
        task = store.create_task(title="HTTP deliver", repository="local/httpproj", executor_kind="deterministic_fixture")
        code, body = req("POST", f"/api/tasks/{task.id}/deliver-local", {})
        assert code == 409 and body["error"] == "task_not_deliverable"

        # 4. Reject HTTP-supplied worktree_path or validation_commands (403)
        code, body = req("POST", f"/api/tasks/{task.id}/deliver-local", {"worktree_path": str(repo)})
        assert code == 403 and body["error"] == "host_derived_delivery_inputs_required"

        # 5. Mark task READY_FOR_REVIEW, edit isolated worktree
        store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
        wt = ws_root / task.id
        _git(["worktree", "add", "--detach", str(wt), "HEAD"], repo)
        try:
            (wt / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
            # 5a. HTTP cannot smuggle allow_unvalidated (403)
            code, body = req("POST", f"/api/tasks/{task.id}/deliver-local", {"allow_unvalidated": True})
            assert code == 403 and body["error"] == "allow_unvalidated_host_config_only", (code, body)

            # 5b. Without host-configured validation_commands, fails closed (409)
            code, body = req("POST", f"/api/tasks/{task.id}/deliver-local", {})
            assert code == 409 and body["reason"] == "validation_commands_required", (code, body)

            if use_picker:
                # Native selection can finish configuring an existing local registration.
                code, result = req("POST", picker, {})
                assert code == 200 and result["project"]["repository"] == "local/httpproj"
                assert "validation_commands" not in result["project"]
                assert "pytest" in result["validation_label"]
                assert req("POST", "/api/projects/unregister", {"repository": "local/httpproj"})[0] == 403
                route = f"/api/tasks/{task.id}/deliver-local"
                assert req("POST", route, {"validation_profile": ""})[0] == 403
                code, result = req("POST", route, {})
                assert code == 409 and result["reason"] == "validation_command_failed", result
                assert result["validations"][0]["returncode"] != 0
                (wt / "app.py").write_text("def add(a, b):\n    return b + a\n", encoding="utf-8")
            else:
                # 5c. Host configures validation_commands -> HTTP deliver-local runs them and returns 200 DELIVERED
                register_project_workspace(
                    reg,
                    repository="local/httpproj",
                    repo_dir=repo,
                    mode="local",
                    validation_commands=[[sys.executable, "-c", "print('http-ok')"]],
                )
            code, body = req("POST", f"/api/tasks/{task.id}/deliver-local", {})
            assert code == 200 and body["status"] == "DELIVERED", (code, body)
            if use_picker:
                assert "通过 1" in body["validations"][0]["stdout_excerpt"]
            else:
                assert "http-ok" in body["validations"][0]["stdout_excerpt"]
            assert body["branch"].startswith("nerelan/")
            assert Path(body["patch_path"]).exists()
            assert Path(body["manifest_path"]).name == f"{task.id}.manifest.json"

            # The desktop can take away either tree without changing the project.
            import os
            opened = []
            monkeypatch.setattr(os, "startfile", lambda path, verb: opened.append((path, verb)), raising=False)
            route = f"/api/tasks/{task.id}/export-local"
            assert req("POST", route, {"version": "saved"})[0] == 503
            for forged in ({"version": "saved", "path": "somewhere"}, {"version": "HEAD"}, {},
                           {"version": "original", "commit_sha": body["commit_sha"]}):
                assert req("POST", route, forged)[0] == 400
            assert req("POST", route + "?path=x", {"version": "saved"})[0] == 400
            # While exporting, a second HTTP request cannot open the project picker.
            nested = []

            def cancel_export(_):
                nested.append(req("POST", picker, {}))
                return None

            handler_cls.project_picker = staticmethod(lambda: None)
            handler_cls.version_picker = staticmethod(cancel_export)
            assert req("POST", route, {"version": "saved"}) == (200, {"cancelled": True})
            assert len(nested) == 1
            code, busy = nested[0]
            assert code == 409 and busy["error"] == "project_picker_busy"
            assert req("POST", picker, {}) == (200, {"project": None})
            handler_cls.version_picker = staticmethod(lambda _: str(repo))
            assert req("POST", route, {"version": "saved"})[1]["error"] == "local_version_destination"
            destination = tmp_path_factory.mktemp("exports")
            handler_cls.version_picker = staticmethod(lambda _: str(destination))
            before = (repo / "app.py").read_bytes()
            code, copy = req("POST", route, {"version": "saved"})
            assert code == 200, copy
            assert copy["commit_sha"] == body["commit_sha"]
            root = Path(copy["folder"])
            assert root.parent == destination and not (root / ".git").exists()
            assert (root / "app.py").read_bytes() == subprocess.check_output(
                ["git", "show", body["commit_sha"] + ":app.py"], cwd=repo)
            (root / "app.py").write_bytes(b"user change")
            assert req("POST", route, {"version": "saved"})[1]["error"] == "local_version_exists"
            code, old = req("POST", route, {"version": "original"})
            assert code == 200 and old["folder"] != copy["folder"]
            assert (Path(old["folder"]) / "app.py").read_bytes() == subprocess.check_output(
                ["git", "show", "HEAD:app.py"], cwd=repo)
            assert (root / "app.py").read_bytes() == b"user change"
            assert (repo / "app.py").read_bytes() == before
            if os.name == "nt":
                assert opened == [(copy["folder"], "explore"), (old["folder"], "explore")]

            # 5d. HTTP cannot unregister a mode="github" project or a local project with host validation_commands
            gh_repo = _init_repo(tmp_path / "http_gh", origin_url="https://github.com/dddd2024/Nerelan.git")
            register_project_workspace(reg, repository="dddd2024/Nerelan", repo_dir=gh_repo, mode="github")
            code, body = req("POST", "/api/projects/unregister", {"repository": "dddd2024/Nerelan"})
            assert code == 403 and body["error"] == "github_project_unregister_host_config_only", (code, body)
            code, body = req("POST", "/api/projects/unregister", {"repository": "local/httpproj"})
            assert code == 403 and body["error"] == "host_configured_project_unregister_forbidden", (code, body)
            code, body = req("POST", "/api/projects", {"repository": "local/httpproj", "repo_dir": str(repo), "mode": "local"})
            assert code == 409 and body["error"] == "project_already_registered", (code, body)
        finally:
            _git(["worktree", "remove", "--force", str(wt)], repo)
    finally:
        server.shutdown()
        server.server_close()


def test_local_delivery_hardening_isolation_crash_recovery_and_evidence_failure(tmp_path: Path):
    from reverse_agent.platform_v1.run_store import TaskStoreError

    repo = _init_repo(tmp_path / "hardened", origin_url=None)
    store = TaskStore(tmp_path / "tasks.db")
    t1 = store.create_task(title="Task one", repository="local/hardened", executor_kind="deterministic_fixture")
    t2 = store.create_task(title="Task two", repository="local/hardened", executor_kind="deterministic_fixture")

    wt1 = tmp_path / "ws" / t1.id
    wt2 = tmp_path / "ws" / t2.id
    _git(["worktree", "add", "--detach", str(wt1), "HEAD"], repo)
    _git(["worktree", "add", "--detach", str(wt2), "HEAD"], repo)
    try:
        # 1. Fail closed when validation_commands is omitted and allow_unvalidated=False
        (wt1 / "app.py").write_text("def add(a, b):\n    return a + b + 10\n", encoding="utf-8", newline="\n")
        r_noval = deliver_local_workspace(
            store, task_id=t1.id, goal_id="goal-shared", worktree_path=wt1,
            repo_dir=repo, delivery_root=tmp_path / "deliveries",
        )
        assert r_noval.status == "FAILED" and r_noval.reason == "validation_commands_required"

        # 2. Multi-task manifest isolation under the same goal_id
        r1 = deliver_local_workspace(
            store, task_id=t1.id, goal_id="goal-shared", worktree_path=wt1,
            repo_dir=repo, delivery_root=tmp_path / "deliveries",
            validation_commands=[[sys.executable, "-c", "print('ok1')"]],
        )
        assert r1.status == "DELIVERED"
        (wt2 / "app.py").write_text("def add(a, b):\n    return a + b + 20\n", encoding="utf-8", newline="\n")
        r2 = deliver_local_workspace(
            store, task_id=t2.id, goal_id="goal-shared", worktree_path=wt2,
            repo_dir=repo, delivery_root=tmp_path / "deliveries",
            validation_commands=[[sys.executable, "-c", "print('ok2')"]],
        )
        assert r2.status == "DELIVERED"
        assert Path(r1.manifest_path) != Path(r2.manifest_path)
        assert Path(r1.manifest_path).exists() and Path(r2.manifest_path).exists()
        assert json.loads(Path(r1.manifest_path).read_text(encoding="utf-8"))["task_id"] == t1.id
        assert json.loads(Path(r2.manifest_path).read_text(encoding="utf-8"))["task_id"] == t2.id

        # 3. Crash recovery & idempotent retry after commit: delete delivery branch and re-run
        receipt = Path(r1.manifest_path).read_bytes()
        other_branch = deliver_local_workspace(
            store, task_id=t1.id, goal_id="goal-shared", worktree_path=wt1, repo_dir=repo,
            delivery_root=tmp_path / "deliveries", target_branch="nerelan/other-target",
            validation_commands=[[sys.executable, "-c", "raise SystemExit(1)"]],
        )
        assert other_branch.reason == "delivery_identity_changed"
        assert not _git(["branch", "--list", "nerelan/other-target"], repo)
        _git(["branch", "-D", r1.branch], repo)
        before_ev_count = sum(1 for ev in store.get_task(t1.id).evidence_refs if ev["category"] == "LocalDelivery")
        r1_retry = deliver_local_workspace(
            store, task_id=t1.id, goal_id="goal-shared", worktree_path=wt1,
            repo_dir=repo, delivery_root=tmp_path / "deliveries",
            validation_commands=[[sys.executable, "-c", "raise SystemExit(1)"]],
        )
        assert Path(r1.manifest_path).read_bytes() == receipt
        assert r1_retry.status == "DELIVERED"
        assert r1_retry.commit_sha == r1.commit_sha
        assert _git(["rev-parse", r1.branch], repo) == r1.commit_sha
        after_ev_count = sum(1 for ev in store.get_task(t1.id).evidence_refs if ev["category"] == "LocalDelivery")
        assert after_ev_count == before_ev_count  # Idempotent: no duplicate LocalDelivery evidence

        # 4. Evidence persistence failure must fail closed (never report DELIVERED)
        t3 = store.create_task(title="Task three", repository="local/hardened", executor_kind="deterministic_fixture")
        wt3 = tmp_path / "ws" / t3.id
        _git(["worktree", "add", "--detach", str(wt3), "HEAD"], repo)
        try:
            (wt3 / "app.py").write_text("def add(a, b):\n    return a + b + 30\n", encoding="utf-8", newline="\n")
            store._conn.execute(
                "CREATE TEMP TRIGGER deny_delivery BEFORE INSERT ON task_evidence "
                "WHEN NEW.category='LocalDelivery' BEGIN SELECT RAISE(ABORT,'simulated_db_failure'); END")
            try:
                r3 = deliver_local_workspace(
                    store, task_id=t3.id, goal_id="goal-shared", worktree_path=wt3,
                    repo_dir=repo, delivery_root=tmp_path / "deliveries",
                    validation_commands=[[sys.executable, "-c", "print('ok3')"]],
                )
                assert r3.status == "FAILED" and r3.reason == "delivery_evidence_persist_failed"
            finally:
                store._conn.execute("DROP TRIGGER deny_delivery")
        finally:
            _git(["worktree", "remove", "--force", str(wt3)], repo)
    finally:
        _git(["worktree", "remove", "--force", str(wt1)], repo)
        _git(["worktree", "remove", "--force", str(wt2)], repo)


def test_trusted_host_wires_default_project_registry_env(tmp_path: Path, monkeypatch):
    import os
    from reverse_agent.platform_v1.trusted_host import CombinedTrustedHost

    monkeypatch.delenv("REVERSE_AGENT_PROJECT_REGISTRY", raising=False)
    repo = _init_repo(tmp_path / "host_proj", origin_url=None)
    db_path = tmp_path / "runtime" / "tasks.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    expected_reg = (db_path.parent / "project_workspaces.json").resolve()
    register_project_workspace(expected_reg, repository="local/hostproj", repo_dir=repo, mode="local")

    host = CombinedTrustedHost(
        task_db_path=str(db_path),
        model_control_port=0,
        task_api_port=0,
        vault=None,
    )
    host.start(coordinator_paused=True)
    try:
        assert Path(os.environ["REVERSE_AGENT_PROJECT_REGISTRY"]).resolve() == expected_reg
        binding = resolve_repository_workspace("local/hostproj")
        assert binding.repo_dir == repo.resolve() and binding.mode == "local"
    finally:
        host.stop()
    assert "REVERSE_AGENT_PROJECT_REGISTRY" not in os.environ


def test_adversarial_guards_shadowing_branch_clobber_subdir_and_coverage_source(tmp_path: Path):
    reg = tmp_path / "project_workspaces.json"
    gh_repo = _init_repo(tmp_path / "legacy_gh", origin_url="https://github.com/dddd2024/Nerelan.git")
    impostor = _init_repo(tmp_path / "impostor_local", origin_url=None)
    register_project_workspace(reg, repository="dddd2024/Nerelan", repo_dir=impostor, mode="local")

    # 1. Local registry entry cannot shadow a GitHub repo served by REVERSE_AGENT_REPO_DIR
    with pytest.raises(RepositoryWorkspaceError) as exc:
        resolve_repository_workspace(
            "dddd2024/Nerelan",
            environ={
                "REVERSE_AGENT_PROJECT_REGISTRY": str(reg),
                "REVERSE_AGENT_REPO_DIR": str(gh_repo),
            },
        )
    assert exc.value.code == "project_workspace_mode_downgrade_refused"

    # 1b. Empty repo_dir must fail closed (never resolve to host CWD)
    with pytest.raises(RepositoryWorkspaceError) as exc_empty:
        register_project_workspace(reg, repository="local/empty", repo_dir="", mode="local")
    assert exc_empty.value.code == "repository_workspace_invalid"

    # 1c. ContextBuilder._check_origin also refuses the shadowed state
    import os
    from reverse_agent.platform_v1.context_builder import ContextBuilderError, _check_origin
    old_reg = os.environ.get("REVERSE_AGENT_PROJECT_REGISTRY")
    old_repo = os.environ.get("REVERSE_AGENT_REPO_DIR")
    os.environ["REVERSE_AGENT_PROJECT_REGISTRY"] = str(reg)
    os.environ["REVERSE_AGENT_REPO_DIR"] = str(gh_repo)
    try:
        with pytest.raises(ContextBuilderError) as exc_cb:
            _check_origin(gh_repo, "dddd2024/Nerelan")
        assert exc_cb.value.code == "context_repository_mismatch"
    finally:
        if old_reg is None:
            os.environ.pop("REVERSE_AGENT_PROJECT_REGISTRY", None)
        else:
            os.environ["REVERSE_AGENT_PROJECT_REGISTRY"] = old_reg
        if old_repo is None:
            os.environ.pop("REVERSE_AGENT_REPO_DIR", None)
        else:
            os.environ["REVERSE_AGENT_REPO_DIR"] = old_repo

    # 2. Subdirectory of main checkout is refused as worktree_cannot_be_main_checkout
    sub = impostor / "subdir"
    sub.mkdir()
    store = TaskStore(tmp_path / "adv.db")
    t1 = store.create_task(title="Adv 1", repository="local/impostor", executor_kind="deterministic_fixture")
    r_sub = deliver_local_workspace(
        store, task_id=t1.id, goal_id="goal-adv", worktree_path=sub,
        repo_dir=impostor, delivery_root=tmp_path / "deliveries",
        validation_commands=[[sys.executable, "-c", "print('ok')"]],
    )
    assert r_sub.status == "FAILED" and r_sub.reason == "worktree_cannot_be_main_checkout"

    # 3. Existing nerelan/* branch pointing to another commit is never clobbered
    # 4. Source file named src/.coverage_helper.py is NOT silently dropped
    wt1 = tmp_path / "ws_adv" / t1.id
    _git(["worktree", "add", "--detach", str(wt1), "HEAD"], impostor)
    try:
        (wt1 / "src").mkdir()
        (wt1 / "src" / ".coverage_helper.py").write_text("X = 1\n", encoding="utf-8")
        (wt1 / ".coverage").write_text("runtime-noise\n", encoding="utf-8")
        r1 = deliver_local_workspace(
            store, task_id=t1.id, goal_id="goal-adv", worktree_path=wt1,
            repo_dir=impostor, delivery_root=tmp_path / "deliveries",
            target_branch="nerelan/shared-branch",
            validation_commands=[[sys.executable, "-c", "print('ok')"]],
        )
        assert r1.status == "DELIVERED"
        assert "src/.coverage_helper.py" in r1.changed_files
        assert ".coverage" not in r1.changed_files

        t2 = store.create_task(title="Adv 2", repository="local/impostor", executor_kind="deterministic_fixture")
        wt2 = tmp_path / "ws_adv" / t2.id
        _git(["worktree", "add", "--detach", str(wt2), "HEAD"], impostor)
        try:
            (wt2 / "app.py").write_text("def add(a, b):\n    return a + b + 99\n", encoding="utf-8")
            r2 = deliver_local_workspace(
                store, task_id=t2.id, goal_id="goal-adv", worktree_path=wt2,
                repo_dir=impostor, delivery_root=tmp_path / "deliveries",
                target_branch="nerelan/shared-branch",
                validation_commands=[[sys.executable, "-c", "print('ok')"]],
            )
            assert r2.status == "FAILED" and r2.reason == "delivery_branch_already_exists"
            assert _git(["rev-parse", "nerelan/shared-branch"], impostor) == r1.commit_sha
        finally:
            _git(["worktree", "remove", "--force", str(wt2)], impostor)
    finally:
        _git(["worktree", "remove", "--force", str(wt1)], impostor)

@pytest.mark.parametrize("legacy_source", [False, True])
def test_registered_project_root_reaches_opencode_dispatch_and_resume(tmp_path, monkeypatch, legacy_source):
    from reverse_agent.platform_v1 import durable_execution, task_execution
    from reverse_agent.platform_v1.task_runtime import ExecutorRouter

    project = _init_repo(tmp_path / "project")
    registry = tmp_path / "projects.json"
    register_project_workspace(registry, repository="local/project", repo_dir=project)
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(registry))
    if legacy_source:
        other = _init_repo(tmp_path / "other", origin_url="https://github.com/example/other")
        monkeypatch.setenv("REVERSE_AGENT_REPO_DIR", str(other))
    else:
        monkeypatch.delenv("REVERSE_AGENT_REPO_DIR", raising=False)
    store = TaskStore(tmp_path / "tasks.db")
    task = store.create_task(title="Use project", repository="local/project", executor_kind="opencode")
    service = durable_execution.DurableExecutionService(store=store, router=ExecutorRouter())

    assert Path(task_execution._build_executor_kwargs(task)["repo_dir"]) == project
    assert Path(service._build_executor_kwargs(task)["repo_dir"]) == project
    assert Path(durable_execution._build_resume_executor_kwargs(stored_task=task)["repo_dir"]) == project

def test_local_project_cannot_reach_github_publication(tmp_path, monkeypatch):
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.goal_service import GoalService
    from reverse_agent.platform_v1.publication_controller import PublicationController
    from reverse_agent.platform_v1.run_store import TaskStoreError

    repo = _init_repo(tmp_path / "local-project", origin_url="https://github.com/example/local-project")
    registry = tmp_path / "projects.json"
    register_project_workspace(registry, repository="example/local-project", repo_dir=repo, mode="local")
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(registry))

    store = TaskStore(tmp_path / "tasks.db")
    control = PlatformControlStore(store)
    task = store.create_task(title="Local change", repository="example/local-project")
    goal = GoalService(store=store, control_store=control).create({
        "title": "Local change", "objective": "Deliver locally",
        "repository": task.repository, "idempotency_key": "local-publish",
    })
    controller = PublicationController(
        store=store, control_store=control, autonomy=None,
        runner=lambda *args: pytest.fail("local project reached an outbound command"),
    )
    with pytest.raises(TaskStoreError, match="github_landing_requires_github_repository"):
        controller.publish(task.id, window_id="unused", base_branch="main", allowed_paths=["app.py"])
    with pytest.raises(TaskStoreError, match="github_landing_requires_github_repository"):
        controller.publish_artifact(task.id, window_id="unused", goal_id=goal.id)
    assert control.get_publication(task.id) is None

def test_ordinary_retry_preserves_pending_branch_after_artifact_write_failure(tmp_path, monkeypatch):
    from reverse_agent.platform_v1 import local_delivery

    repo = _init_repo(tmp_path / "project")
    store = TaskStore(tmp_path / "tasks.db")
    task = store.create_task(title="Deliver", repository="local/project")
    worktree = tmp_path / task.id
    _git(["worktree", "add", "--detach", str(worktree), "HEAD"], repo)
    (worktree / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8", newline="\n")
    args = dict(
        task_id=task.id, goal_id="goal-test", worktree_path=worktree, repo_dir=repo,
        delivery_root=tmp_path / "output",
        validation_commands=[[sys.executable, "-c", "open('check-report.txt', 'w').write('ok')"]],
    )

    def failed_write(*args):
        raise OSError("simulated artifact open failure")

    with monkeypatch.context() as attempt:
        attempt.setattr(local_delivery, "_atomic_write_bytes", failed_write)
        first = deliver_local_workspace(store, target_branch="nerelan/first", **args)
    assert first.reason == "delivery_artifact_write_failed"
    assert _git(["rev-parse", "nerelan/first"], repo) == first.commit_sha

    report = worktree / "check-report.txt"
    assert report.read_bytes() == b"ok"

    def snapshot():
        return (_git(["show-ref"], repo), _git(["rev-parse", "HEAD"], worktree),
                (Path(_git(["rev-parse", "--absolute-git-dir"], worktree)) / "index").read_bytes(),
                (worktree / "app.py").read_bytes(), report.read_bytes(), report.stat().st_mtime_ns,
                store._conn.total_changes,
                {p: p.read_bytes() for p in (tmp_path / "output").rglob("*") if p.is_file()})

    before = snapshot()
    conflicting = deliver_local_workspace(store, target_branch="nerelan/second", **args)
    assert conflicting.reason == "delivery_identity_changed"
    assert not _git(["branch", "--list", "nerelan/second"], repo)
    retry = deliver_local_workspace(store, target_branch="nerelan/first", **args)
    assert retry.status == "FAILED" and retry.reason == "delivery_ref_uncertain"
    assert not retry.validations and snapshot() == before
    assert first.commit_sha == _git(["rev-parse", "HEAD"], worktree)
    assert _git(["diff", "--name-only", "HEAD^", "HEAD"], worktree) == "app.py"
    assert _git(["status", "--porcelain"], worktree) == "?? check-report.txt"
    assert not any(e["category"] == "LocalDelivery" for e in store.get_task(task.id).evidence_refs)


@pytest.mark.parametrize("name,mode", [(".git/config", "100644"), ("link", "120000"), ("notes.txt:extra", "100644")])
def test_local_copy_rejects_special_files_before_writing(tmp_path, monkeypatch, name, mode):
    from types import SimpleNamespace
    from reverse_agent.platform_v1 import local_versions
    from reverse_agent.platform_v1.repository_workspace import RepositoryWorkspaceError

    monkeypatch.setattr(local_versions, "_base_entries", lambda *_: [SimpleNamespace(path=name, mode=mode)])
    with pytest.raises(RepositoryWorkspaceError, match="local_version_unsupported"):
        local_versions._write_version(tmp_path, "1" * 40, tmp_path)
    assert not list(tmp_path.iterdir())
