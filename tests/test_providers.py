"""Tests for GiteaProvider and GitHubProvider HTTP behavior."""

from __future__ import annotations

import io
import json
import unittest
import urllib.error
from unittest import mock

from coding_bot.config import ProviderConfig
from coding_bot.providers.gitea import GiteaProvider
from coding_bot.providers.github import GitHubProvider


class _FakeResp:
    def __init__(self, data: object) -> None:
        self._raw = json.dumps(data).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        return None


class ProviderTests(unittest.TestCase):
    def test_gitea_subpath_url_patch_fallback_and_draft_pr(self) -> None:
        cfg = ProviderConfig(
            name="gitea",
            type="gitea",
            base_url="https://git.example.com/gitea",
            allowed_users=("alice",),
            token_env="TOK",
            draft_title_prefix="WIP: ",
        )
        provider = GiteaProvider(cfg, "pat-123")

        captured_urls: list[tuple[str, str]] = []

        def fake_urlopen(req, timeout=20):
            captured_urls.append((req.get_method(), req.full_url))
            if req.get_method() == "GET" and "/issues/comments" in req.full_url:
                return _FakeResp(
                    [
                        {
                            "id": 99,
                            "body": "@coding-bot review",
                            "user": {"login": "alice"},
                            "created_at": "2026-12-03T01:00:00Z",
                            "updated_at": "2026-12-03T01:00:00Z",
                            "pull_request_url": "https://git.example.com/gitea/org/repo/pulls/7",
                        }
                    ]
                )
            if req.get_method() == "PATCH":
                raise urllib.error.HTTPError(
                    req.full_url, 405, "Method Not Allowed", {}, io.BytesIO(b"nope")
                )
            if req.get_method() == "POST" and "/comments" in req.full_url:
                return _FakeResp({"id": 100})
            if req.get_method() == "POST" and "/pulls" in req.full_url:
                body = json.loads(req.data.decode("utf-8"))
                self.assertTrue(body["title"].startswith("WIP: "))
                return _FakeResp({"number": 12, "html_url": "https://git.example.com/gitea/org/repo/pulls/12"})
            raise AssertionError(f"Unexpected request: {req.get_method()} {req.full_url}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            comments = provider.list_recent_comments("org/repo", "2026-12-03T00:00:00Z")
            self.assertEqual(len(comments), 1)
            self.assertEqual(comments[0].issue_number, 7)
            self.assertTrue(
                captured_urls[0][1].startswith("https://git.example.com/gitea/api/v1/repos/org/repo/issues/comments")
            )

            new_id = provider.update_comment("org/repo", "99", "updated", fallback_issue_number=7)
            self.assertEqual(new_id, "100")

            pr_num, pr_url = provider.create_draft_pr("org/repo", "Fix bug", "body", "fix-br", "main")
            self.assertEqual(pr_num, 12)
            self.assertIn("/pulls/12", pr_url)

    def test_github_headers_and_draft_pr(self) -> None:
        cfg = ProviderConfig(
            name="gh",
            type="github",
            base_url="https://api.github.com",
            allowed_users=("alice",),
            token_env="TOK",
        )
        provider = GitHubProvider(cfg, "ghp-secret")

        def fake_urlopen(req, timeout=20):
            self.assertEqual(req.headers.get("Authorization"), "Bearer ghp-secret")
            body = json.loads(req.data.decode("utf-8"))
            self.assertTrue(body["draft"])
            return _FakeResp({"number": 5, "html_url": "https://github.com/org/repo/pull/5"})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            num, url = provider.create_draft_pr("org/repo", "Feat", "body", "feat-br", "main")
            self.assertEqual(num, 5)
            self.assertTrue(url.endswith("/pull/5"))

    def test_gitea_via_tea_api_get_404_fallback_and_post(self) -> None:
        cfg = ProviderConfig(
            name="my_gitea",
            type="gitea",
            base_url="https://git.example.com/gitea",
            allowed_users=("alice",),
            tea_login="my-gitea",
            tea_bin="tea",
            draft_title_prefix="WIP: ",
        )
        provider = GiteaProvider(cfg, "tea-tok")
        calls: list[tuple[list[str], str | None]] = []

        def fake_run(cmd, input=None, capture_output=True, text=True, timeout=20, check=False):
            calls.append((cmd, input))
            endpoint = cmd[-1]
            method = cmd[cmd.index("-X") + 1]
            if endpoint == "/user":
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps({"login": "alice"}),
                    stderr="HTTP/2.0 200 OK\n",
                )
            if endpoint == "/repos/org/repo/pulls/42":
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps({"message": "not found"}),
                    stderr="HTTP/2.0 404 Not Found\n",
                )
            if endpoint == "/repos/org/repo/issues/42":
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "number": 42,
                            "title": "Issue title",
                            "body": "desc",
                            "state": "open",
                            "user": {"login": "alice"},
                            "html_url": "https://git.example.com/gitea/org/repo/issues/42",
                        }
                    ),
                    stderr="HTTP/2.0 200 OK\n",
                )
            if endpoint == "/repos/org/repo":
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "default_branch": "main",
                            "clone_url": "https://git.example.com/gitea/org/repo.git",
                        }
                    ),
                    stderr="HTTP/2.0 200 OK\n",
                )
            if method == "PATCH":
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps({"message": "method not allowed"}),
                    stderr="HTTP/2.0 405 Method Not Allowed\n",
                )
            if method == "POST" and endpoint == "/repos/org/repo/issues/42/comments":
                body = json.loads(input or "{}")
                self.assertEqual(body["body"], "updated")
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps({"id": 777}),
                    stderr="HTTP/2.0 201 Created\n",
                )
            raise AssertionError(f"Unexpected tea api call: {cmd}")

        with mock.patch("subprocess.run", side_effect=fake_run):
            self.assertEqual(provider.check_auth(), "alice")
            issue = provider.get_issue_or_pr("org/repo", 42)
            self.assertFalse(issue.is_pr)
            self.assertEqual(issue.number, 42)
            self.assertEqual(issue.base_branch, "main")

            new_id = provider.update_comment("org/repo", "99", "updated", fallback_issue_number=42)
            self.assertEqual(new_id, "777")
            self.assertEqual(calls[0][0][:4], ["tea", "api", "--login", "my-gitea"])

    def test_gitea_list_recent_comments_paginates_and_sorts_utc(self) -> None:
        cfg = ProviderConfig(
            name="gitea",
            type="gitea",
            base_url="https://git.example.com/gitea",
            allowed_users=("alice",),
            token_env="TOK",
        )
        provider = GiteaProvider(cfg, "pat-123")
        seen_urls: list[str] = []

        def fake_urlopen(req, timeout=20):
            seen_urls.append(req.full_url)
            if "page=2" in req.full_url:
                return _FakeResp(
                    [
                        {
                            "id": 203,
                            "body": "@coding-bot 分析",
                            "user": {"login": "alice"},
                            "created_at": "2026-12-04T17:27:54+08:00",
                            "updated_at": "2026-12-04T17:27:54+08:00",
                            "issue_url": "https://git.example.com/gitea/org/repo/issues/10",
                        }
                    ]
                )
            return _FakeResp(
                [
                    {
                        "id": 201,
                        "body": "earlier utc",
                        "user": {"login": "other"},
                        "created_at": "2026-12-04T09:30:00Z",
                        "updated_at": "2026-12-04T09:30:00Z",
                        "issue_url": "https://git.example.com/gitea/org/repo/issues/10",
                    },
                    {
                        "id": 202,
                        "body": "older cst",
                        "user": {"login": "other"},
                        "created_at": "2026-12-04T17:00:00+08:00",
                        "updated_at": "2026-12-04T17:00:00+08:00",
                        "issue_url": "https://git.example.com/gitea/org/repo/issues/10",
                    },
                ]
            )

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            comments = provider.list_recent_comments("org/repo", "2026-12-04T08:00:00Z", limit=2)

        self.assertEqual(len(seen_urls), 2)
        self.assertEqual([c.id for c in comments], ["202", "203", "201"])

    def test_gitea_open_prs_reviews_inline_comments_and_commit_checks(self) -> None:
        cfg = ProviderConfig(
            name="gitea",
            type="gitea",
            base_url="https://git.example.com/gitea",
            allowed_users=("alice",),
            token_env="TOK",
        )
        provider = GiteaProvider(cfg, "secret-token")

        def fake_urlopen(req, timeout=20):
            url = req.full_url
            if "/pulls?state=open" in url:
                return _FakeResp(
                    [
                        {
                            "number": 42,
                            "title": "Add inbox watcher",
                            "body": "desc",
                            "state": "open",
                            "html_url": "https://git.example.com/gitea/org/repo/pulls/42",
                            "user": {"login": "alice"},
                            "assignees": [{"login": "alice"}],
                            "requested_reviewers": [{"login": "bob"}],
                            "head": {"ref": "feat/inbox", "sha": "abc123"},
                            "base": {"ref": "main", "sha": "def456"},
                            "updated_at": "2026-12-05T00:00:00Z",
                        }
                    ]
                )
            if url.endswith("/pulls/42/reviews"):
                return _FakeResp(
                    [
                        {
                            "id": 901,
                            "user": {"username": "bob"},
                            "state": "REQUEST_CHANGES",
                            "body": "Please fix edge case",
                            "submitted_at": "2026-12-05T01:00:00Z",
                            "commit_id": "abc123",
                            "dismissed": False,
                            "comments_count": 1,
                            "html_url": "https://git.example.com/gitea/org/repo/pulls/42#review-901",
                        }
                    ]
                )
            if url.endswith("/pulls/42/reviews/901/comments"):
                return _FakeResp(
                    [
                        {
                            "id": 5001,
                            "path": "coding_bot/inbox.py",
                            "new_line_num": 88,
                            "body": "Guard empty sha",
                            "user": {"username": "bob"},
                            "html_url": "https://git.example.com/gitea/org/repo/pulls/42#comment-5001",
                        }
                    ]
                )
            if url.endswith("/commits/abc123/status"):
                return _FakeResp(
                    {
                        "state": "failure",
                        "statuses": [
                            {
                                "context": "jenkins/unit",
                                "status": "failure",
                                "description": "2 tests failed",
                                "target_url": "https://ci.example.com/job/1",
                            },
                            {
                                "context": "jenkins/unit",
                                "status": "pending",
                                "description": "older status",
                            },
                        ],
                    }
                )
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            prs = provider.list_open_prs("org/repo")
            reviews = provider.list_pr_reviews("org/repo", 42)
            inline = provider.list_review_comments("org/repo", 42, "901")
            checks = provider.list_commit_checks("org/repo", "abc123")

        self.assertEqual(len(prs), 1)
        self.assertEqual(prs[0].assignees, ("alice",))
        self.assertEqual(prs[0].requested_reviewers, ("bob",))
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0].state, "REQUEST_CHANGES")
        self.assertEqual(reviews[0].comments_count, 1)
        self.assertEqual(len(inline), 1)
        self.assertEqual(inline[0].path, "coding_bot/inbox.py")
        self.assertEqual(inline[0].line, 88)
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0].context, "jenkins/unit")
        self.assertEqual(checks[0].state, "failure")

    def test_github_open_prs_review_comments_notifications_and_check_runs(self) -> None:
        cfg = ProviderConfig(
            name="gh",
            type="github",
            base_url="https://api.github.com",
            allowed_users=("alice",),
            gh_auth=True,
        )
        provider = GitHubProvider(cfg, "gho-tok")

        def fake_urlopen(req, timeout=20):
            url = req.full_url
            if "/pulls?state=open" in url:
                return _FakeResp(
                    [
                        {
                            "number": 12,
                            "title": "Add GitHub inbox support",
                            "body": "",
                            "state": "open",
                            "html_url": "https://github.com/org/repo/pull/12",
                            "user": {"login": "alice"},
                            "assignees": [{"login": "alice"}],
                            "requested_reviewers": [{"login": "bob"}],
                            "head": {"ref": "feat/gh", "sha": "sha123"},
                            "base": {"ref": "main", "sha": "base456"},
                            "updated_at": "2026-12-05T03:00:00Z",
                        }
                    ]
                )
            if "/pulls/comments?since=" in url:
                return _FakeResp(
                    [
                        {
                            "id": 701,
                            "pull_request_url": "https://api.github.com/repos/org/repo/pulls/12",
                            "pull_request_review_id": 88,
                            "path": "coding_bot/inbox.py",
                            "line": 42,
                            "body": "Good catch, let's guard empty lists",
                            "user": {"login": "bob"},
                            "html_url": "https://github.com/org/repo/pull/12#discussion_r701",
                            "created_at": "2026-12-05T03:05:00Z",
                        }
                    ]
                )
            if "/notifications?" in url:
                return _FakeResp(
                    [
                        {
                            "id": "n-1",
                            "reason": "mention",
                            "unread": True,
                            "updated_at": "2026-12-05T03:10:00Z",
                            "repository": {
                                "full_name": "other-org/oss-lib",
                                "html_url": "https://github.com/other-org/oss-lib",
                            },
                            "subject": {
                                "type": "PullRequest",
                                "title": "Fix memory leak",
                                "url": "https://api.github.com/repos/other-org/oss-lib/pulls/99",
                            },
                        }
                    ]
                )
            if "/commits/sha123/check-runs" in url:
                return _FakeResp(
                    {
                        "check_runs": [
                            {
                                "name": "pytest",
                                "status": "completed",
                                "conclusion": "failure",
                                "output": {"title": "2 tests failed"},
                                "html_url": "https://github.com/org/repo/runs/1",
                            },
                            {
                                "name": "old-job",
                                "status": "completed",
                                "conclusion": "cancelled",
                                "html_url": "https://github.com/org/repo/runs/2",
                            },
                        ]
                    }
                )
            if "/commits/sha123/status" in url:
                return _FakeResp({"statuses": []})
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            prs = provider.list_open_prs("org/repo")
            rcs = provider.list_recent_review_comments("org/repo", "2026-12-05T00:00:00Z")
            notifs = provider.list_notifications("2026-12-05T00:00:00Z")
            checks = provider.list_commit_checks("org/repo", "sha123")

        self.assertEqual(len(prs), 1)
        self.assertEqual(prs[0].requested_reviewers, ("bob",))
        self.assertEqual(len(rcs), 1)
        self.assertEqual(rcs[0][0], 12)
        self.assertEqual(rcs[0][1].review_id, "88")
        self.assertEqual(len(notifs), 1)
        self.assertEqual(notifs[0].html_url, "https://github.com/other-org/oss-lib/pull/99")
        self.assertEqual(notifs[0].subject_number, 99)
        by_ctx = {c.context: c for c in checks}
        self.assertEqual(by_ctx["pytest"].state, "failure")
        self.assertEqual(by_ctx["pytest"].description, "2 tests failed")
        self.assertEqual(by_ctx["old-job"].state, "cancelled")


if __name__ == "__main__":
    unittest.main()
