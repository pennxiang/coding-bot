"""Comprehensive tests for high-signal Gitea/GitHub InboxWatcher and daemon/WeChat integration."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from coding_bot.config import InboxConfig, ProviderConfig, RepoConfig, WeixinConfig
from coding_bot.daemon import CodingBotDaemon
from coding_bot.inbox import InboxWatcher, format_inbox_history_text
from coding_bot.models import (
    CheckStatus,
    Comment,
    ForgeEvent,
    ForgeNotification,
    IssueOrPR,
    PullReview,
    ReviewInlineComment,
    TaskRecord,
)
from coding_bot.notifier import Notifier, ProgressSnapshot, format_forge_event_text
from coding_bot.providers.base import ForgeProvider
from coding_bot.store import StateStore
from coding_bot.weixin import WeixinMessage
from tests.helpers import make_test_config
from tests.test_daemon import FakeGitMgr, FakeRunner


class _RecordingNotifier(Notifier):
    def __init__(self) -> None:
        self.events: list[ForgeEvent] = []

    def on_job_started(self, snap: ProgressSnapshot) -> None:
        return None

    def on_job_progress(self, snap: ProgressSnapshot) -> None:
        return None

    def on_job_finished(self, snap: ProgressSnapshot, **kwargs) -> None:
        return None

    def on_quota_warning(self, message: str) -> None:
        return None

    def on_forge_event(self, event: ForgeEvent) -> None:
        self.events.append(event)


class _FakeInboxProvider(ForgeProvider):
    def __init__(self) -> None:
        self.comments: list[Comment] = []
        self.items: dict[int, IssueOrPR] = {}
        self.open_prs: list[IssueOrPR] = []
        self.reviews: dict[int, list[PullReview]] = {}
        self.review_comments: dict[tuple[int, str], list[ReviewInlineComment]] = {}
        self.recent_review_comments: list[tuple[int, ReviewInlineComment]] = []
        self.notifications: list[ForgeNotification] = []
        self.checks: dict[str, list[CheckStatus]] = {}
        self.posted: list[tuple[int, str]] = []

    def check_auth(self) -> str:
        return "alice"

    def list_recent_comments(self, repo_slug: str, since_iso: str, limit: int = 50) -> list[Comment]:
        return list(self.comments)

    def get_issue_or_pr(self, repo_slug: str, number: int) -> IssueOrPR:
        return self.items[number]

    def list_thread_comments(self, repo_slug: str, number: int, limit: int = 30) -> list[Comment]:
        return []

    def post_comment(self, repo_slug: str, number: int, body: str) -> str:
        self.posted.append((number, body))
        return f"reply-{len(self.posted)}"

    def update_comment(self, repo_slug: str, comment_id: str, body: str, fallback_issue_number=None) -> str:
        return comment_id

    def create_draft_pr(self, repo_slug: str, title: str, body: str, head: str, base: str) -> tuple[int, str]:
        return 999, "https://git.example.com/pulls/999"

    def repo_clone_url(self, repo_slug: str) -> str:
        return f"https://git.example.com/{repo_slug}.git"

    def list_open_prs(self, repo_slug: str, limit: int = 50) -> list[IssueOrPR]:
        return list(self.open_prs)

    def list_pr_reviews(self, repo_slug: str, pr_number: int) -> list[PullReview]:
        return list(self.reviews.get(pr_number, []))

    def list_review_comments(self, repo_slug: str, pr_number: int, review_id: str) -> list[ReviewInlineComment]:
        return list(self.review_comments.get((pr_number, review_id), []))

    def list_commit_checks(self, repo_slug: str, commit_sha: str) -> list[CheckStatus]:
        return list(self.checks.get(commit_sha, []))

    def list_recent_review_comments(
        self, repo_slug: str, since_iso: str, limit: int = 50
    ) -> list[tuple[int, ReviewInlineComment]]:
        return list(self.recent_review_comments)

    def list_notifications(
        self, since_iso: str = "", *, participating: bool = True, limit: int = 50
    ) -> list[ForgeNotification]:
        return list(self.notifications)


class InboxWatcherTests(unittest.TestCase):
    def _make_cfg(self, tmp_path: Path, **inbox_overrides):
        base = make_test_config(tmp_path)
        inbox = InboxConfig(enabled=True, **inbox_overrides)
        return replace(base, inbox=inbox)

    def test_comment_filtering_mentions_and_ci_bot_comments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = self._make_cfg(
                tmp_path,
                ignore_authors=("noisy-bot",),
                ignore_body_patterns=(r"^/ci\b",),
            )
            store = StateStore(tmp_path / "state.db")
            provider = _FakeInboxProvider()
            provider.items[10] = IssueOrPR(
                number=10,
                title="My feature PR",
                body="",
                author="alice",
                is_pr=True,
                state="open",
                html_url="https://git.example.com/acme/demo-repo/pulls/10",
            )
            provider.items[20] = IssueOrPR(
                number=20,
                title="Someone else's PR",
                body="",
                author="bob",
                is_pr=True,
                state="open",
                html_url="https://git.example.com/acme/demo-repo/pulls/20",
            )
            notifier = _RecordingNotifier()
            watcher = InboxWatcher(
                config=cfg,
                store=store,
                providers={"gitea": provider},
                notifier=notifier,
            )
            repo_cfg = cfg.repos[0]
            provider_cfg = cfg.providers["gitea"]

            try:
                # 1. Self comment -> ignored
                watcher.handle_comment(
                    repo_cfg, provider_cfg, provider,
                    Comment("1", "alice", "self note", "2026-12-05T01:00:00Z", "", 10),
                )
                # 2. Bot reply -> ignored
                watcher.handle_comment(
                    repo_cfg, provider_cfg, provider,
                    Comment("2", "bob", "<!-- coding-bot -->\nresult", "2026-12-05T01:01:00Z", "", 10),
                )
                # 3. Ignored author -> ignored
                watcher.handle_comment(
                    repo_cfg, provider_cfg, provider,
                    Comment("3", "noisy-bot", "coverage 80%", "2026-12-05T01:02:00Z", "", 10),
                )
                # 4. Ignored body pattern -> ignored
                watcher.handle_comment(
                    repo_cfg, provider_cfg, provider,
                    Comment("4", "bob", "/ci build", "2026-12-05T01:03:00Z", "", 10),
                )
                # 5. Unrelated PR without @mention -> ignored
                watcher.handle_comment(
                    repo_cfg, provider_cfg, provider,
                    Comment("5", "charlie", "looks good", "2026-12-05T01:04:00Z", "", 20),
                )
                # 6. Unrelated PR WITH @alice mention -> notified as mention
                watcher.handle_comment(
                    repo_cfg, provider_cfg, provider,
                    Comment(
                        "6", "charlie", "Hi @alice, can you confirm this?",
                        "2026-12-05T01:05:00Z", "", 20,
                        html_url="https://git.example.com/acme/demo-repo/pulls/20#issuecomment-6",
                    ),
                )
                # 7. Comment on my PR -> notified as comment (and duplicate call is deduped)
                c7 = Comment("7", "bob", "> old quote\n请补充超时单元测试", "2026-12-05T01:06:00Z", "", 10)
                watcher.handle_comment(repo_cfg, provider_cfg, provider, c7)
                watcher.handle_comment(repo_cfg, provider_cfg, provider, c7)

                # 8. Jenkins pending comment -> silenced
                watcher.handle_comment(
                    repo_cfg, provider_cfg, provider,
                    Comment("8", "jenkins", "Build #42 started and is now running...", "2026-12-05T01:07:00Z", "", 10),
                )
                # 9. Jenkins failure comment -> ci_failed
                watcher.handle_comment(
                    repo_cfg, provider_cfg, provider,
                    Comment("9", "jenkins", "Build #42 FAILED: 2 unit tests failed", "2026-12-05T01:08:00Z", "", 10),
                )
                # 10. Jenkins success comment -> ci_passed
                watcher.handle_comment(
                    repo_cfg, provider_cfg, provider,
                    Comment("10", "jenkins", "Build #43 SUCCESS: all checks passed", "2026-12-05T01:09:00Z", "", 10),
                )

                self.assertEqual(
                    [e.event_type for e in notifier.events],
                    ["mention", "comment", "ci_failed", "ci_passed"],
                )
                self.assertEqual(notifier.events[0].issue_number, 20)
                self.assertNotIn("old quote", notifier.events[1].summary)
                self.assertIn("请补充超时单元测试", notifier.events[1].summary)
                self.assertIn("demo-repo #10 debug", notifier.events[2].action_hint)
            finally:
                store.close()

    def test_pr_review_aggregation_and_cold_start_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = self._make_cfg(tmp_path, max_inline_comments=2)
            store = StateStore(tmp_path / "state.db")
            provider = _FakeInboxProvider()
            my_pr = IssueOrPR(
                number=42,
                title="feat: concurrency guard",
                body="",
                author="alice",
                is_pr=True,
                state="open",
                html_url="https://git.example.com/acme/demo-repo/pulls/42",
                head_sha="sha-aaa",
            )
            review_req_pr = IssueOrPR(
                number=55,
                title="fix: parser edge case",
                body="",
                author="bob",
                is_pr=True,
                state="open",
                html_url="https://git.example.com/acme/demo-repo/pulls/55",
                requested_reviewers=("alice",),
                head_sha="sha-bbb",
            )
            provider.open_prs = [my_pr]
            provider.reviews[42] = [
                PullReview(id="r-old", author="bob", state="COMMENT", body="old review"),
            ]
            notifier = _RecordingNotifier()
            watcher = InboxWatcher(
                config=cfg,
                store=store,
                providers={"gitea": provider},
                notifier=notifier,
            )
            try:
                # First poll establishes cold-start baseline -> 0 notifications
                self.assertEqual(watcher.poll_once(), 0)
                self.assertEqual(len(notifier.events), 0)

                # Now add: a new REQUEST_CHANGES review with 3 inline comments,
                # an empty COMMENT review (ignored), a PENDING draft (ignored),
                # a self review (ignored), and a new PR requesting Alice's review.
                provider.open_prs = [my_pr, review_req_pr]
                provider.reviews[42].extend(
                    [
                        PullReview(id="r-pending", author="bob", state="PENDING", body="draft"),
                        PullReview(id="r-self", author="alice", state="COMMENT", body="self reply"),
                        PullReview(id="r-empty", author="bob", state="COMMENT", body="", comments_count=0),
                        PullReview(
                            id="r-new",
                            author="bob",
                            state="REQUEST_CHANGES",
                            body="有几处边界问题需要修改",
                            comments_count=3,
                            html_url="https://git.example.com/acme/demo-repo/pulls/42#pullrequestreview-r-new",
                        ),
                    ]
                )
                provider.review_comments[(42, "r-new")] = [
                    ReviewInlineComment("ic1", "pkg/lock.py", 12, "异常路径未释放锁", "bob"),
                    ReviewInlineComment("ic2", "pkg/worker.py", 88, "增加重试上限", "bob"),
                    ReviewInlineComment("ic3", "pkg/worker.py", 95, "补充日志字段", "bob"),
                ]

                emitted = watcher.poll_once()
                self.assertEqual(emitted, 2)
                by_type = {e.event_type: e for e in notifier.events}
                self.assertIn("review_changes", by_type)
                self.assertIn("review_requested", by_type)

                rc = by_type["review_changes"]
                text = format_forge_event_text(rc)
                self.assertIn("🔴 [Review 要求修改] demo-repo #42", text)
                self.assertIn("lock.py:12", text)
                self.assertIn("worker.py:88", text)
                self.assertNotIn("worker.py:95", text)
                self.assertIn("其余 1 条行内意见", text)
                self.assertIn("demo-repo #42 fix 根据 review 意见修改", text)

                # Subsequent poll emits nothing new
                self.assertEqual(watcher.poll_once(), 0)
            finally:
                store.close()

    def test_ci_status_state_machine_failure_recovery_and_debounced_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            now = [1000.0]
            cfg = self._make_cfg(tmp_path, ci_pass_settle_sec=30)
            store = StateStore(tmp_path / "state.db")
            provider = _FakeInboxProvider()
            pr = IssueOrPR(
                number=77,
                title="chore: upgrade deps",
                body="",
                author="alice",
                is_pr=True,
                state="open",
                html_url="https://git.example.com/acme/demo-repo/pulls/77",
                head_sha="sha-111111111111",
            )
            provider.open_prs = [pr]
            provider.checks["sha-111111111111"] = [
                CheckStatus("build", "pending"),
                CheckStatus("test", "pending"),
            ]
            notifier = _RecordingNotifier()
            watcher = InboxWatcher(
                config=cfg,
                store=store,
                providers={"gitea": provider},
                notifier=notifier,
                clock=lambda: now[0],
            )
            try:
                # Baseline with pending checks -> 0 alerts
                self.assertEqual(watcher.poll_once(), 0)

                # Still pending -> 0 alerts
                now[0] += 20
                self.assertEqual(watcher.poll_once(), 0)

                # One check fails -> immediate ci_failed alert
                now[0] += 20
                provider.checks["sha-111111111111"] = [
                    CheckStatus("build", "success"),
                    CheckStatus("test", "failure", description="3 failed", target_url="https://ci/job/9"),
                ]
                self.assertEqual(watcher.poll_once(), 1)
                self.assertEqual(notifier.events[-1].event_type, "ci_failed")
                rendered = format_forge_event_text(notifier.events[-1])
                self.assertIn("test (3 failed)", rendered)
                self.assertIn("https://ci/job/9", rendered)

                # Repeating same failure -> deduped (0 alerts)
                now[0] += 20
                self.assertEqual(watcher.poll_once(), 0)

                # Re-run: test goes pending -> then fails again -> re-alerts!
                now[0] += 20
                provider.checks["sha-111111111111"] = [
                    CheckStatus("build", "success"),
                    CheckStatus("test", "pending"),
                ]
                self.assertEqual(watcher.poll_once(), 0)

                now[0] += 20
                provider.checks["sha-111111111111"] = [
                    CheckStatus("build", "success"),
                    CheckStatus("test", "failure", description="still broken"),
                ]
                self.assertEqual(watcher.poll_once(), 1)
                self.assertEqual(notifier.events[-1].event_type, "ci_failed")

                # New commit push -> all checks pass -> debounced for 30s
                pr2 = replace(pr, head_sha="sha-222222222222")
                provider.open_prs = [pr2]
                provider.checks["sha-222222222222"] = [
                    CheckStatus("build", "success"),
                    CheckStatus("test", "success"),
                ]
                now[0] += 20
                self.assertEqual(watcher.poll_once(), 0)  # settle timer started

                now[0] += 15  # only 15s elapsed (< 30s)
                self.assertEqual(watcher.poll_once(), 0)

                now[0] += 20  # 35s elapsed (>= 30s) -> fires 1 ci_passed summary
                self.assertEqual(watcher.poll_once(), 1)
                self.assertEqual(notifier.events[-1].event_type, "ci_passed")
                self.assertIn("2/2", notifier.events[-1].summary)

                # Subsequent polls do not repeat ci_passed
                now[0] += 40
                self.assertEqual(watcher.poll_once(), 0)
            finally:
                store.close()

    def test_daemon_poll_repo_and_weixin_inbox_history_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = replace(
                make_test_config(tmp_path),
                inbox=InboxConfig(enabled=True, ci_pass_settle_sec=0),
                weixin=WeixinConfig(enabled=False, chat_enabled=False),
            )
            provider = _FakeInboxProvider()
            provider.items[88] = IssueOrPR(
                number=88,
                title="Bot touched PR",
                body="",
                author="other_dev",
                is_pr=True,
                state="open",
                html_url="https://git.example.com/acme/demo-repo/pulls/88",
            )
            provider.comments = [
                Comment(
                    id="c-100",
                    author="reviewer1",
                    body="这里建议加个参数校验",
                    created_at="2026-12-05T02:00:00Z",
                    updated_at="2026-12-05T02:00:00Z",
                    issue_number=88,
                    html_url="https://git.example.com/acme/demo-repo/pulls/88#issuecomment-100",
                )
            ]
            notifier = _RecordingNotifier()
            runner_calls: list[tuple[str, str]] = []
            daemon = CodingBotDaemon(
                cfg,
                git_mgr=FakeGitMgr(tmp_path),
                provider_factory=lambda _c, _t: provider,
                runner_factory=lambda name, _c, _wr: FakeRunner(name, runner_calls),
                token_resolver=lambda _c: "tok",
                notifier=notifier,
                start_workers=False,
            )
            try:
                # Seed cursor + a prior bot task on #88 so include_bot_touched matches
                daemon.store.set_cursor(cfg.repos[0].repo_key, "2026-12-05T01:00:00Z")
                daemon.store.create_task(
                    TaskRecord(
                        job_id="job-prev",
                        repo_key=cfg.repos[0].repo_key,
                        issue_number=88,
                        comment_id="c-0",
                        mode="dev",
                        backend="agy",
                        model_id="gemini-4-neon",
                        effort="high",
                        status="succeeded",
                    )
                )

                enqueued = daemon.poll_once()
                self.assertEqual(enqueued, 0)  # non-allowed user never triggers AI job
                self.assertEqual(len(runner_calls), 0)
                self.assertEqual(len(notifier.events), 1)
                self.assertEqual(notifier.events[0].event_type, "comment")
                self.assertEqual(notifier.events[0].author, "reviewer1")

                # WeChat `消息` command lists the recorded alert
                reply = daemon.handle_weixin_message(
                    WeixinMessage("m-inbox", "owner@im.wechat", "消息", "ctx-1", {})
                )
                self.assertIn("近期精选消息", reply)
                self.assertIn("demo-repo #88", reply)
                self.assertIn("参数校验", reply)

                # Helper handles empty history gracefully
                self.assertIn("暂无近期高优先级动态", format_inbox_history_text([]))
            finally:
                daemon.stop()

    def test_github_standalone_review_replies_actions_bot_and_global_notifications(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            base = make_test_config(tmp_path)
            gh_prov_cfg = ProviderConfig(
                name="github",
                type="github",
                base_url="https://api.github.com",
                allowed_users=("alice",),
                gh_auth=True,
            )
            gh_repo_cfg = RepoConfig(provider="github", slug="acme/gh-repo")
            cfg = replace(
                base,
                providers={"github": gh_prov_cfg},
                repos=(gh_repo_cfg,),
                inbox=InboxConfig(
                    enabled=True,
                    ci_pass_settle_sec=0,
                    github_global_notifications=True,
                    github_notification_reasons=("mention", "review_requested"),
                ),
            )
            store = StateStore(tmp_path / "state.db")
            provider = _FakeInboxProvider()
            my_pr = IssueOrPR(
                number=15,
                title="GitHub PR",
                body="",
                author="alice",
                is_pr=True,
                state="open",
                html_url="https://github.com/acme/gh-repo/pull/15",
                head_sha="sha-gh-1",
            )
            provider.open_prs = [my_pr]
            provider.items[15] = my_pr
            provider.checks["sha-gh-1"] = [
                CheckStatus("lint", "cancelled"),
                CheckStatus("unit", "success"),
            ]
            notifier = _RecordingNotifier()
            watcher = InboxWatcher(
                config=cfg,
                store=store,
                providers={"github": provider},
                notifier=notifier,
            )
            try:
                # 1. Baseline poll -> 0 alerts
                self.assertEqual(watcher.poll_once(), 0)

                # 2. github-actions[bot] comment failure -> ci_failed
                watcher.handle_comment(
                    gh_repo_cfg,
                    gh_prov_cfg,
                    provider,
                    Comment(
                        "ga-1",
                        "github-actions[bot]",
                        "Workflow failed on step pytest",
                        "2026-12-05T04:00:00Z",
                        "",
                        15,
                    ),
                )

                # 3. Standalone inline review reply + already-bundled review reply (deduped)
                provider.reviews[15] = [
                    PullReview(id="rv-10", author="bob", state="COMMENT", body="summary", comments_count=1)
                ]
                provider.review_comments[(15, "rv-10")] = [
                    ReviewInlineComment("rc-bundled", "a.py", 10, "fix typo", "bob", review_id="rv-10")
                ]
                provider.recent_review_comments = [
                    (
                        15,
                        ReviewInlineComment(
                            "rc-bundled", "a.py", 10, "fix typo", "bob",
                            review_id="rv-10", created_at="2026-12-05T04:01:00Z",
                        ),
                    ),
                    (
                        15,
                        ReviewInlineComment(
                            "rc-standalone", "b.py", 22, "Follow-up inline reply", "bob",
                            review_id="rv-other", created_at="2026-12-05T04:02:00Z",
                        ),
                    ),
                ]

                # 4. Global /notifications: watched-repo mention skipped (avoid double push),
                #    external OSS repo mention pushed, low-signal 'subscribed' ignored.
                provider.notifications = [
                    ForgeNotification(
                        id="n-watched",
                        reason="mention",
                        repo_slug="acme/gh-repo",
                        subject_type="PullRequest",
                        subject_number=15,
                        subject_title="GitHub PR",
                        html_url="https://github.com/acme/gh-repo/pull/15",
                        updated_at="2026-12-05T04:03:00Z",
                    ),
                    ForgeNotification(
                        id="n-ext",
                        reason="mention",
                        repo_slug="oss/external-lib",
                        subject_type="Issue",
                        subject_number=303,
                        subject_title="Question for @alice",
                        html_url="https://github.com/oss/external-lib/issues/303",
                        updated_at="2026-12-05T04:04:00Z",
                    ),
                    ForgeNotification(
                        id="n-noise",
                        reason="subscribed",
                        repo_slug="oss/external-lib",
                        subject_type="Issue",
                        subject_number=304,
                        subject_title="Noisy thread",
                        html_url="https://github.com/oss/external-lib/issues/304",
                        updated_at="2026-12-05T04:05:00Z",
                    ),
                ]

                emitted = watcher.poll_once()
                # Expect: rv-10 (1) + rc-standalone (1) + n-ext (1) = 3 (rc-bundled deduped, n-watched skipped, n-noise filtered)
                self.assertEqual(emitted, 3)
                types = [e.event_type for e in notifier.events]
                self.assertEqual(types, ["ci_failed", "review_comment", "review_comment", "mention"])
                self.assertEqual(notifier.events[-1].repo_slug, "oss/external-lib")
                self.assertEqual(notifier.events[-1].issue_number, 303)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
