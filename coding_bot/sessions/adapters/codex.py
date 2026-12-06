"""Session adapter for OpenAI Codex CLI (`codex-cli`)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from coding_bot.sessions.adapters.base import DetectionContext, SessionAdapter
from coding_bot.sessions.models import BranchSession, DetectedSession

DEFAULT_CODEX_SESSIONS_DIR = Path("~/.codex/sessions")


def _extract_codex_rollout_meta(rollout_path: Path) -> tuple[str, str, str, str]:
    """Return `(session_id, cwd, branch, session_name)` from a Codex rollout JSONL."""
    sid = ""
    cwd = ""
    branch = ""
    first_prompt = ""
    try:
        with rollout_path.open("r", encoding="utf-8", errors="replace") as fp:
            for idx, raw in enumerate(fp):
                if idx > 80 and sid and first_prompt:
                    break
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                rec_type = obj.get("type")
                payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
                if rec_type == "session_meta" or (idx == 0 and "id" in payload):
                    sid = str(payload.get("id") or sid).strip()
                    cwd = str(payload.get("cwd") or cwd).strip()
                    git_info = payload.get("git")
                    if isinstance(git_info, dict):
                        branch = str(git_info.get("branch") or branch).strip()
                elif not first_prompt:
                    role = payload.get("role") or obj.get("role")
                    if role == "user":
                        content = payload.get("content")
                        if isinstance(content, str) and content.strip():
                            first_prompt = " ".join(content.strip().split())[:60]
                        elif isinstance(content, list):
                            for item in content:
                                if isinstance(item, dict) and isinstance(item.get("text"), str):
                                    txt = " ".join(item["text"].strip().split())
                                    if txt:
                                        first_prompt = txt[:60]
                                        break
    except OSError:
        return "", "", "", ""

    if not sid:
        m = re.search(r"([0-9a-f]{8}-[0-9a-f-]{27})$", rollout_path.stem)
        if m:
            sid = m.group(1)
    return sid, cwd, branch, first_prompt


def _find_latest_codex_session(
    cwd: Path,
    branch: str,
    sessions_dir: Path = DEFAULT_CODEX_SESSIONS_DIR,
) -> tuple[str, str]:
    root = sessions_dir.expanduser()
    if not root.is_dir():
        return "", ""
    rollouts = [p for p in root.rglob("rollout-*.jsonl") if p.is_file()]
    if not rollouts:
        return "", ""
    rollouts.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    target_cwd = str(cwd.resolve())
    cwd_fallback: tuple[str, str] = ("", "")
    for rf in rollouts[:25]:
        sid, r_cwd, r_branch, name = _extract_codex_rollout_meta(rf)
        if not sid:
            continue
        cwd_match = bool(r_cwd and Path(r_cwd).resolve() == Path(target_cwd))
        if cwd_match and branch and r_branch == branch:
            return sid, name
        if cwd_match and not cwd_fallback[0]:
            cwd_fallback = (sid, name)
    return cwd_fallback


def _has_codex_signal(ctx: DetectionContext) -> bool:
    # Only match active runtime markers (not static exports like CODEX_HOME).
    if (
        ctx.env.get("CODEX_THREAD_ID")
        or ctx.env.get("CODEX_SESSION")
        or ctx.env.get("CODEX_SANDBOX")
        or ctx.env.get("CODEX_CI")
    ):
        return True
    joined = " ".join(ctx.ancestry).lower()
    return re.search(r"(?:^|/|\s)codex(?:\s|$)", joined) is not None


class CodexCliAdapter(SessionAdapter):
    """Detects and resumes OpenAI Codex CLI sessions (`codex resume <id>`)."""

    client_id = "codex-cli"
    display_name = "Codex (CLI)"
    resumable = True
    priority = 30

    def __init__(self, sessions_dir: Path = DEFAULT_CODEX_SESSIONS_DIR) -> None:
        self.sessions_dir = sessions_dir

    def detect(self, ctx: DetectionContext) -> DetectedSession | None:
        explicit = (ctx.env.get("CODING_BOT_CLIENT") or ctx.default_client).strip().lower()
        if explicit and explicit != self.client_id:
            return None
        if not explicit and not _has_codex_signal(ctx):
            return None

        sid, name = _find_latest_codex_session(ctx.cwd, ctx.branch, self.sessions_dir)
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
        cmd = ["codex", "resume", session.session_id]
        if initial_prompt:
            cmd.append(initial_prompt)
        return cmd
