"""Publication, inbox, and roadmap persistence mixin for PlatformControlStore (R-A2 split of #1575)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping, Sequence

from .run_store import TaskStoreError


def _cs() -> Any:
    from . import control_store as cs

    return cs


class SecondaryEntitiesStoreMixin:
    """Publication, inbox item, and roadmap phase persistence."""

    _conn: sqlite3.Connection
    _lock: Any

    def get_publication(self, task_id: str) -> _cs().PublicationRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM platform_publications WHERE task_id = ?", (task_id,)
            ).fetchone()
            return self._row_to_publication(row) if row is not None else None

    def upsert_publication(
        self,
        *,
        task_id: str,
        repository: str,
        base_branch: str,
        branch: str,
        status: str,
        request_digest: str,
        commit_sha: str = "",
        pr_number: int = 0,
        pr_url: str = "",
        failure_classification: str = "",
    ) -> _cs().PublicationRecord:
        if status not in _cs().PUBLICATION_STATES:
            raise TaskStoreError(f"invalid_publication_status:{status}")
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM platform_publications WHERE task_id = ?", (task_id,)
            ).fetchone()
            now = _cs()._utc_now()
            if existing is None:
                self._conn.execute(
                    "INSERT INTO platform_publications VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        _cs()._id("publication"), task_id, repository, base_branch, branch,
                        status, commit_sha, pr_number, pr_url, request_digest,
                        failure_classification, now, now,
                    ),
                )
            else:
                if existing["request_digest"] != request_digest:
                    raise TaskStoreError("publication_request_digest_mismatch")
                self._conn.execute(
                    "UPDATE platform_publications SET status = ?, commit_sha = ?, pr_number = ?, pr_url = ?, "
                    "failure_classification = ?, updated_at = ? WHERE task_id = ?",
                    (status, commit_sha, pr_number, pr_url, failure_classification, now, task_id),
                )
        result = self.get_publication(task_id)
        assert result is not None
        return result

    def compare_and_set_publication(
        self,
        *,
        task_id: str,
        goal_id: str,
        expected_goal_revision: int,
        window_id: str,
        expected_status: str,
        expected_commit_sha: str,
        expected_request_digest: str,
        status: str,
    ) -> bool:
        """Move one publication receipt only while it still holds the expected state.

        A reader that observed a receipt a moment ago must never overwrite a
        publication that really happened in the meantime: the row moves only
        while it still carries the status, commit and request digest the caller
        read. The window and archived Goal are checked under the same writer
        transaction so a concurrent stop or replan wins if it committed first.
        """
        if status not in _cs().PUBLICATION_STATES:
            raise TaskStoreError(f"invalid_publication_status:{status}")
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                if not self._window_current_locked(window_id):
                    raise TaskStoreError("publication_reconcile_no_active_window")
                goal = self.get_goal(goal_id)
                if goal.status not in _cs().ARCHIVED_PUBLICATION_GOAL_STATES:
                    raise TaskStoreError("publication_reconcile_goal_not_archived")
                if goal.revision != expected_goal_revision:
                    raise TaskStoreError("publication_reconcile_goal_changed")
                if self.get_window(window_id).continuous:
                    if goal.window_id != window_id:
                        raise TaskStoreError("publication_reconcile_denied_by_window")
                    self.check_owner_window_goal(window_id, goal_id)
                cursor = self._conn.execute(
                    "UPDATE platform_publications SET status = ?, updated_at = ? "
                    "WHERE task_id = ? AND status = ? AND commit_sha = ? AND request_digest = ?",
                    (status, _cs()._utc_now(), task_id, expected_status, expected_commit_sha,
                     expected_request_digest),
                )
                self._conn.commit()
                return cursor.rowcount == 1
            except BaseException:
                self._conn.rollback()
                raise

    def durable_workspace(self, task_id: str) -> Mapping[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT run_id, repository_base_sha, worktree_path, worktree_head_sha, accepted_checkpoint "
                "FROM durable_runs WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if row is None:
                raise TaskStoreError("publication_requires_durable_run")
            return dict(row)

    # Inbox display state ----------------------------------------------

    def capture_inbox_item(
        self,
        *,
        title: str,
        objective: str,
        repository: str = "dddd2024/reverse-agent",
    ) -> _cs().InboxItemRecord:
        title = title.strip()
        objective = objective.strip()
        repository = repository.strip() or "dddd2024/reverse-agent"
        if not title or not objective:
            raise TaskStoreError("inbox_item_title_and_objective_required")
        _cs().reject_sensitive_keys({"title": title, "objective": objective})
        now = _cs()._utc_now()
        item_id = _cs()._id("inbox")
        with self._lock:
            self._conn.execute(
                "INSERT INTO platform_inbox_items "
                "(id, title, objective, repository, status, promoted_goal_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'CAPTURED', '', ?, ?)",
                (item_id, title, objective, repository, now, now),
            )
        return self.get_inbox_item(item_id)

    def get_inbox_item(self, item_id: str) -> _cs().InboxItemRecord:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM platform_inbox_items WHERE id = ?", (item_id,)
            ).fetchone()
            if row is None:
                raise TaskStoreError(f"inbox_item_not_found:{item_id}")
            return self._row_to_inbox_item(row)

    def list_inbox_items(
        self, *, status: str | None = None, limit: int = 200
    ) -> tuple[_cs().InboxItemRecord, ...]:
        with self._lock:
            if status is not None:
                if status not in _cs().INBOX_STATES:
                    raise TaskStoreError(f"invalid_inbox_status:{status}")
                rows = self._conn.execute(
                    "SELECT * FROM platform_inbox_items WHERE status = ? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (status, max(1, min(limit, 500))),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM platform_inbox_items ORDER BY created_at DESC LIMIT ?",
                    (max(1, min(limit, 500)),),
                ).fetchall()
            return tuple(self._row_to_inbox_item(row) for row in rows)

    def mark_inbox_item_promoted(self, item_id: str, *, goal_id: str) -> _cs().InboxItemRecord:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE platform_inbox_items SET status = 'PROMOTED', promoted_goal_id = ?, "
                "updated_at = ? WHERE id = ? AND status = 'CAPTURED'",
                (goal_id, _cs()._utc_now(), item_id),
            )
            if cur.rowcount != 1:
                existing = self.get_inbox_item(item_id)
                if existing.status == "PROMOTED" and existing.promoted_goal_id == goal_id:
                    return existing
                raise TaskStoreError(f"inbox_item_not_promotable:{item_id}:{existing.status}")
        return self.get_inbox_item(item_id)

    def dismiss_inbox_item(self, item_id: str) -> _cs().InboxItemRecord:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE platform_inbox_items SET status = 'DISMISSED', updated_at = ? "
                "WHERE id = ? AND status = 'CAPTURED'",
                (_cs()._utc_now(), item_id),
            )
            if cur.rowcount != 1:
                existing = self.get_inbox_item(item_id)
                if existing.status == "DISMISSED":
                    return existing
                raise TaskStoreError(f"inbox_item_not_dismissable:{item_id}:{existing.status}")
        return self.get_inbox_item(item_id)

    # Roadmap display metadata -----------------------------------------

    def create_roadmap_phase(
        self,
        *,
        title: str,
        position: int,
        description: str = "",
    ) -> _cs().RoadmapPhaseRecord:
        title = title.strip()
        description = description.strip()
        if not title:
            raise TaskStoreError("roadmap_phase_title_required")
        _cs().reject_sensitive_keys({"title": title, "description": description})
        now = _cs()._utc_now()
        phase_id = _cs()._id("phase")
        with self._lock:
            self._conn.execute(
                "INSERT INTO platform_roadmap_phases "
                "(id, title, position, description, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (phase_id, title, int(position), description, now, now),
            )
        return self.get_roadmap_phase(phase_id)

    def get_roadmap_phase(self, phase_id: str) -> _cs().RoadmapPhaseRecord:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM platform_roadmap_phases WHERE id = ?", (phase_id,)
            ).fetchone()
            if row is None:
                raise TaskStoreError(f"roadmap_phase_not_found:{phase_id}")
            return self._row_to_roadmap_phase(row)

    def list_roadmap_phases(self, *, limit: int = 100) -> tuple[_cs().RoadmapPhaseRecord, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM platform_roadmap_phases ORDER BY position ASC, created_at ASC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
            return tuple(self._row_to_roadmap_phase(row) for row in rows)

    def attach_goal_to_phase(self, phase_id: str, goal_id: str) -> None:
        self.get_roadmap_phase(phase_id)
        self.get_goal(goal_id)
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO platform_roadmap_phase_goals (phase_id, goal_id, attached_at) "
                "VALUES (?, ?, ?)",
                (phase_id, goal_id, _cs()._utc_now()),
            )

    def detach_goal_from_phase(self, phase_id: str, goal_id: str) -> None:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM platform_roadmap_phase_goals WHERE phase_id = ? AND goal_id = ?",
                (phase_id, goal_id),
            )
            if cur.rowcount != 1:
                raise TaskStoreError("roadmap_phase_goal_not_attached")

    def list_phase_goal_ids(self, phase_id: str) -> tuple[str, ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT goal_id FROM platform_roadmap_phase_goals WHERE phase_id = ? "
                "ORDER BY attached_at ASC",
                (phase_id,),
            ).fetchall()
            return tuple(str(row["goal_id"]) for row in rows)
