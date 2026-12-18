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
            git_commands.append(args[1])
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
            "rev-parse", "check-ref-format", "worktree", "show", "for-each-ref", "diff-tree",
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

    def test_wrong_identity_or_policy_cannot_replay(self):
        self.reclaim()
        other = self.store.create_task(title="Different task", repository="fixture/local")
        self.store._conn.execute("UPDATE tasks SET status='READY_FOR_REVIEW' WHERE id=?", (other.id,))
        for request in (
            {"task_id": other.id, "worktree_path": self.workspaces / other.id},
            {"goal_id": "other-goal"},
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
            for changed in (None, b"X" + original[1:]):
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


if __name__ == "__main__":
    unittest.main()
