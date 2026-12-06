"""Fallback session adapter for generic IDEs (Cursor/VS Code) and manual Git pushes."""

from __future__ import annotations

from pathlib import Path

from coding_bot.sessions.adapters.base import DetectionContext, SessionAdapter
from coding_bot.sessions.models import BranchSession, DetectedSession


class GenericSessionAdapter(SessionAdapter):
    """Fallback adapter capturing IDE or manual pushes with human-readable `session_name`."""

    client_id = "manual"
    display_name = "Manual / IDE"
    resumable = False
    priority = 999

    def detect(self, ctx: DetectionContext) -> DetectedSession | None:
        explicit = (ctx.env.get("CODING_BOT_CLIENT") or ctx.default_client).strip().lower()
        if explicit:
            cid = explicit
        else:
            term_prog = (ctx.env.get("TERM_PROGRAM") or "").strip().lower()
            ancestry_low = " ".join(ctx.ancestry).lower()
            if "cursor" in term_prog or "cursor" in ancestry_low:
                cid = "cursor-ide"
            elif "vscode" in term_prog or ctx.env.get("VSCODE_PID"):
                cid = "vscode-ide"
            else:
                cid = "manual"

        explicit_name = (ctx.env.get("CODING_BOT_SESSION_NAME") or "").strip()
        return DetectedSession(
            client_id=cid,
            session_id="",
            session_name=explicit_name or ctx.commit_subject or ctx.branch,
            resumable=False,
            cwd=str(ctx.cwd.resolve()),
        )

    def build_resume_command(
        self,
        session: BranchSession,
        target_cwd: Path,
        *,
        is_isolated_worktree: bool = False,
        shared_across_branches: bool = False,
        initial_prompt: str = "",
    ) -> list[str] | None:
        return None
