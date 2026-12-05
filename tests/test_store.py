"""Tests for SQLite cursor, comment dedupe, and task lifecycle."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from coding_bot.models import TaskRecord
from coding_bot.store import StateStore


class StoreTests(unittest.TestCase):
    def test_cursor_dedupe_and_task_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                self.assertIsNone(store.get_cursor("gitea:a/b"))
                store.set_cursor("gitea:a/b", "2026-12-03T00:00:00Z")
                self.assertEqual(store.get_cursor("gitea:a/b"), "2026-12-03T00:00:00Z")

                self.assertFalse(store.is_comment_processed("gitea:a/b", "101"))
                store.mark_comment_processed("gitea:a/b", "101")
                store.mark_comment_processed("gitea:a/b", "101")
                self.assertTrue(store.is_comment_processed("gitea:a/b", "101"))

                store.create_task(
                    TaskRecord(
                        job_id="job-1",
                        repo_key="gitea:a/b",
                        issue_number=12,
                        comment_id="101",
                        mode="review",
                        backend="agy",
                        model_id="gemini-4-neon",
                        effort="high",
                        status="queued",
                        reply_comment_id="202",
                    )
                )
                self.assertEqual(len(store.get_active_tasks("gitea:a/b")), 1)
                store.update_task("job-1", status="succeeded")
                self.assertEqual(len(store.get_active_tasks("gitea:a/b")), 0)
                recent = store.get_recent_tasks("gitea:a/b")
                self.assertEqual(recent[0].status, "succeeded")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
