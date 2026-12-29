"""Read-only retry of a completed local delivery after preserve reclamation."""

from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

import pytest
from unittest.mock import patch

from reverse_agent.platform_v1 import local_delivery
from reverse_agent.platform_v1.run_store import TaskStore
from reverse_agent.platform_v1.workspace_reclaim import AutoReclaimer, PRESERVE_PREFIX


def _git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=Delivery Test", "-c", "user.email=delivery@example.invalid", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


class ReclaimedReceiptTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="nerelan-local-receipt-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.workspaces = root / "workspaces"
        self.workspaces.mkdir()
        self.out = root / "deliveries"
        self.db_path = root / "tasks.sqlite3"
        global_config = root / "gitconfig"
        self.enterContext(patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": str(global_config), "GIT_CONFIG_NOSYSTEM": "1",
        }))
        _git(self.repo, "config", "--global", "format.signature", "original signature")
        _git(self.repo, "init", "--initial-branch=main")
        (self.repo / "artifact.txt").write_text("initial\n", encoding="utf-8")
        _git(self.repo, "add", "--", "artifact.txt")
        _git(self.repo, "commit", "-m", "initial")
        self.base = _git(self.repo, "rev-parse", "main")
        store = TaskStore(str(self.db_path))
        try:
            task = store.create_task(title="Deliver a local artifact", repository="fixture/local")
            self.task_id = task.id
            store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
            self.worktree = self.workspaces / task.id
            _git(self.repo, "worktree", "add", "--detach", str(self.worktree), self.base)
            (self.worktree / "artifact.txt").write_text("validated delivery\n", encoding="utf-8")
            self.commands = ((sys.executable, "-IB", "-c",
                              "from pathlib import Path; assert Path('artifact.txt').read_text() == 'validated delivery\\n'"),)
            outcome = self.deliver(store)
            self.assertEqual(outcome.status, "DELIVERED", outcome)
            self.receipt = outcome
            self.patch = Path(outcome.patch_path)
            self.manifest = Path(outcome.manifest_path)
            self.artifact_bytes = (self.patch.read_bytes(), self.manifest.read_bytes())
            _git(self.repo, "config", "--global", "format.signature", "updated signature")
            self.assertEqual(self.deliver(store).commit_sha, outcome.commit_sha)
            self.patch_after_attached_retry = self.patch.read_bytes()
        finally:
            store._conn.close()
        self.store = TaskStore(str(self.db_path))
        self.addCleanup(self.store._conn.close)

    def reclaim(self):
        records = AutoReclaimer(
            self.workspaces, self.db_path, mode="apply", retention_days=1, preserve=True,
        ).reclaim_finished(time.time() + 3 * 86400)
        self.assertEqual(len(records), 1, records)
        self.assertTrue(records[0]["removed"], records)
        self.preserved_ref = records[0]["preserved_ref"]
        self.assertTrue(self.preserved_ref.startswith(f"{PRESERVE_PREFIX}{self.task_id}/"))
        self.assertFalse(self.worktree.exists())

    def deliver(self, store, **overrides):
        return local_delivery.deliver_local_workspace(store, **{
            "task_id": self.task_id, "goal_id": self.task_id, "worktree_path": self.worktree,
            "repo_dir": self.repo, "delivery_root": self.out, "validation_commands": self.commands,
            **overrides,
        })

    def test_replays_same_delivery_no_new_work(self):
        self.reclaim()
        self.store._conn.execute("PRAGMA query_only=1")
        run = subprocess.run
        git_commands = []

        def git_only(args, **kwargs):
            self.assertEqual(args[0], "git", "unexpected validation subprocess")
            self.assertEqual(args[1:8], ["--no-optional-locks", "--no-replace-objects", "--literal-pathspecs",
                                         "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"])
            git_commands.append(args[8])
            return run(args, **kwargs)

        with patch.object(self.store, "add_evidence", side_effect=AssertionError("second receipt")), patch.object(
                local_delivery, "_atomic_write_bytes", side_effect=AssertionError("second export")), patch.object(
                local_delivery.subprocess, "run", side_effect=git_only):
            replay = self.deliver(self.store)
            again = self.deliver(self.store)
        self.assertEqual(replay, self.receipt)
        self.assertEqual(again, self.receipt)
        self.assertTrue(git_commands)
        self.assertLessEqual(set(git_commands), {
            "rev-parse", "check-ref-format", "worktree", "show", "for-each-ref", "diff-tree", "symbolic-ref",
        })
        self.assertEqual((self.patch.read_bytes(), self.manifest.read_bytes()), self.artifact_bytes)
        self.assertFalse(self.worktree.exists())
        self.assertEqual(_git(self.repo, "rev-parse", replay.branch), replay.commit_sha)
        self.assertEqual(_git(self.repo, "rev-list", "--count", f"{self.base}..{replay.branch}"), "1")
        self.assertEqual(_git(self.repo, "rev-parse", "main"), self.base)
        result = self.store.get_task(self.task_id)
        self.assertEqual(result.status, "READY_FOR_REVIEW")
        for category in ("LocalDelivery", "ValidationCommand"):
            self.assertEqual(sum(e["category"] == category for e in result.evidence_refs), 1)

    def test_original_export_bound_to_receipt_without_changing_result_or_manifest(self):
        original_patch, original_manifest = self.artifact_bytes
        self.assertIn(b"original signature", original_patch)
        self.assertEqual(self.patch_after_attached_retry, original_patch)
        external_manifest = json.loads(original_manifest)
        self.assertNotIn("patch_sha256", external_manifest)
        self.assertNotIn("patch_sha256", asdict(self.receipt))
        row, = [e for e in self.store.get_task(self.task_id).evidence_refs if e["category"] == "LocalDelivery"]
        document = json.loads(row["detail"])
        self.assertEqual(document.pop("patch_sha256"), hashlib.sha256(original_patch).hexdigest())
        self.assertEqual(document.pop("validation_profile"), "")
        self.assertNotIn("validation_profile", external_manifest)
        self.assertEqual(document, external_manifest)

    def test_checkout_recovers_patch_only_if_it_can_restore_attested_bytes(self):
        self.store._conn.execute("PRAGMA query_only=1")
        self.patch.unlink()
        failed = self.deliver(self.store)
        self.assertEqual((failed.status, failed.reason), ("FAILED", "patch_export_failed"))
        self.assertFalse(self.patch.exists())
        _git(self.repo, "config", "--global", "format.signature", "original signature")
        repaired = self.deliver(self.store)
        self.assertEqual((repaired.status, repaired.commit_sha), ("DELIVERED", self.receipt.commit_sha))
        self.assertEqual((self.patch.read_bytes(), self.manifest.read_bytes()), self.artifact_bytes)

    def test_legacy_checkout_retry_does_not_backfill_a_digest(self):
        row, = [e for e in self.store.get_task(self.task_id).evidence_refs if e["category"] == "LocalDelivery"]
        self.store._conn.execute("DELETE FROM task_evidence WHERE category IN "
                                 "('LocalDeliveryIntent','RefObservation','LocalDeliveryResolution')")
        manifest_only = self.manifest.read_text(encoding="utf-8")
        self.store._conn.execute("UPDATE task_evidence SET detail=? WHERE id=?", (manifest_only, row["id"]))
        self.assertEqual(self.deliver(self.store).status, "DELIVERED")
        self.assertIn(b"updated signature", self.patch.read_bytes())
        saved, = [e for e in self.store.get_task(self.task_id).evidence_refs if e["category"] == "LocalDelivery"]
        self.assertEqual(saved["detail"], manifest_only)
        self.reclaim()
        failure = self.deliver(self.store)
        self.assertEqual((failure.status, failure.reason), ("FAILED", "worktree_missing"))

    def test_legacy_malformed_and_wrong_digest_cannot_replay(self):
        self.reclaim()
        row, = [e for e in self.store.get_task(self.task_id).evidence_refs if e["category"] == "LocalDelivery"]
        document = json.loads(row["detail"])
        document.pop("patch_sha256", None)
        for replacement in ({}, {"patch_sha256": None}, {"patch_sha256": "not a sha256"},
                            {"patch_sha256": "0" * 64}):
            with self.subTest(digest=replacement):
                self.store._conn.execute(
                    "UPDATE task_evidence SET detail=? WHERE id=?",
                    (json.dumps({**document, **replacement}), row["id"]),
                )
                result = self.deliver(self.store)
                self.assertEqual((result.status, result.reason), ("FAILED", "worktree_missing"))

    def test_valid_recorded_authority_still_requires_original_identity(self):
        from reverse_agent.platform_v1 import delivery_intent as di

        self.reclaim()
        task = self.store.get_task(self.task_id)
        stage, intent = di.inspect_publication(self.store, task)
        self.assertEqual(stage, "RECORDED")
        db = self.store._conn
        query = ("SELECT id,task_id,category,label,value,status,detail,raw_json_digest "
                 "FROM task_evidence WHERE category='LocalDelivery'")
        row = db.execute(query).fetchone()
        original = json.loads(row["detail"])
        legacy = json.loads(self.manifest.read_bytes())
        for case, receipt, location in (
            ("pre-upgrade", legacy, ""),
            ("missing digest", {**legacy, "validation_profile": ""}, row["raw_json_digest"]),
            ("profile", {**original, "validation_profile": "offline_html"}, row["raw_json_digest"]),
            ("digest", {**original, "patch_sha256": "0" * 64}, row["raw_json_digest"]),
        ):
            with self.subTest(case=case):
                db.execute("UPDATE task_evidence SET detail=?, raw_json_digest=? WHERE id=?",
                           (json.dumps(receipt, ensure_ascii=False), location, row["id"]))
                resolution = di._row(task, "LocalDeliveryResolution", di._digest(intent), "RECORDED",
                                     {"receipt": di._digest(tuple(db.execute(query).fetchone()))})
                db.execute("UPDATE task_evidence SET detail=?, raw_json_digest=? WHERE id=?",
                           (resolution[6], resolution[7], resolution[0]))
                self.assertEqual(di.inspect_publication(self.store, self.store.get_task(task.id)), (stage, intent))
                self.assertEqual(self.deliver(self.store).status, "FAILED")

    def test_registration_drift(self):
        self.reclaim()
        for registrations in ([("other",)], [("direct",), ("other",)]):
            with self.subTest(registrations=registrations):
                identity = unittest.mock.Mock(side_effect=registrations)
                self.assertEqual(self.deliver(self.store, registration_identity=identity).status, "FAILED")
                self.assertEqual(identity.call_count, len(registrations))

    def test_missing_marker_is_not_initialized(self):
        from reverse_agent.platform_v1.delivery_writer import _marker
        self.reclaim()
        marker = _marker(self.store, self.task_id)
        marker.unlink()
        self.assertEqual(self.deliver(self.store).status, "FAILED")
        self.assertFalse(marker.exists())

    def test_wrong_identity_or_policy_cannot_replay(self):
        self.reclaim()
        other = self.store.create_task(title="Different task", repository="fixture/local")
        self.store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (other.id,))
        for request in (
            {"task_id": other.id, "worktree_path": self.workspaces / other.id},
            {"goal_id": "other-goal"},
            {"worktree_path": self.out / self.task_id},
            {"allow_unvalidated": True},
            {"validation_timeout_seconds": 299},
            {"app_request": "new request"},
            {"save_attempt_id": "other-attempt-12345"},
            {"target_branch": "nerelan/different"},
            {"target_branch": "main"},
            {"validation_commands": ()},
            {"validation_commands": (("git", "status"),)},
        ):
            with self.subTest(request=request):
                self.assertEqual(self.deliver(self.store, **request).status, "FAILED")

    def test_missing_or_changed_artifact_cannot_replay(self):
        self.reclaim()
        for path in (self.patch, self.manifest):
            original = path.read_bytes()
            for changed in (None, b"X" + original[1:], original + b" "):
                with self.subTest(artifact=path.name, missing=changed is None):
                    if changed is None:
                        path.unlink()
                    else:
                        path.write_bytes(changed)
                    try:
                        self.assertEqual(self.deliver(self.store).status, "FAILED")
                    finally:
                        path.write_bytes(original)

    def test_unbound_receipt_or_ref_cannot_replay(self):
        self.reclaim()
        row, = [e for e in self.store.get_task(self.task_id).evidence_refs if e["category"] == "LocalDelivery"]
        saved = row["detail"]
        for changed in ("invalid json", json.dumps({**json.loads(saved), "task_id": "other-task"})):
            self.store._conn.execute("UPDATE task_evidence SET detail=? WHERE id=?", (changed, row["id"]))
            self.assertEqual(self.deliver(self.store).status, "FAILED")
        self.store._conn.execute("UPDATE task_evidence SET detail=?, status='FAILED' WHERE id=?",
                                 (saved, row["id"]))
        self.assertEqual(self.deliver(self.store).status, "FAILED")
        self.store._conn.execute("UPDATE task_evidence SET status='DELIVERED' WHERE id=?", (row["id"],))
        proof = _git(self.repo, "rev-parse", self.preserved_ref)
        _git(self.repo, "update-ref", "-d", self.preserved_ref)
        self.assertEqual(self.deliver(self.store).status, "FAILED")
        _git(self.repo, "update-ref", self.preserved_ref, proof)
        _git(self.repo, "update-ref", f"refs/heads/{self.receipt.branch}", self.base)
        self.assertEqual(self.deliver(self.store).status, "FAILED")
        _git(self.repo, "update-ref", f"refs/heads/{self.receipt.branch}", self.receipt.commit_sha)
        self.store._conn.execute("DELETE FROM task_evidence WHERE id=?", (row["id"],))
        self.assertEqual(self.deliver(self.store).status, "FAILED")


    def test_missing_checkout_without_reclamation_refuses(self):
        _git(self.repo, "worktree", "remove", str(self.worktree))
        self.assertFalse(self.worktree.exists())
        result = self.deliver(self.store)
        self.assertEqual((result.status, result.reason), ("FAILED", "worktree_missing"))

    def test_duplicate_delivery_receipts_are_ambiguous(self):
        self.reclaim()
        row, = [e for e in self.store.get_task(self.task_id).evidence_refs if e["category"] == "LocalDelivery"]
        self.store._conn.execute(
            "INSERT INTO task_evidence (id,task_id,category,label,value,status,detail,raw_json_digest) "
            "SELECT 'duplicate',task_id,category,label,value,status,detail,raw_json_digest FROM task_evidence "
            "WHERE category='LocalDelivery'"
        )
        result = self.deliver(self.store)
        self.assertEqual((result.status, result.reason), ("FAILED", "worktree_missing"))


    def test_reclaimed_receipt_requires_persisted_mode(self):
        self.reclaim()
        row, = [e for e in self.store.get_task(self.task_id).evidence_refs if e["category"] == "LocalDelivery"]
        document = json.loads(row["detail"])
        document.pop("validation_profile")
        for override in ({}, {"validation_profile": None}, {"validation_profile": "python_pytest"}):
            self.store._conn.execute(
                "UPDATE task_evidence SET detail=? WHERE id=?",
                (json.dumps({**document, **override}, ensure_ascii=False), row["id"]),
            )
            result = self.deliver(self.store)
            self.assertEqual((result.status, result.reason), ("FAILED", "worktree_missing"))

    def test_missing_validation_and_resolution_cannot_replay(self):
        self.reclaim()
        for sql in (
            "DELETE FROM task_evidence WHERE category='ValidationCommand'",
            "UPDATE task_evidence SET status='FAILED' WHERE category='ValidationCommand'",
            "DELETE FROM task_evidence WHERE category='LocalDeliveryResolution'",
            "UPDATE task_evidence SET detail='{}' WHERE category='LocalDeliveryIntent'",
        ):
            with self.subTest(damage=sql):
                # A transaction would itself prevent publication inspection.
                import sqlite3
                with sqlite3.connect(":memory:") as original:
                    self.store._conn.backup(original)
                    self.store._conn.execute(sql)
                    self.assertEqual(self.deliver(self.store).status, "FAILED")
                    original.backup(self.store._conn._raw)
                original.close()
        self.assertEqual(self.deliver(self.store), self.receipt)

    def test_repository_copy_with_all_refs_cannot_replay(self):
        import shutil

        self.reclaim()
        clone = self.out / "different"
        shutil.copytree(self.repo, clone)
        self.assertEqual(self.deliver(self.store, repo_dir=clone).status, "FAILED")
        self.assertEqual(self.deliver(self.store), self.receipt)


@pytest.mark.parametrize("profile", ["offline_html", "python_pytest"])
def test_real_profile_receipt_after_reclaim(tmp_path, profile):
    from tests.platform_v1.test_multiproject_local_delivery import _init_repo
    from reverse_agent.platform_v1 import local_apps, functional_validation

    repo = _init_repo(tmp_path / "repo")
    db = tmp_path / "tasks.db"
    store = TaskStore(db)
    try:
        task = store.create_task(title="Save", repository="local/demo", executor_kind="deterministic_fixture")
        store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
        wt = tmp_path / "work" / task.id
        _git(repo, "worktree", "add", "--detach", str(wt), "HEAD")
        if profile == "offline_html":
            (wt / "app.py").unlink()
            (wt / "test_app.py").unlink()
        (wt / "index.html").write_text("<html><body>Hello</body></html>\n", encoding="utf-8")
        params = dict(task_id=task.id, goal_id="goal", worktree_path=wt, repo_dir=repo,
                      delivery_root=tmp_path / "exports", validation_profile=profile)
        trial = {"name": "Open", "state": "passed", "detail": "Fixture"}
        with patch.object(local_apps, "trial_app", return_value=(trial,)):
            first = local_delivery.deliver_local_workspace(store, **params)
        assert first.status == "DELIVERED", first
        assert first.first_version == (profile == "offline_html")
        records = AutoReclaimer(wt.parent, db, mode="apply", retention_days=1, preserve=True
                                ).reclaim_finished(time.time() + 3 * 86400)
        assert records[0]["removed"] and not wt.exists()
        store._conn.execute("PRAGMA query_only=ON")
        with patch.object(local_apps, "trial_app", side_effect=AssertionError), patch.object(
            local_apps, "check_app", side_effect=AssertionError
        ), patch.object(functional_validation, "check_local_delivery", side_effect=AssertionError):
            assert local_delivery.deliver_local_workspace(store, **params) == first
            assert local_delivery.deliver_local_workspace(store, **params, app_request="new").status == "FAILED"
    finally:
        store._conn.close()


def test_http_read_after_preserve(tmp_path, monkeypatch):
    from tests.platform_v1.test_multiproject_local_delivery import _init_repo
    from tests.platform_v1.test_delivery_recovery import _serve
    from reverse_agent.platform_v1.repository_workspace import register_project_workspace

    repo = _init_repo(tmp_path / "repo")
    reg = tmp_path / "projects.json"
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(reg))
    counter = tmp_path / "checks"
    commands = [[sys.executable, "-IB", "-c", "import sys;open(sys.argv[1],'ab').write(b'x')", str(counter)]]
    register_project_workspace(reg, repository="local/demo", repo_dir=repo, mode="local", validation_commands=commands)
    db = tmp_path / "tasks.db"
    store = TaskStore(db)
    try:
        task = store.create_task(title="Save", repository="local/demo", executor_kind="deterministic_fixture")
        store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
        wt = tmp_path / "work" / task.id
        _git(repo, "worktree", "add", "--detach", str(wt), "HEAD")
        (wt / "ANSWER").write_bytes(b"saved\r\n")
        _git(repo, "config", "core.autocrlf", "false")
        with _serve(store, task.id, wt) as request:
            code, body = request()
            assert code == 200 and body["status"] == "DELIVERED", body
            paths = [Path(body[key]) for key in ("patch_path", "manifest_path")]
            def outputs():
                return [(p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino) for p in paths]
            originals = outputs()
            records = AutoReclaimer(wt.parent, db, mode="apply", retention_days=1, preserve=True
                                    ).reclaim_finished(time.time() + 3 * 86400)
            assert records[0]["removed"] and not wt.exists()
            before = store._conn.total_changes
            refs = _git(repo, "show-ref")
            store._conn.execute("PRAGMA query_only=ON")
            assert request() == (code, body)
            assert counter.read_bytes() == b"x" and store._conn.total_changes == before
            assert outputs() == originals and refs == _git(repo, "show-ref") and not wt.exists()
    finally:
        store._conn.close()


def test_http_linked_offline_app_replays_only_bound_request(tmp_path, monkeypatch):
    from dataclasses import replace
    from tests.platform_v1.test_multiproject_local_delivery import _init_repo
    from tests.platform_v1.test_delivery_recovery import _serve
    from reverse_agent.platform_v1 import local_apps, repository_workspace as registry
    from reverse_agent.platform_v1.control_store import PlatformControlStore
    from reverse_agent.platform_v1.delivery_writer import _marker

    repo = _init_repo(tmp_path / "repo")
    reg = tmp_path / "projects.json"
    monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(reg))
    entry = registry.register_project_workspace(reg, repository="local/demo", repo_dir=repo)
    registry._write_project_workspaces(reg, {entry.repository: replace(entry, validation_profile="offline_html")})
    db = tmp_path / "tasks.db"
    store = TaskStore(db)
    try:
        control = PlatformControlStore(store)
        goal = control.create_goal(title="Save", objective="Open offline", repository=entry.repository,
                                   idempotency_key="save-demo", executor_kind="deterministic_fixture",
                                   orchestration_mode="single")
        task = store.create_task(title="Save", repository=entry.repository, executor_kind="deterministic_fixture")
        control.link_goal_task(goal.id, goal_revision=goal.revision, plan_task_id="step",
                               task_id=task.id, dependencies=(), seq=1)
        store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (task.id,))
        wt = tmp_path / "work" / task.id
        _git(repo, "worktree", "add", "--detach", str(wt), "HEAD")
        for name in ("app.py", "test_app.py"):
            (wt / name).unlink()
        (wt / "index.html").write_text("<html><body>Hello</body></html>\n", encoding="utf-8")
        trial = {"name": "Open", "state": "passed", "detail": "Fixture"}
        with _serve(store, task.id, wt) as request, patch.object(local_apps, "trial_app", return_value=(trial,)) as run:
            code, body = request()
            assert code == 200 and body["status"] == "DELIVERED", body
            assert run.call_count == 1 and run.call_args.args[-1] == goal.objective
            records = AutoReclaimer(wt.parent, db, mode="apply", retention_days=1, preserve=True
                                    ).reclaim_finished(time.time() + 21 * 86400)
            assert records[0]["removed"] and not wt.exists(), records
            marker = _marker(store, task.id)
            paths = [Path(body[key]) for key in ("patch_path", "manifest_path")]
            def snapshot():
                return (_git(repo, "show-ref"), [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths],
                        store.get_task(task.id).evidence_refs)
            original = snapshot()
            run.side_effect = AssertionError
            with patch.object(local_apps, "check_app", side_effect=AssertionError):
                for objective in ("Changed", "", goal.objective):
                    store._conn.execute("UPDATE platform_goals SET objective=? WHERE id=?", (objective, goal.id))
                    before = store._conn.total_changes
                    store._conn.execute("PRAGMA query_only=ON")
                    if objective == goal.objective:
                        assert request() == (code, body)
                    else:
                        assert request()[0] == 409
                    assert store._conn.total_changes == before
                    store._conn.execute("PRAGMA query_only=OFF")
                store._conn.execute("PRAGMA query_only=ON")
                alternate = tmp_path / "alternate.json"
                alternate.write_bytes(reg.read_bytes())
                monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(alternate))
                assert request()[0] == 409
                monkeypatch.setenv("REVERSE_AGENT_PROJECT_REGISTRY", str(reg))
                marker.unlink()
                assert request()[0] == 409 and not marker.exists()
                assert snapshot() == original and not wt.exists() and run.call_count == 1
    finally:
        store._conn.close()
