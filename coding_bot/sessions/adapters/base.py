"""Abstract adapter contract for CLI/IDE session detection and resume command construction."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from coding_bot.sessions.models import BranchSession, DetectedSession


@dataclass(frozen=True)
class DetectionContext:
    """Normalized local environment passed to SessionAdapter.detect() during `pre-push`."""

    cwd: Path
    branch: str
    env: Mapping[str, str]
    ancestry: tuple[str, ...] = ()
    commit_subject: str = ""
    default_client: str = ""


class SessionAdapter(ABC):
    """Plugin interface decoupling tool-specific session detection & resume from core logic."""

    client_id: str = ""
    display_name: str = ""
    resumable: bool = False
    priority: int = 100  # Lower runs earlier during auto-detection

    @abstractmethod
    def detect(self, ctx: DetectionContext) -> DetectedSession | None:
        """Inspect process ancestry, environment, and local metadata to identify an active session."""

    def prepare_worktree(
        self,
        session: BranchSession,
        target_cwd: Path,
        *,
        is_isolated_worktree: bool,
        shared_across_branches: bool,
    ) -> list[str]:
        """Optional hook executed right before resuming inside `target_cwd`.

        Returns a list of human-readable notes (e.g. session projection notices).
        """
        return []

    @abstractmethod
    def build_resume_command(
        self,
        session: BranchSession,
        target_cwd: Path,
        *,
        is_isolated_worktree: bool = False,
        shared_across_branches: bool = False,
        initial_prompt: str = "",
    ) -> list[str] | None:
        """Build argv to interactively resume `session` inside `target_cwd`, or None if non-CLI."""
