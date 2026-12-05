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
