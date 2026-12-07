"""SQLite WAL ledger for unique PR/branch tracking and 1:N session bindings.

Shared identically by the central daemon (`state.db`) and per-machine offline backup
databases (`~/.coding-bot/local-sessions.db`).
"""

from __future__ import annotations

import re
import sqlite3
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from coding_bot.sessions.models import BranchSession, PushRecord, TrackedBranch


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_network_git_remote(remote_url: str) -> bool:
    """Return True only for real network Git remotes (excludes local paths / `file://` test repos)."""
    raw = (remote_url or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if low.startswith(("file://", "/", "./", "../", "~")):
        return False
    # Windows drive path e.g. C:\repo or C:/repo
    if re.match(r"^[a-zA-Z]:[\\/]", raw):
        return False
    if low.startswith(("https://", "http://", "ssh://", "git://")):
        return True
    # SCP-style SSH remote: git@host:owner/repo (must not contain path separators before ':')
    return re.match(r"^[^@/\s\\]+@[^:/\s\\]+:.+$", raw) is not None


def is_temp_directory(cwd: Path) -> bool:
    """Return True if `cwd` resides inside a system temp directory (typically unit-test sandboxes)."""
    try:
        resolved = str(Path(cwd).expanduser().resolve()).lower().replace("\\", "/")
    except OSError:
        resolved = str(cwd).lower().replace("\\", "/")
    sys_tmp = str(Path(tempfile.gettempdir()).resolve()).lower().replace("\\", "/").rstrip("/")
    prefixes = [
        "/tmp/",
        "/private/tmp/",
        "/var/folders/",
        "/private/var/folders/",
        f"{sys_tmp}/",
    ]
    return any(resolved.startswith(p) or resolved == p.rstrip("/") for p in prefixes if p != "/")


def parse_repo_slug_from_remote(remote_url: str) -> str:
    """Extract normalized `owner/repo` slug from SSH or HTTPS Git remote URLs."""
    raw = (remote_url or "").strip()
    if not raw:
        return ""
    if raw.endswith(".git"):
        raw = raw[:-4]
    raw = raw.rstrip("/")

    # SSH SCP-like syntax: git@host:owner/repo or gitea@host:org/repo
    scp_match = re.match(r"^[^@/\s]+@[^:/\s]+:(.+)$", raw)
    if scp_match:
        path = scp_match.group(1).strip("/")
    else:
        # URL syntax: https://host/subpath/owner/repo or ssh://git@host:22/owner/repo
        url_match = re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://[^/]+/(.+)$", raw)
        if not url_match:
            return raw.strip("/")
        path = url_match.group(1).strip("/")

    parts = [p for p in path.split("/") if p]
    if len(parts) >= 2:
        return f"{parts[-2]}/{parts[-1]}"
    return path


class SessionLedger:
    """Thread-safe SQLite WAL store for `tracked_branches` and `branch_sessions`."""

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
                CREATE TABLE IF NOT EXISTS tracked_branches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    repo_slug TEXT NOT NULL,
                    branch TEXT NOT NULL,
                    pr_number INTEGER,
                    pr_title TEXT NOT NULL DEFAULT '',
                    pr_url TEXT NOT NULL DEFAULT '',
                    pr_state TEXT NOT NULL DEFAULT '',
                    remote_url TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(repo_slug, branch)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_tracked_branches_repo_pr
                    ON tracked_branches (repo_slug, pr_number)
                    WHERE pr_number IS NOT NULL;
                CREATE INDEX IF NOT EXISTS idx_tracked_branches_updated
                    ON tracked_branches (updated_at DESC);

                CREATE TABLE IF NOT EXISTS branch_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    branch_record_id INTEGER NOT NULL
                        REFERENCES tracked_branches(id) ON DELETE CASCADE,
                    host_id TEXT NOT NULL,
                    ssh_target TEXT NOT NULL DEFAULT '',
                    client_id TEXT NOT NULL,
                    session_id TEXT NOT NULL DEFAULT '',
                    session_name TEXT NOT NULL DEFAULT '',
                    cwd TEXT NOT NULL DEFAULT '',
                    resumable INTEGER NOT NULL DEFAULT 0,
                    last_head_sha TEXT NOT NULL DEFAULT '',
                    push_count INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    synced_at TEXT,
                    UNIQUE(branch_record_id, host_id, client_id, session_id)
                );
                CREATE INDEX IF NOT EXISTS idx_branch_sessions_branch_updated
                    ON branch_sessions (branch_record_id, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_branch_sessions_lookup
                    ON branch_sessions (host_id, client_id, session_id);
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def record_push(
        self,
        record: PushRecord,
        *,
        mark_synced: bool = False,
        is_sync_replay: bool = False,
    ) -> tuple[int, int]:
        """Idempotently upsert a push event into `tracked_branches` and `branch_sessions`.

        Returns `(branch_record_id, session_row_id)`.
        """
        repo_slug = record.repo_slug.strip()
        branch = record.branch.strip()
        host_id = record.host_id.strip() or "local"
        client_id = record.client_id.strip() or "manual"
        session_id = record.session_id.strip()
        ts = record.pushed_at.strip() or _utc_now_iso()
        synced_val = _utc_now_iso() if mark_synced else None

        if not repo_slug or not branch:
            raise ValueError("PushRecord requires non-empty repo_slug and branch")

        with self._lock:
            row = self._conn.execute(
                "SELECT id, updated_at, remote_url FROM tracked_branches "
                "WHERE repo_slug = ? AND branch = ?",
                (repo_slug, branch),
            ).fetchone()
            if row is None:
                cur = self._conn.execute(
                    """
                    INSERT INTO tracked_branches (
                        repo_slug, branch, remote_url, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (repo_slug, branch, record.remote_url, ts, ts),
                )
                branch_id = int(cur.lastrowid)
            else:
                branch_id = int(row["id"])
                new_updated = max(str(row["updated_at"]), ts)
                new_remote = record.remote_url or str(row["remote_url"])
                self._conn.execute(
                    "UPDATE tracked_branches SET updated_at = ?, remote_url = ? WHERE id = ?",
                    (new_updated, new_remote, branch_id),
                )

            srow = self._conn.execute(
                """
                SELECT id, push_count, updated_at, last_head_sha, session_name, ssh_target, cwd
                FROM branch_sessions
                WHERE branch_record_id = ? AND host_id = ? AND client_id = ? AND session_id = ?
                """,
                (branch_id, host_id, client_id, session_id),
            ).fetchone()
            if srow is None:
                scur = self._conn.execute(
                    """
                    INSERT INTO branch_sessions (
                        branch_record_id, host_id, ssh_target, client_id,
                        session_id, session_name, cwd, resumable,
                        last_head_sha, push_count, created_at, updated_at, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        branch_id,
                        host_id,
                        record.ssh_target,
                        client_id,
                        session_id,
                        record.session_name,
                        record.cwd,
                        1 if record.resumable else 0,
                        record.head_sha,
                        ts,
                        ts,
                        synced_val,
                    ),
                )
                session_row_id = int(scur.lastrowid)
            else:
                session_row_id = int(srow["id"])
                existing_updated = str(srow["updated_at"])
                existing_sha = str(srow["last_head_sha"])
                existing_count = int(srow["push_count"])
                # Avoid double-counting on idempotent sync replays for the same SHA/timestamp.
                if is_sync_replay and (ts <= existing_updated or record.head_sha == existing_sha):
                    new_count = existing_count
                else:
                    new_count = existing_count + 1
                new_updated = max(existing_updated, ts)
                new_sha = record.head_sha if ts >= existing_updated and record.head_sha else existing_sha
                new_name = record.session_name or str(srow["session_name"])
                new_ssh = record.ssh_target or str(srow["ssh_target"])
                new_cwd = record.cwd or str(srow["cwd"])
                self._conn.execute(
                    """
                    UPDATE branch_sessions
                    SET ssh_target = ?,
                        session_name = ?,
                        cwd = ?,
                        resumable = ?,
                        last_head_sha = ?,
                        push_count = ?,
                        updated_at = ?,
                        synced_at = ?
                    WHERE id = ?
                    """,
                    (
                        new_ssh,
                        new_name,
                        new_cwd,
                        1 if record.resumable else 0,
                        new_sha,
                        new_count,
                        new_updated,
                        synced_val,
                        session_row_id,
                    ),
                )
            self._conn.commit()
            return branch_id, session_row_id

    def bind_pr(
        self,
        repo_slug: str,
        branch: str,
        pr_number: int,
        *,
        pr_title: str = "",
        pr_url: str = "",
        pr_state: str = "open",
    ) -> bool:
        """Bind a discovered PR number/metadata onto the matching `(repo_slug, branch)` entry.

        Maintains strict uniqueness on `(repo_slug, pr_number)` by merging session history
        if an older row already held that PR number.
        """
        slug = repo_slug.strip()
        br = branch.strip()
        if not slug or not br or pr_number <= 0:
            return False
        now = _utc_now_iso()
        with self._lock:
            by_branch = self._conn.execute(
                "SELECT id, pr_number, pr_title, pr_url, pr_state FROM tracked_branches "
                "WHERE repo_slug = ? AND branch = ?",
                (slug, br),
            ).fetchone()
            if by_branch is None:
                return False

            target_id = int(by_branch["id"])
            by_pr = self._conn.execute(
                "SELECT id, created_at FROM tracked_branches "
                "WHERE repo_slug = ? AND pr_number = ?",
                (slug, pr_number),
            ).fetchone()
            if by_pr is not None and int(by_pr["id"]) != target_id:
                old_id = int(by_pr["id"])
                # Merge any sessions from the duplicate PR row into target_id before removing it.
                old_sessions = self._conn.execute(
                    "SELECT * FROM branch_sessions WHERE branch_record_id = ?",
                    (old_id,),
                ).fetchall()
                for os_row in old_sessions:
                    self._conn.execute(
                        """
                        INSERT INTO branch_sessions (
                            branch_record_id, host_id, ssh_target, client_id,
                            session_id, session_name, cwd, resumable,
                            last_head_sha, push_count, created_at, updated_at, synced_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(branch_record_id, host_id, client_id, session_id)
                        DO UPDATE SET
                            push_count = MAX(branch_sessions.push_count, excluded.push_count),
                            created_at = MIN(branch_sessions.created_at, excluded.created_at),
                            updated_at = MAX(branch_sessions.updated_at, excluded.updated_at)
                        """,
                        (
                            target_id,
                            os_row["host_id"],
                            os_row["ssh_target"],
                            os_row["client_id"],
                            os_row["session_id"],
                            os_row["session_name"],
                            os_row["cwd"],
                            os_row["resumable"],
                            os_row["last_head_sha"],
                            os_row["push_count"],
                            os_row["created_at"],
                            os_row["updated_at"],
                            os_row["synced_at"],
                        ),
                    )
                self._conn.execute("DELETE FROM tracked_branches WHERE id = ?", (old_id,))

            changed = (
                by_branch["pr_number"] != pr_number
                or (pr_title and str(by_branch["pr_title"]) != pr_title)
                or (pr_url and str(by_branch["pr_url"]) != pr_url)
                or (pr_state and str(by_branch["pr_state"]) != pr_state)
            )
            self._conn.execute(
                """
                UPDATE tracked_branches
                SET pr_number = ?,
                    pr_title = CASE WHEN ? != '' THEN ? ELSE pr_title END,
                    pr_url = CASE WHEN ? != '' THEN ? ELSE pr_url END,
                    pr_state = CASE WHEN ? != '' THEN ? ELSE pr_state END,
                    updated_at = CASE WHEN ? THEN ? ELSE updated_at END
                WHERE id = ?
                """,
                (
                    pr_number,
                    pr_title,
                    pr_title,
                    pr_url,
                    pr_url,
                    pr_state,
                    pr_state,
                    1 if changed else 0,
                    now,
                    target_id,
                ),
            )
            self._conn.commit()
            return changed

    def list_unsynced(self, limit: int = 100) -> list[tuple[int, PushRecord]]:
        """Return local backup session rows not yet acknowledged by the central ledger."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    bs.id AS session_row_id,
                    tb.repo_slug,
                    tb.branch,
                    tb.remote_url,
                    bs.host_id,
                    bs.ssh_target,
                    bs.client_id,
                    bs.session_id,
                    bs.session_name,
                    bs.cwd,
                    bs.resumable,
                    bs.last_head_sha,
                    bs.updated_at
                FROM branch_sessions bs
                JOIN tracked_branches tb ON tb.id = bs.branch_record_id
                WHERE bs.synced_at IS NULL
                ORDER BY bs.updated_at ASC
                LIMIT ?
                """,
                (max(1, limit),),
            ).fetchall()
        results: list[tuple[int, PushRecord]] = []
        for r in rows:
            results.append(
                (
                    int(r["session_row_id"]),
                    PushRecord(
                        repo_slug=str(r["repo_slug"]),
                        branch=str(r["branch"]),
                        head_sha=str(r["last_head_sha"]),
                        host_id=str(r["host_id"]),
                        ssh_target=str(r["ssh_target"]),
                        client_id=str(r["client_id"]),
                        session_id=str(r["session_id"]),
                        session_name=str(r["session_name"]),
                        cwd=str(r["cwd"]),
                        resumable=bool(r["resumable"]),
                        pushed_at=str(r["updated_at"]),
                        remote_url=str(r["remote_url"]),
                    ),
                )
            )
        return results

    def mark_synced(self, session_row_ids: list[int]) -> None:
        if not session_row_ids:
            return
        now = _utc_now_iso()
        with self._lock:
            placeholders = ",".join("?" for _ in session_row_ids)
            self._conn.execute(
                f"UPDATE branch_sessions SET synced_at = ? WHERE id IN ({placeholders})",
                [now, *session_row_ids],
            )
            self._conn.commit()

    def _hydrate_branches(self, branch_rows: list[sqlite3.Row]) -> list[TrackedBranch]:
        if not branch_rows:
            return []
        ids = [int(r["id"]) for r in branch_rows]
        placeholders = ",".join("?" for _ in ids)
        srows = self._conn.execute(
            f"""
            SELECT * FROM branch_sessions
            WHERE branch_record_id IN ({placeholders})
            ORDER BY updated_at DESC, id DESC
            """,
            ids,
        ).fetchall()
        by_branch: dict[int, list[BranchSession]] = {bid: [] for bid in ids}
        for sr in srows:
            bs = BranchSession(
                id=int(sr["id"]),
                branch_record_id=int(sr["branch_record_id"]),
                host_id=str(sr["host_id"]),
                ssh_target=str(sr["ssh_target"]),
                client_id=str(sr["client_id"]),
                session_id=str(sr["session_id"]),
                session_name=str(sr["session_name"]),
                cwd=str(sr["cwd"]),
                resumable=bool(sr["resumable"]),
                last_head_sha=str(sr["last_head_sha"]),
                push_count=int(sr["push_count"]),
                created_at=str(sr["created_at"]),
                updated_at=str(sr["updated_at"]),
                synced_at=str(sr["synced_at"]) if sr["synced_at"] else None,
            )
            by_branch[bs.branch_record_id].append(bs)

        out: list[TrackedBranch] = []
        for br in branch_rows:
            bid = int(br["id"])
            out.append(
                TrackedBranch(
                    id=bid,
                    repo_slug=str(br["repo_slug"]),
                    branch=str(br["branch"]),
                    pr_number=int(br["pr_number"]) if br["pr_number"] is not None else None,
                    pr_title=str(br["pr_title"]),
                    pr_url=str(br["pr_url"]),
                    pr_state=str(br["pr_state"]),
                    remote_url=str(br["remote_url"]),
                    created_at=str(br["created_at"]),
                    updated_at=str(br["updated_at"]),
                    sessions=tuple(by_branch.get(bid, ())),
                )
            )
        return out

    def list_branches(
        self,
        *,
        repo_slug: str = "",
        pr_number: int | None = None,
        branch: str = "",
        host_id: str = "",
        pr_only: bool = False,
        open_only: bool = False,
        limit: int = 30,
    ) -> list[TrackedBranch]:
        clauses: list[str] = []
        params: list[object] = []
        if repo_slug:
            if "/" in repo_slug:
                clauses.append("LOWER(tb.repo_slug) = LOWER(?)")
                params.append(repo_slug.strip())
            else:
                clauses.append(
                    "(LOWER(tb.repo_slug) = LOWER(?) OR LOWER(tb.repo_slug) LIKE LOWER(?))"
                )
                params.extend([repo_slug.strip(), f"%/{repo_slug.strip()}"])
        if pr_number is not None:
            clauses.append("tb.pr_number = ?")
            params.append(pr_number)
        if pr_only:
            clauses.append("tb.pr_number IS NOT NULL")
        if open_only:
            clauses.append("LOWER(tb.pr_state) = 'open'")
        if branch:
            clauses.append("tb.branch = ?")
            params.append(branch.strip())
        if host_id:
            clauses.append(
                "EXISTS (SELECT 1 FROM branch_sessions bs "
                "WHERE bs.branch_record_id = tb.id AND LOWER(bs.host_id) = LOWER(?))"
            )
            params.append(host_id.strip())

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT tb.* FROM tracked_branches tb
                {where_sql}
                ORDER BY tb.updated_at DESC, tb.id DESC
                LIMIT ?
                """,
                [*params, max(1, limit)],
            ).fetchall()
            return self._hydrate_branches(rows)

    def prune_local_noise(self) -> int:
        """Delete junk records created by local-filesystem unit-test pushes or non-branch refs."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, repo_slug, branch, pr_number, remote_url FROM tracked_branches"
            ).fetchall()
            bad_ids: list[int] = []
            for r in rows:
                if r["pr_number"] is not None:
                    continue
                br = str(r["branch"] or "")
                remote = str(r["remote_url"] or "")
                slug = str(r["repo_slug"] or "").lower()
                if br.startswith("refs/"):
                    bad_ids.append(int(r["id"]))
                    continue
                if remote and not is_network_git_remote(remote):
                    bad_ids.append(int(r["id"]))
                    continue
                if slug.startswith(("var/folders/", "private/var/folders/", "tmp/", "private/tmp/")):
                    bad_ids.append(int(r["id"]))
                    continue
            if not bad_ids:
                return 0
            placeholders = ",".join("?" for _ in bad_ids)
            self._conn.execute(
                f"DELETE FROM tracked_branches WHERE id IN ({placeholders})",
                bad_ids,
            )
            self._conn.commit()
            return len(bad_ids)

    def get_by_repo_pr(self, repo_slug: str, pr_number: int) -> TrackedBranch | None:
        items = self.list_branches(repo_slug=repo_slug, pr_number=pr_number, limit=1)
        return items[0] if items else None

    def find_branch(self, target: str) -> TrackedBranch | None:
        """Resolve flexible user target: `org/repo#123`, `repo#123`, `#123`, PR URL, or branch."""
        raw = (target or "").strip()
        if not raw:
            return None

        # PR URL: https://host/.../owner/repo/pulls/123 or .../pull/123
        url_m = re.search(r"/([^/\s]+/[^/\s]+)/(?:pulls?|issues)/(\d+)(?:[/?#].*)?$", raw)
        if url_m:
            items = self.list_branches(
                repo_slug=url_m.group(1),
                pr_number=int(url_m.group(2)),
                limit=1,
            )
            if items:
                return items[0]

        # `org/repo#123` or `repo#123` or `#123`
        pr_m = re.match(r"^(?:([^#\s]+))?#(\d+)$", raw)
        if pr_m:
            repo_part = (pr_m.group(1) or "").strip()
            pr_num = int(pr_m.group(2))
            items = self.list_branches(repo_slug=repo_part, pr_number=pr_num, limit=1)
            if items:
                return items[0]

        # `repo:branch`
        if ":" in raw and not raw.startswith(("http://", "https://", "ssh://")):
            repo_part, br_part = raw.split(":", 1)
            items = self.list_branches(
                repo_slug=repo_part.strip(),
                branch=br_part.strip(),
                limit=1,
            )
            if items:
                return items[0]

        # Direct branch name
        items = self.list_branches(branch=raw, limit=1)
        return items[0] if items else None

    def find_branches_sharing_session(
        self, host_id: str, client_id: str, session_id: str
    ) -> list[TrackedBranch]:
        """Return all tracked branches associated with the same `(host_id, client_id, session_id)`."""
        if not session_id:
            return []
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT tb.* FROM tracked_branches tb
                JOIN branch_sessions bs ON bs.branch_record_id = tb.id
                WHERE bs.host_id = ? AND bs.client_id = ? AND bs.session_id = ?
                ORDER BY tb.updated_at DESC
                """,
                (host_id, client_id, session_id),
            ).fetchall()
            return self._hydrate_branches(rows)
