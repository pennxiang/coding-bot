"""Abstract base interface for Git forge providers (Gitea, GitHub, etc.)."""

from __future__ import annotations

from abc import ABC, abstractmethod

from coding_bot.models import (
    CheckStatus,
    Comment,
    ForgeNotification,
    IssueOrPR,
    PullReview,
    RemoteItemStatus,
    ReviewInlineComment,
)


class ProviderError(RuntimeError):
    """Raised when an API call to a Git forge fails."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ForgeProvider(ABC):
    """Unified interface for polling comments and interacting with Issues/PRs."""

    @abstractmethod
    def check_auth(self) -> str:
        """Verify credentials and return the authenticated username."""

    @abstractmethod
    def list_recent_comments(
        self, repo_slug: str, since_iso: str, limit: int = 50
    ) -> list[Comment]:
        """Return repository-wide issue/PR comments updated/created since `since_iso`."""

    @abstractmethod
    def get_issue_or_pr(self, repo_slug: str, number: int) -> IssueOrPR:
        """Fetch metadata for an issue or pull request by number."""

    @abstractmethod
    def list_thread_comments(
        self, repo_slug: str, number: int, limit: int = 30
    ) -> list[Comment]:
        """Fetch recent comments in the given issue/PR thread."""

    @abstractmethod
    def post_comment(self, repo_slug: str, number: int, body: str) -> str:
        """Create a comment on an issue/PR and return its string comment ID."""

    @abstractmethod
    def update_comment(
        self,
        repo_slug: str,
        comment_id: str,
        body: str,
        fallback_issue_number: int | None = None,
    ) -> str:
        """Update an existing comment in place, returning the resulting comment ID."""

    @abstractmethod
    def create_draft_pr(
        self, repo_slug: str, title: str, body: str, head: str, base: str
    ) -> tuple[int, str]:
        """Create a draft pull request and return (pr_number, html_url)."""

    @abstractmethod
    def repo_clone_url(self, repo_slug: str) -> str:
        """Return the HTTPS clone URL for a repository."""

    def get_remote_item_status(self, repo_slug: str, number: int) -> RemoteItemStatus:
        """Fetch live Issue/PR state plus CI check & review blockers (best-effort default)."""
        item = self.get_issue_or_pr(repo_slug, number)
        return RemoteItemStatus(
            repo_slug=repo_slug,
            number=item.number,
            is_pr=item.is_pr,
            state=item.state,
            title=item.title,
            html_url=item.html_url,
            head_sha=item.head_sha,
            head_branch=item.head_branch,
        )

    def list_open_prs(self, repo_slug: str, limit: int = 50) -> list[IssueOrPR]:
        """List currently open pull requests in a repository."""
        return []

    def list_pr_reviews(self, repo_slug: str, pr_number: int) -> list[PullReview]:
        """List submitted reviews on a pull request."""
        return []

    def list_review_comments(
        self, repo_slug: str, pr_number: int, review_id: str
    ) -> list[ReviewInlineComment]:
        """List inline code-diff comments belonging to one PR review."""
        return []

    def list_commit_checks(self, repo_slug: str, commit_sha: str) -> list[CheckStatus]:
        """List latest CI check / commit statuses for a commit SHA."""
        return []

    def list_recent_review_comments(
        self, repo_slug: str, since_iso: str, limit: int = 50
    ) -> list[tuple[int, ReviewInlineComment]]:
        """Return repository-wide PR inline review comments updated since `since_iso` as (pr_number, comment)."""
        return []

    def list_notifications(
        self,
        since_iso: str = "",
        *,
        participating: bool = True,
        limit: int = 50,
    ) -> list[ForgeNotification]:
        """Return forge-wide inbox notifications (e.g., GitHub `/notifications`)."""
        return []
