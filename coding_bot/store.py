"""SQLite persistence for poll cursors, comment dedupe, task history, and token usage."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from typing import Any

from coding_bot.models import ForgeEvent, TaskRecord


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted in RFC3339."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_today_start_iso() -> str:
    """Return UTC midnight RFC3339 timestamp for the current day."""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT00:00:00Z")


class StateStore:
    """Thread-safe SQLite store for daemon cursors and task records."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS cursors (
                    repo_key TEXT PRIMARY KEY,
                    since_iso TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS processed_comments (
                    repo_key TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    processed_at TEXT NOT NULL,
                    PRIMARY KEY (repo_key, comment_id)
                );
                CREATE TABLE IF NOT EXISTS tasks (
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
                    updated_at TEXT NOT NULL,
                    session_id TEXT,
                    cleaned_at TEXT,
                    input_tokens INTEGER DEFAULT 0,
                    output_tokens INTEGER DEFAULT 0,
                    total_tokens INTEGER DEFAULT 0,
                    patch_path TEXT,
                    issue_title TEXT,
                    issue_url TEXT,
                    branch TEXT,
                    pr_urls TEXT,
                    last_event TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_repo_created
                    ON tasks (repo_key, created_at DESC);
                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS inbox_events (
                    dedupe_key TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    repo_key TEXT NOT NULL,
                    issue_number INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    author TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    details_json TEXT NOT NULL DEFAULT '[]',
                    html_url TEXT NOT NULL,
                    notified INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_inbox_events_created
                    ON inbox_events (created_at DESC);
                """
            )
            cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            migrations = {
                "session_id": "ALTER TABLE tasks ADD COLUMN session_id TEXT;",
                "cleaned_at": "ALTER TABLE tasks ADD COLUMN cleaned_at TEXT;",
                "input_tokens": "ALTER TABLE tasks ADD COLUMN input_tokens INTEGER DEFAULT 0;",
                "output_tokens": "ALTER TABLE tasks ADD COLUMN output_tokens INTEGER DEFAULT 0;",
                "total_tokens": "ALTER TABLE tasks ADD COLUMN total_tokens INTEGER DEFAULT 0;",
                "patch_path": "ALTER TABLE tasks ADD COLUMN patch_path TEXT;",
                "issue_title": "ALTER TABLE tasks ADD COLUMN issue_title TEXT;",
                "issue_url": "ALTER TABLE tasks ADD COLUMN issue_url TEXT;",
                "branch": "ALTER TABLE tasks ADD COLUMN branch TEXT;",
                "pr_urls": "ALTER TABLE tasks ADD COLUMN pr_urls TEXT;",
                "last_event": "ALTER TABLE tasks ADD COLUMN last_event TEXT;",
            }
            for col_name, ddl in migrations.items():
                if col_name not in cols:
                    self._conn.execute(ddl)
            inbox_cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(inbox_events)").fetchall()
            }
            if "details_json" not in inbox_cols:
                self._conn.execute(
                    "ALTER TABLE inbox_events ADD COLUMN details_json TEXT NOT NULL DEFAULT '[]';"
                )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def checkpoint_wal(self) -> None:
        """Truncate SQLite WAL file to prevent unbounded growth."""
        with self._lock:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

    def get_cursor(self, repo_key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT since_iso FROM cursors WHERE repo_key = ?", (repo_key,)
            ).fetchone()
            return str(row["since_iso"]) if row else None

    def set_cursor(self, repo_key: str, since_iso: str) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cursors (repo_key, since_iso, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(repo_key) DO UPDATE SET
                    since_iso = excluded.since_iso,
                    updated_at = excluded.updated_at
                """,
                (repo_key, since_iso, now),
            )
            self._conn.commit()

    def is_comment_processed(self, repo_key: str, comment_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM processed_comments WHERE repo_key = ? AND comment_id = ?",
                (repo_key, str(comment_id)),
            ).fetchone()
            return row is not None

    def mark_comment_processed(self, repo_key: str, comment_id: str) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO processed_comments (repo_key, comment_id, processed_at)
                VALUES (?, ?, ?)
                """,
                (repo_key, str(comment_id), now),
            )
            self._conn.commit()

    def create_task(self, task: TaskRecord) -> None:
        now = utc_now_iso()
        created = task.created_at or now
        updated = task.updated_at or now
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tasks (
                    job_id, repo_key, issue_number, comment_id, mode,
                    backend, model_id, effort, status, reply_comment_id,
                    error, created_at, updated_at, session_id, cleaned_at,
                    input_tokens, output_tokens, total_tokens, patch_path,
                    issue_title, issue_url, branch, pr_urls, last_event
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task.job_id,
                    task.repo_key,
                    task.issue_number,
                    str(task.comment_id),
                    task.mode,
                    task.backend,
                    task.model_id,
                    task.effort,
                    task.status,
                    task.reply_comment_id,
                    task.error,
                    created,
                    updated,
                    task.session_id,
                    task.cleaned_at,
                    int(task.input_tokens or 0),
                    int(task.output_tokens or 0),
                    int(task.total_tokens or 0),
                    task.patch_path,
                    task.issue_title,
                    task.issue_url,
                    task.branch,
                    task.pr_urls,
                    task.last_event,
                ),
            )
            self._conn.commit()

    def update_task(
        self,
        job_id: str,
        *,
        status: str | None = None,
        reply_comment_id: str | None = None,
        error: str | None = None,
        session_id: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        total_tokens: int | None = None,
        patch_path: str | None = None,
        issue_title: str | None = None,
        issue_url: str | None = None,
        branch: str | None = None,
        pr_urls: str | None = None,
        last_event: str | None = None,
    ) -> None:
        now = utc_now_iso()
        fields: list[str] = ["updated_at = ?"]
        params: list[object] = [now]
        if status is not None:
            fields.append("status = ?")
            params.append(status)
        if reply_comment_id is not None:
            fields.append("reply_comment_id = ?")
            params.append(reply_comment_id)
        if error is not None:
            fields.append("error = ?")
            params.append(error)
        if session_id is not None:
            fields.append("session_id = ?")
            params.append(session_id)
        if input_tokens is not None:
            fields.append("input_tokens = ?")
            params.append(int(input_tokens))
        if output_tokens is not None:
            fields.append("output_tokens = ?")
            params.append(int(output_tokens))
        if total_tokens is not None:
            fields.append("total_tokens = ?")
            params.append(int(total_tokens))
        if patch_path is not None:
            fields.append("patch_path = ?")
            params.append(patch_path)
        if issue_title is not None:
            fields.append("issue_title = ?")
            params.append(issue_title)
        if issue_url is not None:
            fields.append("issue_url = ?")
            params.append(issue_url)
        if branch is not None:
            fields.append("branch = ?")
            params.append(branch)
        if pr_urls is not None:
            fields.append("pr_urls = ?")
            params.append(pr_urls)
        if last_event is not None:
            fields.append("last_event = ?")
            params.append(last_event)
        params.append(job_id)

        with self._lock:
            self._conn.execute(
                f"UPDATE tasks SET {', '.join(fields)} WHERE job_id = ?",
                tuple(params),
            )
            self._conn.commit()

    def mark_task_cleaned(self, job_id: str) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET cleaned_at = ?, updated_at = ? WHERE job_id = ?",
                (now, now, job_id),
            )
            self._conn.commit()

    def _row_to_task(self, row: sqlite3.Row) -> TaskRecord:
        return TaskRecord(
            job_id=str(row["job_id"]),
            repo_key=str(row["repo_key"]),
            issue_number=int(row["issue_number"]),
            comment_id=str(row["comment_id"]),
            mode=str(row["mode"]),
            backend=str(row["backend"]),
            model_id=str(row["model_id"]),
            effort=str(row["effort"]),
            status=str(row["status"]),
            reply_comment_id=row["reply_comment_id"],
            error=row["error"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            session_id=row["session_id"],
            cleaned_at=row["cleaned_at"],
            input_tokens=int(row["input_tokens"] or 0),
            output_tokens=int(row["output_tokens"] or 0),
            total_tokens=int(row["total_tokens"] or 0),
            patch_path=row["patch_path"],
            issue_title=row["issue_title"],
            issue_url=row["issue_url"],
            branch=row["branch"],
            pr_urls=row["pr_urls"],
            last_event=row["last_event"],
        )

    def get_task(self, job_id: str) -> TaskRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE job_id = ?", (job_id,)
            ).fetchone()
            return self._row_to_task(row) if row else None

    def get_recent_tasks(self, repo_key: str, limit: int = 10) -> list[TaskRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM tasks
                WHERE repo_key = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (repo_key, limit),
            ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def list_recent_tasks_all(
        self,
        *,
        limit: int = 100,
        since_iso: str | None = None,
        include_weixin_chat: bool = False,
    ) -> list[TaskRecord]:
        """Return recent tasks across all repositories ordered newest-first."""
        clauses: list[str] = []
        params: list[object] = []
        if since_iso:
            clauses.append("created_at >= ?")
            params.append(since_iso)
        if not include_weixin_chat:
            clauses.append("repo_key != 'weixin:chat'")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM tasks
                {where_sql}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def get_active_tasks(self, repo_key: str) -> list[TaskRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM tasks
                WHERE repo_key = ? AND status IN ('queued', 'running')
                ORDER BY created_at ASC
                """,
                (repo_key,),
            ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def get_uncleaned_tasks(self) -> list[TaskRecord]:
        """Return tasks whose logs/sessions have not been GC'd yet."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM tasks
                WHERE cleaned_at IS NULL
                ORDER BY created_at ASC
                """
            ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def get_daily_usage(self, since_iso: str | None = None) -> dict[str, int]:
        """Return total jobs and token counts created since `since_iso` (defaults to UTC midnight)."""
        cutoff = since_iso or utc_today_start_iso()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS jobs,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens
                FROM tasks
                WHERE created_at >= ?
                """,
                (cutoff,),
            ).fetchone()
            if not row:
                return {"jobs": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
            return {
                "jobs": int(row["jobs"] or 0),
                "input_tokens": int(row["input_tokens"] or 0),
                "output_tokens": int(row["output_tokens"] or 0),
                "total_tokens": int(row["total_tokens"] or 0),
            }

    def get_kv(self, key: str) -> tuple[str, str] | None:
        """Return `(value, updated_at)` for `key` from `kv_state`, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT value, updated_at FROM kv_state WHERE key = ?",
                (key,),
            ).fetchone()
            if not row:
                return None
            return str(row["value"]), str(row["updated_at"])

    def set_kv(self, key: str, value: str) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kv_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, now),
            )
            self._conn.commit()

    def delete_kv(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM kv_state WHERE key = ?", (key,))
            self._conn.commit()

    def is_inbox_seen(self, dedupe_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM inbox_events WHERE dedupe_key = ?",
                (str(dedupe_key),),
            ).fetchone()
            return row is not None

    def record_inbox_event(self, event: ForgeEvent, *, notified: bool = True) -> bool:
        """Persist an inbox event dedupe key; returns True if newly inserted."""
        dedupe_key = str(event.dedupe_key or "").strip()
        if not dedupe_key:
            return False
        created = event.created_at or utc_now_iso()
        details_json = json.dumps(list(event.details or ()), ensure_ascii=False)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO inbox_events (
                    dedupe_key, event_type, repo_key, issue_number,
                    title, author, summary, details_json, html_url, notified, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dedupe_key,
                    event.event_type,
                    event.repo_key,
                    int(event.issue_number),
                    event.item_title,
                    event.author,
                    event.summary,
                    details_json,
                    event.html_url,
                    1 if notified else 0,
                    created,
                ),
            )
            self._conn.commit()
            return cur.rowcount > 0

    @staticmethod
    def _row_to_inbox_dict(r: sqlite3.Row) -> dict[str, Any]:
        raw_details = str(r["details_json"] or "[]")
        try:
            parsed = json.loads(raw_details)
            details = [str(x) for x in parsed if str(x).strip()] if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            details = []
        return {
            "id": int(r["id"]),
            "dedupe_key": str(r["dedupe_key"]),
            "event_type": str(r["event_type"]),
            "repo_key": str(r["repo_key"]),
            "issue_number": int(r["issue_number"]),
            "title": str(r["title"]),
            "author": str(r["author"]),
            "summary": str(r["summary"]),
            "details": details,
            "html_url": str(r["html_url"]),
            "notified": bool(r["notified"]),
            "created_at": str(r["created_at"]),
        }

    def list_recent_inbox_events(
        self,
        *,
        limit: int = 15,
        only_notified: bool = True,
    ) -> list[dict[str, Any]]:
        """Return recent recorded inbox events ordered newest-first."""
        where_sql = "WHERE notified = 1" if only_notified else ""
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT rowid AS id, dedupe_key, event_type, repo_key, issue_number,
                       title, author, summary, details_json, html_url, notified, created_at
                FROM inbox_events
                {where_sql}
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            return [self._row_to_inbox_dict(r) for r in rows]

    def list_inbox_events_since(
        self,
        *,
        since_id: int = 0,
        repo_slug: str = "",
        limit: int = 50,
        only_notified: bool = True,
    ) -> list[dict[str, Any]]:
        """Return inbox events ordered oldest-first (by SQLite rowid) for incremental streaming.

        When ``since_id <= 0``, returns the most recent ``limit`` events ordered chronologically
        so a newly attached watcher gets recent context and the latest cursor ID.
        """
        clauses: list[str] = []
        params: list[object] = []
        if only_notified:
            clauses.append("notified = 1")
        if since_id > 0:
            clauses.append("rowid > ?")
            params.append(int(since_id))
        repo_clean = (repo_slug or "").strip().lower()
        if repo_clean:
            if "/" in repo_clean:
                clauses.append("(LOWER(repo_key) = ? OR LOWER(repo_key) LIKE ?)")
                params.extend([repo_clean, f"%:{repo_clean}"])
            else:
                clauses.append(
                    "(LOWER(repo_key) = ? OR LOWER(repo_key) LIKE ? OR LOWER(repo_key) LIKE ?)"
                )
                params.extend([repo_clean, f"%/{repo_clean}", f"%:{repo_clean}"])
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, int(limit))
        with self._lock:
            if since_id > 0:
                rows = self._conn.execute(
                    f"""
                    SELECT rowid AS id, dedupe_key, event_type, repo_key, issue_number,
                           title, author, summary, details_json, html_url, notified, created_at
                    FROM inbox_events
                    {where_sql}
                    ORDER BY rowid ASC
                    LIMIT ?
                    """,
                    [*params, lim],
                ).fetchall()
                return [self._row_to_inbox_dict(r) for r in rows]

            rows = self._conn.execute(
                f"""
                SELECT rowid AS id, dedupe_key, event_type, repo_key, issue_number,
                       title, author, summary, details_json, html_url, notified, created_at
                FROM inbox_events
                {where_sql}
                ORDER BY rowid DESC
                LIMIT ?
                """,
                [*params, lim],
            ).fetchall()
            return [self._row_to_inbox_dict(r) for r in reversed(rows)]

    def list_touched_issue_numbers(
        self, repo_key: str, *, since_iso: str | None = None
    ) -> set[int]:
        """Return distinct positive issue/PR numbers with coding-bot task history in `repo_key`."""
        with self._lock:
            if since_iso:
                rows = self._conn.execute(
                    """
                    SELECT DISTINCT issue_number
                    FROM tasks
                    WHERE repo_key = ? AND issue_number > 0 AND created_at >= ?
                    """,
                    (repo_key, since_iso),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT DISTINCT issue_number
                    FROM tasks
                    WHERE repo_key = ? AND issue_number > 0
                    """,
                    (repo_key,),
                ).fetchall()
            return {int(r["issue_number"]) for r in rows}
