"""Tests for Issue/PR-close lifecycle GC and exact bot-session cleanup."""

from __future__ import annotations

import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from coding_bot.gc import LifecycleCleaner
from coding_bot.git_ops import GitWorkspaceManager
from coding_bot.models import IssueOrPR, TaskRecord
from coding_bot.store import StateStore
from tests.helpers import make_test_config


class _GCProvider:
    def __init__(self, states: dict[int, str]) -> None:
        self.states = states

    def get_issue_or_pr(self, repo_slug: str, number: int) -> IssueOrPR:
        return IssueOrPR(
            number=number,
            title=f"Issue #{number}",
            body="",
            author="alice",
            is_pr=True,
            state=self.states.get(number, "open"),
        )


class GcTests(unittest.TestCase):
    def test_schema_migration_adds_session_id_and_cleaned_at(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            # Seed a legacy DB without session_id / cleaned_at columns
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE tasks (
                    job_id TEXT PRIMARY KEY,
                    repo_key TEXT NOT NULL,
                    issue_number INTEGER NOT NULL,
                    comment_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    backend TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    effort TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reply_comment_id TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.commit()
            conn.close()

            store = StateStore(db_path)
            try:
                store.create_task(
                    TaskRecord(
                        job_id="job-m1",
                        repo_key="gitea:acme/demo-repo",
                        issue_number=1,
                        comment_id="c1",
                        mode="ask",
                        backend="agy",
                        model_id="gemini-4-neon",
                        effort="high",
                        status="succeeded",
                        session_id="conv-123",
                    )
                )
                tasks = store.get_uncleaned_tasks()
                self.assertEqual(len(tasks), 1)
                self.assertEqual(tasks[0].session_id, "conv-123")
                self.assertIsNone(tasks[0].cleaned_at)
            finally:
                store.close()

    def test_gc_cleans_closed_issue_sessions_and_logs_but_keeps_open_issues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "work_root"
            claude_dir = Path(tmp) / "claude_projects" / "proj-a"
            claude_dir.mkdir(parents=True)
            (claude_dir / "cl-sess-closed.jsonl").write_text("{}\n", encoding="utf-8")
            (claude_dir / "cl-sess-personal.jsonl").write_text("{}\n", encoding="utf-8")

            cfg = make_test_config(work_root)
            store = StateStore(work_root / "state.db")
            git_mgr = GitWorkspaceManager(work_root)
            logs_dir = work_root / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)

            # Closed issue #100 (agy + claude tasks) vs Open issue #200
            store.create_task(
                TaskRecord(
                    job_id="job-closed-agy",
                    repo_key="gitea:acme/demo-repo",
                    issue_number=100,
                    comment_id="1",
                    mode="ask",
                    backend="agy",
                    model_id="gemini-4-neon",
                    effort="medium",
                    status="succeeded",
                    session_id="agy-conv-1,agy-conv-2",
                )
            )
            store.create_task(
                TaskRecord(
                    job_id="job-closed-cl",
                    repo_key="gitea:acme/demo-repo",
                    issue_number=100,
                    comment_id="2",
                    mode="review",
                    backend="claude",
                    model_id="sonnet",
                    effort="high",
                    status="succeeded",
                    session_id="cl-sess-closed",
                )
            )
            store.create_task(
                TaskRecord(
                    job_id="job-open",
                    repo_key="gitea:acme/demo-repo",
                    issue_number=200,
                    comment_id="3",
                    mode="ask",
                    backend="agy",
                    model_id="gemini-4-neon",
                    effort="medium",
                    status="succeeded",
                    session_id="agy-conv-open",
                )
            )

            (logs_dir / "job-closed-agy.log").write_text("log1", encoding="utf-8")
            (logs_dir / "job-closed-cl.log").write_text("log2", encoding="utf-8")
            (logs_dir / "job-open.log").write_text("log3", encoding="utf-8")

            ran_cmds: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                ran_cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            cleaner = LifecycleCleaner(
                config=cfg,
                store=store,
                git_mgr=git_mgr,
                providers={"gitea": _GCProvider({100: "closed", 200: "open"})},
                claude_projects_dir=Path(tmp) / "claude_projects",
                run_cmd=fake_run,
            )
            try:
                stats = cleaner.run_gc_pass()
                self.assertEqual(stats["issues_checked"], 2)
                self.assertEqual(stats["tasks_cleaned"], 2)
                self.assertEqual(stats["sessions_cleaned"], 3)

                # Only bot-owned closed agy sessions were cleaned (exact IDs, never global --older-than)
                self.assertEqual(
                    ran_cmds,
                    [
                        ["agy", "conversations", "clean", "agy-conv-1", "--yes"],
                        ["agy", "conversations", "clean", "agy-conv-2", "--yes"],
                    ],
                )
                # Bot-owned closed claude session deleted; user's personal session untouched
                self.assertFalse((claude_dir / "cl-sess-closed.jsonl").exists())
                self.assertTrue((claude_dir / "cl-sess-personal.jsonl").exists())

                # Closed logs deleted; open log preserved
                self.assertFalse((logs_dir / "job-closed-agy.log").exists())
                self.assertFalse((logs_dir / "job-closed-cl.log").exists())
                self.assertTrue((logs_dir / "job-open.log").exists())

                # Only open task remains uncleaned
                remaining = store.get_uncleaned_tasks()
                self.assertEqual([t.job_id for t in remaining], ["job-open"])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
