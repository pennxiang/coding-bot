"""Unit tests for the task board aggregator, live forge status queries, and Web dashboard."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from coding_bot.board import BoardService, compute_remote_blockers, format_board_text
from coding_bot.config import (
    AgentConfig,
    AppConfig,
    ConfigError,
    DashboardConfig,
    GeneralConfig,
    ProviderConfig,
    RepoConfig,
    load_config,
)
from coding_bot.daemon import CodingBotDaemon
from coding_bot.dashboard import DashboardServer
from coding_bot.models import CheckStatus, RemoteItemStatus, ReviewSummary, TaskRecord
from coding_bot.providers.base import ForgeProvider, ProviderError
from coding_bot.providers.gitea import GiteaProvider
from coding_bot.providers.github import GitHubProvider
from coding_bot.store import StateStore
from coding_bot.weixin import WeixinMessage


class _FakeProvider(ForgeProvider):
    def __init__(self, statuses: dict[tuple[str, int], RemoteItemStatus]) -> None:
        self._statuses = statuses
        self.calls: list[tuple[str, int]] = []

    def check_auth(self) -> str:
        return "tester"

    def list_recent_comments(self, repo_slug: str, since_iso: str | None) -> list[Any]:
        return []

    def get_issue_or_pr(self, repo_slug: str, number: int) -> Any:
        raise NotImplementedError

    def list_thread_comments(self, repo_slug: str, number: int) -> list[Any]:
        return []

    def post_comment(self, repo_slug: str, number: int, body: str) -> str:
        return "1"

    def update_comment(
        self, repo_slug: str, comment_id: str, body: str, *, fallback_issue_number: int = 0
    ) -> None:
        return None

    def create_draft_pr(
        self, repo_slug: str, title: str, body: str, head: str, base: str
    ) -> tuple[int, str]:
        return 1, f"https://example.test/{repo_slug}/pulls/1"

    def repo_clone_url(self, repo_slug: str) -> str:
        return f"https://example.test/{repo_slug}.git"

    def get_remote_item_status(self, repo_slug: str, number: int) -> RemoteItemStatus:
        self.calls.append((repo_slug, number))
        st = self._statuses.get((repo_slug, number))
        if st is None:
            return RemoteItemStatus(
                repo_slug=repo_slug, number=number, is_pr=False, state="unknown"
            )
        return st


def _make_config(tmp_dir: Path) -> AppConfig:
    return AppConfig(
        general=GeneralConfig(
            triggers=("@bot",),
            reply_marker="<!-- coding-bot -->",
            poll_interval_sec=15,
            default_backend="agy",
            default_effort="high",
            default_timeout_sec=600,
            work_root=tmp_dir,
            bot_name="TestBot",
        ),
        providers={
            "gitea": ProviderConfig(
                name="gitea",
                type="gitea",
                base_url="https://gitea.example.com",
                allowed_users=("alice",),
                token_env="DUMMY",
            )
        },
        repos=(
            RepoConfig(provider="gitea", slug="org/app"),
            RepoConfig(provider="gitea", slug="org/lib"),
        ),
        agents={
            "agy": AgentConfig(name="agy", bin="agy", default_model="neon"),
        },
        dashboard=DashboardConfig(enabled=True, host="127.0.0.1", port=0, cache_ttl_sec=60),
    )


class TestBoardStoreMigration(unittest.TestCase):
    def test_legacy_db_migrates_and_persists_board_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            # Create a legacy tasks table without the 5 new board columns.
            conn = sqlite3.connect(str(db_path))
            conn.execute(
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
                    session_id TEXT,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    patch_path TEXT,
                    cleaned_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.commit()
            conn.close()

            store = StateStore(db_path)
            try:
                store.create_task(
                    TaskRecord(
                        job_id="job-1",
                        repo_key="gitea:org/app",
                        issue_number=42,
                        comment_id="c1",
                        mode="fix",
                        backend="agy",
                        model_id="neon",
                        effort="high",
                        status="running",
                        issue_title="Fix timeout",
                        issue_url="https://gitea.example.com/org/app/issues/42",
                        branch="coding-bot/fix-issue-42",
                        last_event="running tests",
                    )
                )
                store.create_task(
                    TaskRecord(
                        job_id="wxchat-1",
                        repo_key="weixin:chat",
                        issue_number=0,
                        comment_id="wx-1",
                        mode="ask",
                        backend="agy",
                        model_id="neon",
                        effort="medium",
                        status="succeeded",
                    )
                )
                prs_json = json.dumps(
                    [{"repo": "org/app", "number": 99, "url": "https://gitea.example.com/org/app/pulls/99"}]
                )
                store.update_task("job-1", status="succeeded", pr_urls=prs_json, last_event="completed")

                rec = store.get_task("job-1")
                assert rec is not None
                self.assertEqual(rec.issue_title, "Fix timeout")
                self.assertEqual(rec.branch, "coding-bot/fix-issue-42")
                self.assertEqual(rec.pr_urls, prs_json)
                self.assertEqual(rec.last_event, "completed")

                board_tasks = store.list_recent_tasks_all(include_weixin_chat=False)
                self.assertEqual([t.job_id for t in board_tasks], ["job-1"])
                all_tasks = store.list_recent_tasks_all(include_weixin_chat=True)
                self.assertEqual(len(all_tasks), 2)
            finally:
                store.close()


class TestProviderRemoteStatus(unittest.TestCase):
    def test_gitea_pr_status_with_checks_reviews_and_issue_fallback(self) -> None:
        cfg = ProviderConfig(
            name="gitea",
            type="gitea",
            base_url="https://gitea.example.com",
            allowed_users=("alice",),
            token_env="DUMMY",
        )
        prov = GiteaProvider(cfg, "tok")

        def _fake_req(method: str, path: str, body: Any = None) -> Any:
            if path == "/repos/org/app/pulls/10":
                return {
                    "state": "open",
                    "merged": False,
                    "title": "Fix bug",
                    "html_url": "https://gitea.example.com/org/app/pulls/10",
                    "mergeable": False,
                    "draft": False,
                    "head": {"sha": "abc123", "ref": "feat/fix"},
                }
            if path == "/repos/org/app/commits/abc123/status":
                return {
                    "statuses": [
                        {
                            "context": "ci/unit",
                            "status": "failure",
                            "description": "2 failed",
                            "target_url": "https://ci.example.com/1",
                        },
                        {
                            "context": "ci/lint",
                            "status": "success",
                            "description": "ok",
                            "target_url": "",
                        },
                    ]
                }
            if path == "/repos/org/app/pulls/10/reviews":
                return [
                    {"user": {"login": "bob"}, "state": "COMMENTED"},
                    {"user": {"login": "bob"}, "state": "REQUEST_CHANGES"},
                    {"user": {"login": "carol"}, "state": "APPROVED"},
                ]
            if path == "/repos/org/app/pulls/20":
                raise ProviderError("HTTP 404 Not Found", status_code=404)
            if path == "/repos/org/app/issues/20":
                return {
                    "state": "closed",
                    "title": "Closed issue",
                    "html_url": "https://gitea.example.com/org/app/issues/20",
                }
            raise AssertionError(f"Unexpected path: {path}")

        with patch.object(prov, "_request", side_effect=_fake_req):
            pr_status = prov.get_remote_item_status("org/app", 10)
            self.assertTrue(pr_status.is_pr)
            self.assertEqual(pr_status.state, "open")
            self.assertFalse(pr_status.mergeable)
            self.assertEqual(len(pr_status.checks), 2)
            self.assertEqual(pr_status.checks[0].state, "failure")
            self.assertEqual(
                {(r.reviewer, r.state) for r in pr_status.reviews},
                {("bob", "REQUEST_CHANGES"), ("carol", "APPROVED")},
            )

            issue_status = prov.get_remote_item_status("org/app", 20)
            self.assertFalse(issue_status.is_pr)
            self.assertEqual(issue_status.state, "closed")
            self.assertEqual(issue_status.title, "Closed issue")

    def test_github_pr_status_with_check_runs_and_reviews(self) -> None:
        cfg = ProviderConfig(
            name="gh",
            type="github",
            base_url="https://api.github.com",
            allowed_users=("alice",),
            token_env="DUMMY",
        )
        prov = GitHubProvider(cfg, "tok")

        def _fake_req(method: str, path: str, body: Any = None) -> Any:
            if path == "/repos/org/app/issues/7":
                return {"number": 7, "state": "closed", "pull_request": {"url": "..."}}
            if path == "/repos/org/app/issues/8":
                return {"number": 8, "state": "open", "pull_request": {"url": "..."}}
            if path == "/repos/org/app/issues/9":
                return {
                    "number": 9,
                    "state": "open",
                    "title": "Plain issue",
                    "html_url": "https://github.com/org/app/issues/9",
                }
            if path == "/repos/org/app/pulls/7":
                return {
                    "state": "closed",
                    "merged": True,
                    "title": "Merged PR",
                    "html_url": "https://github.com/org/app/pull/7",
                    "mergeable": None,
                    "draft": False,
                    "head": {"sha": "deadbeef", "ref": "feat/x"},
                }
            if path == "/repos/org/app/pulls/8":
                return {
                    "state": "open",
                    "merged": False,
                    "title": "Open PR",
                    "html_url": "https://github.com/org/app/pull/8",
                    "mergeable": True,
                    "draft": True,
                    "head": {"sha": "111222", "ref": "feat/y"},
                }
            if path == "/repos/org/app/commits/111222/check-runs":
                return {
                    "check_runs": [
                        {
                            "name": "build",
                            "status": "in_progress",
                            "conclusion": None,
                            "html_url": "https://github.com/org/app/runs/1",
                        },
                        {
                            "name": "tests",
                            "status": "completed",
                            "conclusion": "failure",
                            "html_url": "https://github.com/org/app/runs/2",
                        },
                    ]
                }
            if path == "/repos/org/app/commits/111222/status":
                return {"statuses": []}
            if path == "/repos/org/app/pulls/8/reviews":
                return [{"user": {"login": "alice"}, "state": "APPROVED"}]
            raise AssertionError(f"Unexpected path: {path}")

        with patch.object(prov, "_request", side_effect=_fake_req):
            merged = prov.get_remote_item_status("org/app", 7)
            self.assertEqual(merged.state, "merged")
            self.assertEqual(merged.checks, ())

            open_pr = prov.get_remote_item_status("org/app", 8)
            self.assertEqual(open_pr.state, "open")
            self.assertTrue(open_pr.draft)
            by_ctx = {c.context: c.state for c in open_pr.checks}
            self.assertEqual(by_ctx, {"build": "pending", "tests": "failure"})
            blockers = compute_remote_blockers(open_pr)
            self.assertTrue(any("草稿" in b for b in blockers))
            self.assertTrue(any("门禁失败" in b and "tests" in b for b in blockers))
            self.assertTrue(any("CI 运行中" in b and "build" in b for b in blockers))

            plain_issue = prov.get_remote_item_status("org/app", 9)
            self.assertFalse(plain_issue.is_pr)
            self.assertEqual(plain_issue.state, "open")
            self.assertEqual(plain_issue.title, "Plain issue")


class TestBoardServiceAndDashboard(unittest.TestCase):
    def test_board_grouping_blockers_caching_and_dashboard_http(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_config(root)
            store = StateStore(root / "state.db")
            try:
                # 1. Active running job on #10
                store.create_task(
                    TaskRecord(
                        job_id="job-active",
                        repo_key="gitea:org/app",
                        issue_number=10,
                        comment_id="c10",
                        mode="fix",
                        backend="agy",
                        model_id="neon",
                        effort="high",
                        status="running",
                        issue_title="Active fix",
                        last_event="429 rate-limited, cooling down 30s",
                    )
                )
                # 2. Issue #20 succeeded with a cross-repo PR org/lib#5 failing CI
                store.create_task(
                    TaskRecord(
                        job_id="job-issue-linked",
                        repo_key="gitea:org/app",
                        issue_number=20,
                        comment_id="c20",
                        mode="dev",
                        backend="agy",
                        model_id="neon",
                        effort="high",
                        status="succeeded",
                        issue_title="Cross-repo feature",
                        pr_urls=json.dumps(
                            [
                                {
                                    "repo": "org/lib",
                                    "number": 5,
                                    "url": "https://gitea.example.com/org/lib/pulls/5",
                                    "branch": "coding-bot/dev-xref-20",
                                }
                            ]
                        ),
                    )
                )
                # 3. Failed job with patch backup on #30
                store.create_task(
                    TaskRecord(
                        job_id="job-failed",
                        repo_key="gitea:org/app",
                        issue_number=30,
                        comment_id="c30",
                        mode="fix",
                        backend="agy",
                        model_id="neon",
                        effort="high",
                        status="failed",
                        error="CLI exit 1: build error",
                        patch_path="/tmp/job-failed.patch",
                    )
                )
                # 4. Merged PR #40 -> done
                store.create_task(
                    TaskRecord(
                        job_id="job-merged",
                        repo_key="gitea:org/app",
                        issue_number=40,
                        comment_id="c40",
                        mode="review",
                        backend="agy",
                        model_id="neon",
                        effort="high",
                        status="succeeded",
                    )
                )

                fake_prov = _FakeProvider(
                    {
                        ("org/app", 10): RemoteItemStatus(
                            repo_slug="org/app",
                            number=10,
                            is_pr=True,
                            state="open",
                            title="Active fix PR",
                            html_url="https://gitea.example.com/org/app/pulls/10",
                        ),
                        ("org/app", 20): RemoteItemStatus(
                            repo_slug="org/app",
                            number=20,
                            is_pr=False,
                            state="open",
                            title="Cross-repo feature",
                            html_url="https://gitea.example.com/org/app/issues/20",
                        ),
                        ("org/lib", 5): RemoteItemStatus(
                            repo_slug="org/lib",
                            number=5,
                            is_pr=True,
                            state="open",
                            title="Cross-repo lib PR",
                            html_url="https://gitea.example.com/org/lib/pulls/5",
                            mergeable=True,
                            checks=(CheckStatus(context="ci/rust", state="failure", description="cargo test"),),
                            reviews=(ReviewSummary(reviewer="bob", state="REQUEST_CHANGES"),),
                        ),
                        ("org/app", 30): RemoteItemStatus(
                            repo_slug="org/app",
                            number=30,
                            is_pr=False,
                            state="open",
                            title="Broken build",
                            html_url="https://gitea.example.com/org/app/issues/30",
                        ),
                        ("org/app", 40): RemoteItemStatus(
                            repo_slug="org/app",
                            number=40,
                            is_pr=True,
                            state="merged",
                            title="Shipped PR",
                            html_url="https://gitea.example.com/org/app/pulls/40",
                        ),
                    }
                )
                board = BoardService(
                    config=cfg,
                    store=store,
                    providers={"gitea": fake_prov},
                    cache_ttl_sec=60.0,
                )
                snap = board.get_snapshot(days=14)
                self.assertEqual(
                    snap.counts, {"active": 1, "blocked": 1, "failed": 1, "done": 1}
                )
                by_num = {it.issue_number: it for it in snap.items}
                self.assertEqual(by_num[10].bucket, "active")
                self.assertIn("429", by_num[10].blockers[0])
                self.assertEqual(by_num[20].bucket, "blocked")
                self.assertEqual(len(by_num[20].linked_prs), 1)
                self.assertTrue(any("ci/rust" in b for b in by_num[20].blockers))
                self.assertEqual(by_num[30].bucket, "failed")
                self.assertTrue(any("补丁已备份" in b for b in by_num[30].blockers))
                self.assertEqual(by_num[40].bucket, "done")
                self.assertEqual(by_num[40].remote_state, "merged")

                # Cache hit: second call should not re-query provider.
                prev_calls = len(fake_prov.calls)
                board.get_snapshot(days=14, force_refresh=False)
                self.assertEqual(len(fake_prov.calls), prev_calls)
                board.get_snapshot(days=14, force_refresh=True)
                self.assertGreater(len(fake_prov.calls), prev_calls)

                # Text formatting check (days=7 and days=0).
                txt = format_board_text(snap)
                self.assertIn("任务看板（近 14 天）", txt)
                self.assertIn("lib#5[open]", txt)
                snap_all = board.get_snapshot(days=0)
                self.assertIn("全部历史", format_board_text(snap_all))

                # Verify DashboardServer routing, JSON API, log tail, and path-traversal guard.
                logs_dir = root / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                (logs_dir / "job-active.log").write_text("line1\nline2\nline3\n", encoding="utf-8")

                server = DashboardServer(
                    board_service=board, logs_dir=logs_dir, host="127.0.0.1", port=8765
                )
                code, body_bytes, ctype = server.dispatch_request("/")
                self.assertEqual(code, 200)
                self.assertIn("text/html", ctype)
                self.assertIn("任务看板", body_bytes.decode("utf-8"))

                code, body_bytes, ctype = server.dispatch_request("/api/board?days=14")
                self.assertEqual(code, 200)
                self.assertIn("application/json", ctype)
                data = json.loads(body_bytes.decode("utf-8"))
                self.assertEqual(data["counts"]["blocked"], 1)
                self.assertEqual(len(data["items"]), 4)

                code, body_bytes, _ = server.dispatch_request("/api/logs/job-active?lines=2")
                self.assertEqual(code, 200)
                self.assertEqual(body_bytes.decode("utf-8"), "line2\nline3")

                code, _, _ = server.dispatch_request("/api/logs/..%2F..%2Fetc%2Fpasswd")
                self.assertIn(code, (400, 403))

                code, _, _ = server.dispatch_request("/api/unknown")
                self.assertEqual(code, 404)
            finally:
                store.close()


class TestDashboardConfigAndWeixinBoard(unittest.TestCase):
    def test_dashboard_config_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cfg.toml"
            p.write_text(
                """
[general]
triggers = ["@bot"]
reply_marker = "<!-- coding-bot -->"
default_backend = "agy"
default_effort = "high"
work_root = "~/.coding-bot"

[dashboard]
enabled = true
host = "127.0.0.1"
port = 99999

[providers.g]
type = "gitea"
base_url = "https://gitea.example.com"
allowed_users = ["alice"]
token_env = "TOK"

[[repos]]
provider = "g"
slug = "org/app"

[agents.agy]
bin = "agy"
default_model = "neon"
""",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_config(p)

    def test_weixin_board_command(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_config(root)
            fake_prov = _FakeProvider(
                {
                    ("org/app", 77): RemoteItemStatus(
                        repo_slug="org/app",
                        number=77,
                        is_pr=True,
                        state="open",
                        title="Pending review PR",
                        mergeable=True,
                    )
                }
            )
            daemon = CodingBotDaemon(
                cfg,
                provider_factory=lambda _pcfg, _tok: fake_prov,
                token_resolver=lambda _pcfg: "tok",
                start_workers=False,
            )
            try:
                daemon.store.create_task(
                    TaskRecord(
                        job_id="job-77",
                        repo_key="gitea:org/app",
                        issue_number=77,
                        comment_id="c77",
                        mode="fix",
                        backend="agy",
                        model_id="neon",
                        effort="high",
                        status="succeeded",
                    )
                )
                reply = daemon.handle_weixin_message(
                    WeixinMessage(
                        msg_id="m1",
                        from_user_id="u1",
                        text="看板",
                        context_token="ctx",
                        raw={},
                    )
                )
                self.assertIn("TestBot 任务看板", reply)
                self.assertIn("app #77", reply)
                self.assertIn("等待 Review", reply)
                self.assertIn("本地 Web 看板", reply)
            finally:
                daemon.stop()


if __name__ == "__main__":
    unittest.main()
