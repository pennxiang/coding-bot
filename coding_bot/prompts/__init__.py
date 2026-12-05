"""Prompt assembly from modular templates, optional user overrides, and workspace context."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from coding_bot.models import Comment, IssueOrPR, ParsedCommand, RepoContext

_PROMPTS_DIR = Path(__file__).resolve().parent

DEEP_LENS_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("correctness-silent", ("correctness", "silent-failure")),
    ("security", ("security",)),
    ("performance-quality", ("performance", "quality")),
    ("tests", ("tests",)),
)


def load_prompt(rel_path: str, prompts_dir: Path | None = None) -> str:
    """Load a prompt markdown file, preferring `prompts_dir` override if present."""
    if prompts_dir is not None:
        override = Path(prompts_dir).expanduser() / rel_path
        if override.is_file():
            return override.read_text(encoding="utf-8").strip()
    return (_PROMPTS_DIR / rel_path).read_text(encoding="utf-8").strip()


def _format_thread(comments: list[Comment], max_comments: int = 20, max_chars: int = 20_000) -> str:
    if not comments:
        return "(no prior comments)"
    recent = comments[-max_comments:]
    parts: list[str] = []
    total = 0
    for c in recent:
        entry = f"### Comment #{c.id} by @{c.author} ({c.created_at})\n{c.body.strip()}\n"
        if total + len(entry) > max_chars:
            parts.append("... [older comments truncated]")
            break
        parts.append(entry)
        total += len(entry)
    return "\n".join(parts)


def _format_repo_context(ctx: RepoContext, include_pr_templates: bool) -> str:
    sections: list[str] = []
    if ctx.rule_files:
        sections.append("## Repository Rules & Guidelines")
        for path, content in ctx.rule_files.items():
            sections.append(f"### `{path}`\n{content}")
    if include_pr_templates and ctx.pr_templates:
        sections.append("## Repository PR Templates")
        for path, content in ctx.pr_templates.items():
            sections.append(f"### `{path}`\n{content}")
    return "\n\n".join(sections)


def _format_target_header(issue: IssueOrPR, thread: list[Comment], diff_text: str) -> str:
    kind = "Pull Request" if issue.is_pr else "Issue"
    branch_line = (
        f"Branches: `{issue.head_branch}` ({issue.head_sha[:12]}) -> `{issue.base_branch}` ({issue.base_sha[:12]})"
        if issue.is_pr
        else f"Base Branch: `{issue.base_branch}`"
    )
    parts = [
        f"## Target {kind} #{issue.number}: {issue.title}",
        f"Author: @{issue.author} | State: {issue.state} | {branch_line}",
        f"### Description\n{issue.body.strip() or '(empty)'}",
        f"### Recent Thread Comments\n{_format_thread(thread)}",
    ]
    if diff_text:
        parts.append(f"### Pull Request Diff\n```diff\n{diff_text}\n```")
    return "\n\n".join(parts)


def build_review_prompt(
    *,
    cmd: ParsedCommand,
    issue: IssueOrPR,
    thread: list[Comment],
    diff_text: str,
    repo_ctx: RepoContext,
    lenses: tuple[str, ...] | None = None,
    prompts_dir: Path | None = None,
    workspace_section: str = "",
) -> str:
    """Build a single-pass or lens-specific review prompt."""
    active_lenses = lenses or cmd.lenses
    parts = [
        load_prompt("base/system.md", prompts_dir),
        load_prompt("base/comment-template.md", prompts_dir),
        "# Review Mode Instructions (Read-Only)",
        "Inspect the diff and relevant workspace files. Only report tool-verified, high-confidence findings.",
    ]
    for lens in active_lenses:
        parts.append(load_prompt(f"review/{lens}.md", prompts_dir))

    if workspace_section:
        parts.append(workspace_section)

    ctx_block = _format_repo_context(repo_ctx, include_pr_templates=False)
    if ctx_block:
        parts.append(ctx_block)
    parts.append(_format_target_header(issue, thread, diff_text))

    if cmd.instruction:
        parts.append(f"## Additional Reviewer Focus from User\n{cmd.instruction}")

    return "\n\n---\n\n".join(parts)


def build_verifier_prompt(
    *,
    cmd: ParsedCommand,
    issue: IssueOrPR,
    diff_text: str,
    repo_ctx: RepoContext,
    candidate_payloads: list[dict[str, Any]],
    prompts_dir: Path | None = None,
    workspace_section: str = "",
) -> str:
    """Build the Stage-2 Verifier reflection prompt for deep reviews."""
    parts = [
        load_prompt("base/system.md", prompts_dir),
        load_prompt("review-verifier.md", prompts_dir),
        load_prompt("base/comment-template.md", prompts_dir),
    ]
    if workspace_section:
        parts.append(workspace_section)
    ctx_block = _format_repo_context(repo_ctx, include_pr_templates=False)
    if ctx_block:
        parts.append(ctx_block)
    parts.append(
        f"## PR #{issue.number}: {issue.title}\n"
        f"Branches: `{issue.head_branch}` -> `{issue.base_branch}`"
    )
    if diff_text:
        parts.append(f"### Pull Request Diff\n```diff\n{diff_text}\n```")
    parts.append(
        "## Candidate Findings from Specialist Lenses\n```json\n"
        + json.dumps(candidate_payloads, ensure_ascii=False, indent=2)
        + "\n```"
    )
    if cmd.instruction:
        parts.append(f"## User Focus\n{cmd.instruction}")
    return "\n\n---\n\n".join(parts)


def build_mode_prompt(
    *,
    cmd: ParsedCommand,
    issue: IssueOrPR,
    thread: list[Comment],
    diff_text: str,
    repo_ctx: RepoContext,
    prompts_dir: Path | None = None,
    workspace_section: str = "",
) -> str:
    """Build prompt for ask, debug, plan, fix, or dev modes."""
    include_templates = cmd.mode in ("fix", "dev")
    parts = [
        load_prompt("base/system.md", prompts_dir),
        load_prompt(f"modes/{cmd.mode}.md", prompts_dir),
    ]
    if workspace_section:
        parts.append(workspace_section)
    ctx_block = _format_repo_context(repo_ctx, include_pr_templates=include_templates)
    if ctx_block:
        parts.append(ctx_block)
    parts.append(_format_target_header(issue, thread, diff_text))
    parts.append(
        f"## User Instruction (`{cmd.mode}`)\n"
        f"{cmd.instruction or '(No extra text provided; act on the Issue/PR context above.)'}"
    )
    return "\n\n---\n\n".join(parts)
