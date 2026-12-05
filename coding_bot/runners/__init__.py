"""Agent runner factory."""

from __future__ import annotations

from pathlib import Path

from coding_bot.config import AgentConfig
from coding_bot.runners.agy import AgyRunner
from coding_bot.runners.base import AgentRunner
from coding_bot.runners.claude import ClaudeRunner
from coding_bot.runners.codex import CodexRunner


def create_runner(name: str, cfg: AgentConfig, work_root: Path) -> AgentRunner:
    """Instantiate an AgentRunner for `agy`, `claude`, or `codex`."""
    key = name.lower()
    if key == "agy":
        return AgyRunner(cfg, work_root)
    if key == "claude":
        return ClaudeRunner(cfg, work_root)
    if key == "codex":
        return CodexRunner(cfg, work_root)
    raise ValueError(f"Unsupported agent backend: {name}")
