"""Read-only retry of a completed local delivery after preserve reclamation."""

import json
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
            self.assertEqual(self.deliver(store).commit_sha, outcome.commit_sha)
        finally:
            store._conn.close()
        records = AutoReclaimer(
            self.workspaces, self.db_path, mode="apply", retention_days=1, preserve=True,
        ).reclaim_finished(time.time() + 3 * 86400)
        self.assertEqual(len(records), 1, records)
        self.assertTrue(records[0]["removed"], records)
        self.preserved_ref = records[0]["preserved_ref"]
        self.assertTrue(self.preserved_ref.startswith(f"{PRESERVE_PREFIX}{self.task_id}/"))
        self.assertFalse(self.worktree.exists())
        self.store = TaskStore(str(self.db_path))
        self.addCleanup(self.store._conn.close)

    def deliver(self, store, **overrides):
        return local_delivery.deliver_local_workspace(store, **{
            "task_id": self.task_id, "goal_id": self.task_id, "worktree_path": self.worktree,
            "repo_dir": self.repo, "delivery_root": self.out, "validation_commands": self.commands,
            **overrides,
        })

    def test_replays_same_delivery_no_new_work(self):
        self.store._conn.execute("PRAGMA query_only=1")
        run = subprocess.run

        def git_only(args, **kwargs):
            self.assertEqual(args[0], "git", "unexpected validation subprocess")
            return run(args, **kwargs)

        with patch.object(self.store, "add_evidence", side_effect=AssertionError("second receipt")), patch.object(
                local_delivery, "_atomic_write_bytes", side_effect=AssertionError("second export")), patch.object(
                local_delivery.subprocess, "run", side_effect=git_only):
            replay = self.deliver(self.store)
            again = self.deliver(self.store)
        self.assertEqual(replay, self.receipt)
        self.assertEqual(again, self.receipt)
        self.assertEqual((self.patch.read_bytes(), self.manifest.read_bytes()), self.artifact_bytes)
        self.assertFalse(self.worktree.exists())
        self.assertEqual(_git(self.repo, "rev-parse", replay.branch), replay.commit_sha)
        self.assertEqual(_git(self.repo, "rev-list", "--count", f"{self.base}..{replay.branch}"), "1")
        self.assertEqual(_git(self.repo, "rev-parse", "main"), self.base)
        result = self.store.get_task(self.task_id)
        self.assertEqual(result.status, "READY_FOR_REVIEW")
        for category in ("LocalDelivery", "ValidationCommand"):
            self.assertEqual(sum(e["category"] == category for e in result.evidence_refs), 1)

    def test_wrong_identity_or_policy_cannot_replay(self):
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
