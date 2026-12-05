"""Forge provider factory."""

from __future__ import annotations

from coding_bot.config import ProviderConfig
from coding_bot.providers.base import ForgeProvider
from coding_bot.providers.gitea import GiteaProvider
from coding_bot.providers.github import GitHubProvider


def create_provider(cfg: ProviderConfig, token: str) -> ForgeProvider:
    """Instantiate a ForgeProvider from ProviderConfig."""
    if cfg.type == "gitea":
        return GiteaProvider(cfg, token)
    if cfg.type == "github":
        return GitHubProvider(cfg, token)
    raise ValueError(f"Unsupported provider type: {cfg.type}")
