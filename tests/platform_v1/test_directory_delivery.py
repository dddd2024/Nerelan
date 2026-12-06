from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from reverse_agent.platform_v1.directory_delivery import (
    deliver_directory_task,
    diff_directory_manifests,
    snapshot_directory,
)
from reverse_agent.platform_v1.publication_controller import PublicationController
from reverse_agent.platform_v1.repository_workspace import (
    RepositoryWorkspaceError,
    register_project_workspace,
    resolve_repository_workspace,
)
from reverse_agent.platform_v1.run_store import TaskStore, TaskStoreError


def _write_dir(tmp_path: Path) -> Path:
    ws = tmp_path / "plain-project"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (ws / "README.md").write_text("# Plain project\n", encoding="utf-8")
    return ws


def test_snapshot_and_diff_directory_manifests_track_add_modify_delete(tmp_path: Path) -> None:
    ws = _write_dir(tmp_path)
    assert not (ws / ".git").exists()
    before = snapshot_directory(ws)
    assert list(before) == ["README.md", "src/app.py"]

    (ws / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    (ws / "src" / "helper.py").write_text("HELPER = True\n", encoding="utf-8")
    (ws / "README.md").unlink()

    after = snapshot_directory(ws)
    changes = diff_directory_manifests(before, after)
    assert [row["path"] for row in changes] == ["README.md", "src/app.py", "src/helper.py"]
    assert {row["path"]: row["status"] for row in changes} == {
        "README.md": "D",
        "src/app.py": "M",
        "src/helper.py": "A",
    }
    expected_sha = hashlib.sha256((ws / "src" / "app.py").read_bytes()).hexdigest()
    app_row = next(row for row in changes if row["path"] == "src/app.py")
    assert app_row["sha256"] == expected_sha


def test_deliver_directory_task_verifies_check_and_issues_canonical_receipt(tmp_path: Path) -> None:
    ws = _write_dir(tmp_path)
    before = snapshot_directory(ws)
    (ws / "src" / "app.py").write_text("VALUE = 42\n", encoding="utf-8")

    receipt = deliver_directory_task(
        ws,
        before_manifest=before,
        allowed_paths=["src/app.py"],
        check_argv=[sys.executable, "-c", "import pathlib; assert '42' in pathlib.Path('src/app.py').read_text()"],
    )
    assert receipt["mode"] == "directory"
    assert receipt["passed"] is True
    assert receipt["verified"] is True
    assert receipt["reason"] == "directory_delivery_verified"
    assert receipt["check"]["exit_code"] == 0
    assert len(receipt["receipt_digest"]) == 64

    # Identical post-check state yields identical deterministic receipt digest.
    receipt_again = deliver_directory_task(
        ws,
        before_manifest=before,
        allowed_paths=["src/app.py"],
        check_argv=[sys.executable, "-c", "import pathlib; assert '42' in pathlib.Path('src/app.py').read_text()"],
    )
    assert receipt_again["receipt_digest"] == receipt["receipt_digest"]


def test_deliver_directory_task_refuses_empty_out_of_scope_failing_and_mutated_runs(tmp_path: Path) -> None:
    ws = _write_dir(tmp_path)
    before = snapshot_directory(ws)

    empty = deliver_directory_task(ws, before_manifest=before, allowed_paths=["src/app.py"])
    assert empty["passed"] is False and empty["reason"] == "directory_changes_empty"

    (ws / "other.txt").write_text("leak\n", encoding="utf-8")
    outside = deliver_directory_task(ws, before_manifest=before, allowed_paths=["src/**"])
    assert outside["passed"] is False and outside["reason"] == "directory_path_outside_allowlist:other.txt"
    (ws / "other.txt").unlink()

    (ws / "src" / "app.py").write_text("VALUE = 99\n", encoding="utf-8")
    failed = deliver_directory_task(
        ws,
        before_manifest=before,
        allowed_paths=["src/app.py"],
        check_argv=[sys.executable, "-c", "import sys; sys.exit(2)"],
    )
    assert failed["passed"] is False and failed["reason"] == "directory_check_failed"
    assert failed["check"]["exit_code"] == 2

    mutated = deliver_directory_task(
        ws,
        before_manifest=before,
        allowed_paths=["src/app.py"],
        check_argv=[sys.executable, "-c", "import pathlib; pathlib.Path('src/side.txt').write_text('x')"],
    )
    assert mutated["passed"] is False and mutated["reason"] == "directory_mutated_during_check"
    (ws / "src" / "side.txt").unlink()

    timed_out = deliver_directory_task(
        ws,
        before_manifest=before,
        allowed_paths=["src/app.py"],
        check_argv=[sys.executable, "-c", "import time; time.sleep(2)"],
        timeout_seconds=0.1,
    )
    assert timed_out["passed"] is False and timed_out["reason"] == "directory_check_timeout"

    launch_err = deliver_directory_task(
        ws,
        before_manifest=before,
        allowed_paths=["src/app.py"],
        check_argv=["nonexistent-directory-check-binary-xyz"],
    )
    assert launch_err["passed"] is False and launch_err["reason"] == "directory_check_launch_failed"


def test_snapshot_directory_refuses_symlink_or_junction_escape(tmp_path: Path) -> None:
    ws = _write_dir(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
    link = ws / "escape"
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            pytest.skip("junction creation unavailable in this Windows environment")
    else:
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            pytest.skip("symlink creation unavailable")

    with pytest.raises(TaskStoreError, match="directory_symlink_forbidden:escape"):
        snapshot_directory(ws)


def test_posix_executable_mode_changes_detected_by_allowlist_and_post_check_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _write_dir(tmp_path)
    script = ws / "run.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(script, 0o755)
        before = snapshot_directory(ws)
        assert before["run.sh"]["mode_bits"] == 0o111
        (ws / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        os.chmod(script, 0o644)
        outside = deliver_directory_task(ws, before_manifest=before, allowed_paths=["src/app.py"])
        assert outside["passed"] is False
        assert outside["reason"] == "directory_path_outside_allowlist:run.sh"
        assert [row["path"] for row in outside["changed_files"]] == ["run.sh", "src/app.py"]

        os.chmod(script, 0o755)
        mutated = deliver_directory_task(
            ws,
            before_manifest=before,
            allowed_paths=["src/app.py"],
            check_argv=[sys.executable, "-c", "import os; os.chmod('run.sh', 0o644)"],
        )
        assert mutated["passed"] is False and mutated["reason"] == "directory_mutated_during_check"
        return

    # Exercise the exact POSIX mode-bit tracking path cleanly on Windows hosts too.
    import reverse_agent.platform_v1.directory_delivery as dd

    fake_modes = {"run.sh": 0o100755}
    real_scandir = os.scandir

    class _PatchedEntry:
        def __init__(self, entry: os.DirEntry[str]) -> None:
            self._entry = entry
            self.name = entry.name
            self.path = entry.path

        def is_symlink(self) -> bool:
            return self._entry.is_symlink()

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            return self._entry.is_dir(follow_symlinks=follow_symlinks)

        def is_file(self, *, follow_symlinks: bool = True) -> bool:
            return self._entry.is_file(follow_symlinks=follow_symlinks)

        def stat(self, *, follow_symlinks: bool = True) -> object:
            st = self._entry.stat(follow_symlinks=follow_symlinks)
            override = fake_modes.get(self.name)
            if override is None:
                return st
            return type(
                "_Stat",
                (),
                {"st_size": st.st_size, "st_mode": override},
            )()

    class _PatchedScanDir:
        def __init__(self, path: str | Path) -> None:
            self._cm = real_scandir(path)

        def __enter__(self) -> list[_PatchedEntry]:
            return [_PatchedEntry(entry) for entry in self._cm.__enter__()]

        def __exit__(self, *args: object) -> None:
            return self._cm.__exit__(*args)

    monkeypatch.setattr(dd, "_track_mode_bits", lambda: True)
    monkeypatch.setattr(dd.os, "scandir", lambda p: _PatchedScanDir(p))

    before = snapshot_directory(ws)
    assert before["run.sh"]["mode_bits"] == 0o111
    (ws / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    fake_modes["run.sh"] = 0o100644
    outside = deliver_directory_task(ws, before_manifest=before, allowed_paths=["src/app.py"])
    assert outside["passed"] is False
    assert outside["reason"] == "directory_path_outside_allowlist:run.sh"
    assert [row["path"] for row in outside["changed_files"]] == ["run.sh", "src/app.py"]

    fake_modes["run.sh"] = 0o100755
    checks_seen = {"n": 0}

    def _mutate_mode(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        checks_seen["n"] += 1
        fake_modes["run.sh"] = 0o100644
        return subprocess.CompletedProcess(args=args[0], returncode=0, stdout="", stderr="")

    monkeypatch.setattr(dd.subprocess, "run", _mutate_mode)
    mutated = deliver_directory_task(
        ws,
        before_manifest=before,
        allowed_paths=["src/app.py"],
        check_argv=[sys.executable, "-c", "pass"],
    )
    assert checks_seen["n"] == 1
    assert mutated["passed"] is False and mutated["reason"] == "directory_mutated_during_check"


def test_directory_project_registration_resolution_and_github_publication_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _write_dir(tmp_path)
    registry = tmp_path / "project_workspaces.json"
    entry = register_project_workspace(
        registry,
        repository="local/plain-notes",
        repo_dir=ws,
        mode="directory",
        validation_commands=[("python", "-m", "pytest")],
    )
    assert entry.mode == "directory"
    assert entry.default_branch == "directory"

    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(registry))
    binding = resolve_repository_workspace("local/plain-notes", environ={"REVERSE_AGENT_PROJECT_REGISTRY": str(registry)})
    assert binding.mode == "directory"
    assert binding.repo_dir == ws.resolve()

    explicit = resolve_repository_workspace(
        "local/plain-notes",
        source_dir=ws,
        environ={"REVERSE_AGENT_PROJECT_REGISTRY": str(registry)},
    )
    assert explicit.mode == "directory"

    other_dir = tmp_path / "other-plain-dir"
    other_dir.mkdir()
    with pytest.raises(RepositoryWorkspaceError) as mismatch:
        resolve_repository_workspace(
            "local/plain-notes",
            source_dir=other_dir,
            environ={"REVERSE_AGENT_PROJECT_REGISTRY": str(registry)},
        )
    assert mismatch.value.code == "repository_workspace_mismatch"

    # With a registered directory project, REVERSE_AGENT_REPO_DIR pointing elsewhere is ignored (bound to reg root).
    env_bound = resolve_repository_workspace(
        "local/plain-notes",
        environ={
            "REVERSE_AGENT_PROJECT_REGISTRY": str(registry),
            "REVERSE_AGENT_REPO_DIR": str(other_dir),
        },
    )
    assert env_bound.mode == "directory" and env_bound.repo_dir == ws.resolve()

    data = json.loads(registry.read_text(encoding="utf-8"))
    assert data["projects"]["local/plain-notes"]["mode"] == "directory"

    with pytest.raises(TaskStoreError, match="github_landing_requires_github_repository"):
        PublicationController._require_github_project("local/plain-notes")

    store = TaskStore(":memory:")
    try:
        task = store.create_task(
            title="Plain dir task",
            repository="local/plain-notes",
            executor_kind="opencode",
            orchestration_mode="single",
        )
        assert task.repository == "local/plain-notes"
    finally:
        store._conn.close()


def test_github_project_cannot_downgrade_to_directory_mode(tmp_path: Path) -> None:
    gh_repo = tmp_path / "gh-repo"
    gh_repo.mkdir()
    subprocess.run(["git", "-C", str(gh_repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(gh_repo), "remote", "add", "origin", "https://github.com/owner/repoA.git"], check=True)
    plain = _write_dir(tmp_path)
    registry = tmp_path / "project_workspaces.json"

    register_project_workspace(registry, repository="owner/repoA", repo_dir=gh_repo, mode="github")
    with pytest.raises(RepositoryWorkspaceError) as exc:
        register_project_workspace(registry, repository="owner/repoA", repo_dir=plain, mode="directory")
    assert exc.value.code == "project_workspace_mode_downgrade_refused"

    # Even a pre-existing tampered directory entry cannot shadow REVERSE_AGENT_REPO_DIR for owner/repoA.
    raw = json.loads(registry.read_text(encoding="utf-8"))
    raw["projects"]["owner/repoA"]["mode"] = "directory"
    raw["projects"]["owner/repoA"]["repo_dir"] = str(plain)
    registry.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(RepositoryWorkspaceError) as exc_env:
        resolve_repository_workspace(
            "owner/repoA",
            environ={
                "REVERSE_AGENT_PROJECT_REGISTRY": str(registry),
                "REVERSE_AGENT_REPO_DIR": str(gh_repo),
            },
        )
    assert exc_env.value.code == "project_workspace_mode_downgrade_refused"
