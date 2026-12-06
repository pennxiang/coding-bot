"""Core data models shared across providers, runners, parser, notifier, and daemon."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Comment:
    """A comment on an issue or pull request."""

    id: str
    author: str
    body: str
    created_at: str
    updated_at: str
    issue_number: int
    html_url: str = ""
    is_pr_hint: bool = False


@dataclass(frozen=True)
class IssueOrPR:
    """Normalized metadata for a Gitea/GitHub issue or pull request."""

    number: int
    title: str
    body: str
    author: str
    is_pr: bool
    state: str
    html_url: str = ""
    head_branch: str = ""
    head_sha: str = ""
    base_branch: str = ""
    base_sha: str = ""
    head_clone_url: str = ""
    base_clone_url: str = ""
    assignees: tuple[str, ...] = ()
    requested_reviewers: tuple[str, ...] = ()
    draft: bool = False
    updated_at: str = ""


@dataclass(frozen=True)
class ParsedCommand:
    """Structured command parsed from a trigger comment."""

    trigger: str
    backend: str
    model_alias: str
    model_id: str
    effort: str
    mode: str
    deep: bool = False
    lenses: tuple[str, ...] = ()
    instruction: str = ""
    is_control: bool = False
    skip_permissions: bool | None = None
    resume_job_id: str = ""


@dataclass(frozen=True)
class ReviewFinding:
    """Single review finding returned by an AI review pass."""

    severity: str
    category: str
    file: str
    lines: str
    confidence: int
    title: str
    problem: str
    impact: str
    suggestion: str
    security: bool = False


@dataclass(frozen=True)
class AgentResult:
    """Result returned by a CLI runner execution."""

    success: bool
    text: str
    structured_json: dict[str, Any] | None
    exit_code: int
    elapsed_sec: float
    raw_log_path: str
    error_message: str = ""
    backend: str = ""
    model_id: str = ""
    effort: str = ""
    session_id: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    stalled: bool = False
    error_category: str = ""
    retry_after_sec: float | None = None


@dataclass(frozen=True)
class RepoContext:
    """Repository conventions and PR templates loaded from the worktree."""

    rule_files: dict[str, str] = field(default_factory=dict)
    pr_templates: dict[str, str] = field(default_factory=dict)
    index_template_path: str | None = None


@dataclass(frozen=True)
class TaskRecord:
    """Persisted task execution state."""

    job_id: str
    repo_key: str
    issue_number: int
    comment_id: str
    mode: str
    backend: str
    model_id: str
    effort: str
    status: str
    reply_comment_id: str | None = None
    error: str | None = None
    created_at: str = ""
    updated_at: str = ""
    session_id: str | None = None
    cleaned_at: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    patch_path: str | None = None
    issue_title: str | None = None
    issue_url: str | None = None
    branch: str | None = None
    pr_urls: str | None = None
    last_event: str | None = None


@dataclass(frozen=True)
class CheckStatus:
    """One CI / merge-gate check status on a PR head commit."""

    context: str
    state: str  # success | failure | error | pending
    description: str = ""
    target_url: str = ""


@dataclass(frozen=True)
class ReviewSummary:
    """Latest review decision by a single reviewer on a PR."""

    reviewer: str
    state: str  # APPROVED | REQUEST_CHANGES | COMMENTED


@dataclass(frozen=True)
class ReviewInlineComment:
    """One inline code-diff comment attached to a PR review."""

    id: str
    path: str
    line: int | None
    body: str
    author: str = ""
    html_url: str = ""
    review_id: str = ""
    created_at: str = ""


@dataclass(frozen=True)
class ForgeNotification:
    """Normalized forge-wide notification (e.g. GitHub /notifications)."""

    id: str
    reason: str
    repo_slug: str
    subject_type: str  # PullRequest | Issue | Discussion | Release | ...
    subject_number: int
    subject_title: str
    html_url: str = ""
    updated_at: str = ""
    unread: bool = True


@dataclass(frozen=True)
class PullReview:
    """One submitted PR review (approval, request changes, or comment review)."""

    id: str
    author: str
    state: str  # APPROVED | REQUEST_CHANGES | COMMENT | PENDING | REQUEST_REVIEW
    body: str = ""
    submitted_at: str = ""
    commit_id: str = ""
    dismissed: bool = False
    comments_count: int | None = None
    html_url: str = ""
    inline_comments: tuple[ReviewInlineComment, ...] = ()


@dataclass(frozen=True)
class ForgeEvent:
    """High-signal normalized Gitea/GitHub event ready for out-of-band push."""

    event_type: str  # comment | mention | review_approved | review_changes | review_comment | review_requested | ci_failed | ci_passed
    repo_key: str
    repo_slug: str
    issue_number: int
    is_pr: bool
    item_title: str
    author: str
    summary: str
    details: tuple[str, ...] = ()
    html_url: str = ""
    action_hint: str = ""
    dedupe_key: str = ""
    created_at: str = ""


@dataclass(frozen=True)
class RemoteItemStatus:
    """Live forge state for an Issue or Pull Request (including CI & review blockers)."""

    repo_slug: str
    number: int
    is_pr: bool
    state: str  # open | closed | merged | unknown
    title: str = ""
    html_url: str = ""
    head_sha: str = ""
    head_branch: str = ""
    mergeable: bool | None = None
    draft: bool = False
    checks: tuple[CheckStatus, ...] = ()
    reviews: tuple[ReviewSummary, ...] = ()
    error: str = ""
