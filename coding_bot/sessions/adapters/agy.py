"""Session adapters for Antigravity CLI (`agy-cli`) and IDE (`agy-ide`)."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from coding_bot.sessions.adapters.base import DetectionContext, SessionAdapter
from coding_bot.sessions.models import BranchSession, DetectedSession

DEFAULT_AGY_BRAIN_DIR = Path("~/.gemini/antigravity-cli/brain")


def _extract_agy_transcript_summary(brain_dir: Path, cwd_str: str, branch: str) -> tuple[bool, str]:
    """Check whether `brain_dir` references `cwd_str`/`branch` and extract first prompt title."""
    transcript = brain_dir / ".system_generated" / "logs" / "transcript.jsonl"
    if not transcript.is_file():
        return False, ""
    matched = False
    first_prompt = ""
    repo_name = Path(cwd_str).name if cwd_str else ""
    try:
        with transcript.open("r", encoding="utf-8", errors="replace") as fp:
            for idx, raw in enumerate(fp):
                if idx > 400 and matched and first_prompt:
                    break
                if not matched:
                    if (
                        (branch and branch in raw)
                        or (cwd_str and cwd_str in raw)
                        or (repo_name and f"/{repo_name}" in raw)
                    ):
                        matched = True
                if not first_prompt and '"USER_INPUT"' in raw:
                    try:
                        obj = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    content = str(obj.get("content") or "")
                    req_m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.DOTALL)
                    text = req_m.group(1) if req_m else content
                    clean = " ".join(text.strip().split())
                    if clean:
                        first_prompt = clean[:60]
    except OSError:
        return False, ""
    return matched, first_prompt


def _lookup_agy_title(conversation_id: str) -> str:
    """Best-effort lookup of conversation TITLE via `agy conversations list`."""
    if not conversation_id:
        return ""
    try:
        proc = subprocess.run(
            ["agy", "conversations", "list", "--limit", "50", "--sort", "age"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    for line in proc.stdout.splitlines():
        if line.startswith(conversation_id):
            parts = re.split(r"\s{2,}", line.strip(), maxsplit=4)
            if len(parts) == 5 and parts[4] and parts[4] != "(untitled)":
                return parts[4].strip()
    return ""


def _find_latest_agy_session(
    cwd: Path,
    branch: str,
    brain_root: Path = DEFAULT_AGY_BRAIN_DIR,
) -> tuple[str, str]:
    root = brain_root.expanduser()
    if not root.is_dir():
        return "", ""

    dirs = [d for d in root.iterdir() if d.is_dir() and len(d.name) >= 16]
    if not dirs:
        return "", ""
    dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)

    cwd_str = str(cwd.resolve())
    fallback_id = ""
    fallback_prompt = ""
    for idx, d in enumerate(dirs[:12]):
        matched, prompt_snip = _extract_agy_transcript_summary(d, cwd_str, branch)
        if idx == 0:
            fallback_id, fallback_prompt = d.name, prompt_snip
        if matched:
            title = _lookup_agy_title(d.name) or prompt_snip
            return d.name, title
    if fallback_id:
        title = _lookup_agy_title(fallback_id) or fallback_prompt
        return fallback_id, title
    return "", ""


def _has_agy_signal(ctx: DetectionContext) -> bool:
    # Only match active runtime markers (not static shell exports like AGY_CLI_DISABLE_AUTO_UPDATE).
    if (
        ctx.env.get("ANTIGRAVITY_AGENT") == "1"
        or ctx.env.get("ANTIGRAVITY_CONVERSATION_ID")
        or ctx.env.get("AGY_CONVERSATION_ID")
    ):
        return True
    joined = " ".join(ctx.ancestry).lower()
    return "antigravity" in joined or re.search(r"(?:^|/|\s)agy(?:\s|$)", joined) is not None


class AgyCliAdapter(SessionAdapter):
    """Detects and resumes Antigravity CLI sessions (`agy --resume <id>`)."""

    client_id = "agy-cli"
    display_name = "Antigravity (CLI)"
    resumable = True
    priority = 20

    def __init__(self, brain_dir: Path = DEFAULT_AGY_BRAIN_DIR) -> None:
        self.brain_dir = brain_dir

    def detect(self, ctx: DetectionContext) -> DetectedSession | None:
        explicit = (ctx.env.get("CODING_BOT_CLIENT") or ctx.default_client).strip().lower()
        if explicit and explicit != self.client_id:
            return None
        if not explicit and not _has_agy_signal(ctx):
            return None

        env_sid = (
            ctx.env.get("AGY_CONVERSATION_ID")
            or ctx.env.get("ANTIGRAVITY_CONVERSATION_ID")
            or ""
        ).strip()
        if env_sid:
            sid = env_sid
            name = _lookup_agy_title(sid)
            if not name:
                app_dir = ctx.env.get("ANTIGRAVITY_APP_DATA_DIR")
                root = (Path(app_dir) / "brain") if app_dir else self.brain_dir.expanduser()
                _, name = _extract_agy_transcript_summary(root / sid, str(ctx.cwd.resolve()), ctx.branch)
        else:
            sid, name = _find_latest_agy_session(ctx.cwd, ctx.branch, self.brain_dir)

        explicit_name = (ctx.env.get("CODING_BOT_SESSION_NAME") or "").strip()
        return DetectedSession(
            client_id=self.client_id,
            session_id=sid,
            session_name=explicit_name or name or ctx.commit_subject or ctx.branch,
            resumable=bool(sid),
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
        if not session.session_id:
            return None
        cmd = ["agy", "--resume", session.session_id]
        if initial_prompt:
            cmd.extend(["-i", initial_prompt])
        return cmd


class AgyIdeAdapter(SessionAdapter):
    """Records Antigravity IDE sessions with readable `session_name`."""

    client_id = "agy-ide"
    display_name = "Antigravity (IDE)"
    resumable = False
    priority = 25

    def detect(self, ctx: DetectionContext) -> DetectedSession | None:
        explicit = (ctx.env.get("CODING_BOT_CLIENT") or ctx.default_client).strip().lower()
        if explicit != self.client_id:
            return None
        explicit_name = (ctx.env.get("CODING_BOT_SESSION_NAME") or "").strip()
        return DetectedSession(
            client_id=self.client_id,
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
