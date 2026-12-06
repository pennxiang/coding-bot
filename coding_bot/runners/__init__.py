"""Extensible agent runner factory supporting CLI backends, HTTP API runners, and custom harnesses."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from coding_bot.config import AgentConfig, register_agent_type
from coding_bot.runners.agy import AgyRunner
from coding_bot.runners.api import AnthropicAPIRunner, OpenAIAPIRunner
from coding_bot.runners.base import AgentRunner
from coding_bot.runners.claude import ClaudeRunner
from coding_bot.runners.codex import CodexRunner

RunnerFactory = Callable[[AgentConfig, Path], AgentRunner]

_RUNNER_REGISTRY: dict[str, RunnerFactory] = {
    "agy": AgyRunner,
    "claude": ClaudeRunner,
    "codex": CodexRunner,
    "openai_api": OpenAIAPIRunner,
    "anthropic_api": AnthropicAPIRunner,
}


def register_runner_type(
    type_name: str,
    factory: RunnerFactory,
    *,
    is_api: bool = False,
) -> None:
    """Register a custom AgentRunner implementation (e.g., an internal company harness)."""
    key = type_name.strip().lower()
    if not key:
        raise ValueError("type_name must be non-empty")
    _RUNNER_REGISTRY[key] = factory
    register_agent_type(key, is_api=is_api)


def create_runner(name: str, cfg: AgentConfig, work_root: Path) -> AgentRunner:
    """Instantiate an AgentRunner from `cfg.effective_type` (or fallback `name`)."""
    key = (cfg.effective_type or name).strip().lower()
    factory = _RUNNER_REGISTRY.get(key)
    if factory is None:
        raise ValueError(f"Unsupported agent backend type: {key} (agent '{name}')")
    return factory(cfg, work_root)
