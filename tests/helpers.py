"""Shared test fixtures for coding-bot."""

from __future__ import annotations

from pathlib import Path

from coding_bot.config import (
    AgentConfig,
    AppConfig,
    GeneralConfig,
    ProviderConfig,
    RepoConfig,
)


def make_test_config(work_root: Path) -> AppConfig:
    return AppConfig(
        general=GeneralConfig(
            triggers=("@coding-bot", "@assistant"),
            reply_marker="<!-- coding-bot -->",
            poll_interval_sec=15,
            default_backend="agy",
            default_effort="high",
            default_timeout_sec=300,
            work_root=work_root,
            bot_name="Coding Bot",
            branch_prefix="coding-bot",
            confidence_threshold=80,
        ),
        providers={
            "gitea": ProviderConfig(
                name="gitea",
                type="gitea",
                base_url="https://git.example.com/gitea",
                allowed_users=("alice",),
                token_env="CODING_BOT_TEST_TOKEN",
            )
        },
        repos=(
            RepoConfig(
                provider="gitea",
                slug="acme/demo-repo",
                protected_branches=("main", "master", "release/*"),
                allow_push_others_pr=False,
            ),
        ),
        agents={
            "agy": AgentConfig(
                name="agy",
                bin="agy",
                default_model="neon",
                model_aliases={"neon": "gemini-4-neon", "neno": "gemini-4-neon"},
            ),
            "claude": AgentConfig(
                name="claude",
                bin="claude",
                default_model="sonnet",
                model_aliases={"sonnet": "sonnet", "opus": "opus"},
                max_budget_usd=5.0,
            ),
            "codex": AgentConfig(
                name="codex",
                bin="codex",
                default_model="gpt5",
                model_aliases={"gpt5": "gpt-5"},
            ),
        },
    )
