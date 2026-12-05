"""Tests for built-in expert prompts, prompts_dir overrides, and workspace catalog injection."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from coding_bot.models import IssueOrPR, ParsedCommand, RepoContext
from coding_bot.prompts import build_mode_prompt, build_review_prompt, load_prompt

EXPECTED_PROMPT_FILES = (
    "base/system.md",
    "base/comment-template.md",
    "review-verifier.md",
    "review/correctness.md",
    "review/silent-failure.md",
    "review/security.md",
    "review/performance.md",
    "review/tests.md",
    "review/quality.md",
    "modes/ask.md",
    "modes/debug.md",
    "modes/plan.md",
    "modes/fix.md",
    "modes/dev.md",
)


class PromptTests(unittest.TestCase):
    def test_all_builtin_prompts_load_with_expert_guardrails(self) -> None:
        for rel in EXPECTED_PROMPT_FILES:
            text = load_prompt(rel)
            self.assertGreater(len(text.splitlines()), 10, f"Prompt too thin: {rel}")

        template = load_prompt("base/comment-template.md")
        self.assertIn("90-100", template)
        self.assertIn("40", template)

        quality = load_prompt("review/quality.md")
        self.assertIn("Simplicity First", quality)
        self.assertIn("Surgical Changes", quality)

    def test_prompts_dir_override_and_workspace_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            override_dir = Path(tmp) / "custom_prompts"
            (override_dir / "review").mkdir(parents=True)
            (override_dir / "review" / "quality.md").write_text(
                "CUSTOM QUALITY OVERRIDE", encoding="utf-8"
            )

            self.assertEqual(
                load_prompt("review/quality.md", prompts_dir=override_dir),
                "CUSTOM QUALITY OVERRIDE",
            )
            # Non-overridden files fall back to built-in prompts.
            self.assertIn("Operating Principles", load_prompt("base/system.md", prompts_dir=override_dir))

            cmd = ParsedCommand(
                trigger="@bot",
                backend="agy",
                model_alias="neon",
                model_id="gemini-4-neon",
                effort="high",
                mode="review",
                lenses=("quality",),
            )
            issue = IssueOrPR(
                number=1,
                title="Test",
                body="desc",
                author="u",
                is_pr=True,
                state="open",
                head_branch="feat",
                base_branch="main",
            )
            prompt = build_review_prompt(
                cmd=cmd,
                issue=issue,
                thread=[],
                diff_text="diff",
                repo_ctx=RepoContext(),
                prompts_dir=override_dir,
                workspace_section="## Workspace Sibling Repositories\n- `sibling-app`",
            )
            self.assertIn("CUSTOM QUALITY OVERRIDE", prompt)
            self.assertIn("sibling-app", prompt)

            ask_cmd = ParsedCommand(
                trigger="@bot",
                backend="agy",
                model_alias="neon",
                model_id="gemini-4-neon",
                effort="medium",
                mode="ask",
                instruction="Check cross repo",
            )
            ask_prompt = build_mode_prompt(
                cmd=ask_cmd,
                issue=issue,
                thread=[],
                diff_text="",
                repo_ctx=RepoContext(),
                workspace_section="## Workspace Sibling Repositories\n- `sibling-app`",
            )
            self.assertIn("sibling-app", ask_prompt)


if __name__ == "__main__":
    unittest.main()
