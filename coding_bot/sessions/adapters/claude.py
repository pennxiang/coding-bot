"""Session adapters for Claude Code CLI (`claude-cli`) and Claude IDE extension (`claude-ide`)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from pathlib import Path

from coding_bot.sessions.adapters.base import DetectionContext, SessionAdapter
from coding_bot.sessions.models import BranchSession, DetectedSession

DEFAULT_CLAUDE_PROJECTS_DIR = Path("~/.claude/projects")


def encode_claude_project_dir(cwd: Path) -> str:
    """Encode an absolute working directory into Claude Code's project folder name."""
    resolved = str(cwd.resolve())
    return re.sub(r"[^A-Za-z0-9]", "-", resolved)


def _extract_claude_jsonl_meta(jsonl_path: Path) -> tuple[str, str, set[str]]:
    """Return `(session_id, session_name, seen_branches)` from a Claude session JSONL."""
    session_id = jsonl_path.stem
    custom_title = ""
    ai_title = ""
    first_prompt = ""
    branches: set[str] = set()

    try:
        with jsonl_path.open("r", encoding="utf-8", errors="replace") as fp:
            for line_idx, raw_line in enumerate(fp):
                if line_idx > 2000 and ai_title and branches:
                    break
                line = raw_line.strip()
                if not line:
                    continue
                if (
                    '"gitBranch"' not in line
                    and '"custom-title"' not in line
                    and '"ai-title"' not in line
                    and '"type":"user"' not in line
                    and '"type": "user"' not in line
                ):
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                br = obj.get("gitBranch")
                if isinstance(br, str) and br.strip():
                    branches.add(br.strip())
                rec_type = obj.get("type")
                if rec_type == "custom-title":
                    title = str(obj.get("customTitle") or obj.get("title") or "").strip()
                    if title:
                        custom_title = title
                elif rec_type == "ai-title":
                    title = str(obj.get("aiTitle") or obj.get("title") or "").strip()
                    if title:
                        ai_title = title
                elif rec_type == "user" and not first_prompt:
                    msg = obj.get("message")
                    content = msg.get("content") if isinstance(msg, dict) else obj.get("content")
                    if isinstance(content, str) and content.strip():
                        first_prompt = " ".join(content.strip().split())[:60]
                    elif isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and isinstance(block.get("text"), str):
                                txt = " ".join(block["text"].strip().split())
                                if txt:
                                    first_prompt = txt[:60]
                                    break
    except OSError:
        return session_id, "", branches

    name = custom_title or ai_title or first_prompt
    return session_id, name, branches


def _git_common_repo_root(cwd: Path) -> Path | None:
    """When `cwd` is a git worktree, resolve the parent main repository directory."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = proc.stdout.strip()
    if not raw:
        return None
    common_dir = Path(raw)
    if not common_dir.is_absolute():
        common_dir = (cwd / common_dir).resolve()
    else:
        common_dir = common_dir.resolve()
    if common_dir.name == ".git":
        return common_dir.parent
    return common_dir


def _find_latest_claude_session(
    cwd: Path,
    branch: str,
    projects_dir: Path = DEFAULT_CLAUDE_PROJECTS_DIR,
) -> tuple[str, str]:
    """Locate the most recent Claude session matching `cwd`, its parent worktree root, or `branch`."""
    root = projects_dir.expanduser()
    if not root.is_dir():
        return "", ""

    candidate_roots: list[Path] = [cwd, cwd.resolve()]
    main_root = _git_common_repo_root(cwd)
    if main_root is not None:
        candidate_roots.append(main_root)
    if cwd.resolve().parent != cwd.resolve():
        candidate_roots.append(cwd.resolve().parent)

    candidate_dirs: list[Path] = []
    for base in candidate_roots:
        encoded = encode_claude_project_dir(base)
        cand = root / encoded
        if cand.is_dir() and cand not in candidate_dirs:
            candidate_dirs.append(cand)

    jsonl_files: list[Path] = []
    for d in candidate_dirs:
        jsonl_files.extend(p for p in d.glob("*.jsonl") if p.is_file())

    if jsonl_files:
        jsonl_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        fallback: tuple[str, str] = ("", "")
        for idx, jf in enumerate(jsonl_files[:12]):
            sid, title, branches = _extract_claude_jsonl_meta(jf)
            if idx == 0:
                fallback = (sid, title)
            if branch and branch in branches:
                return sid, title
        return fallback

    # Sibling-worktree fallback: scan recently active JSONLs across all Claude projects (last 15m).
    now = time.time()
    recent_all: list[tuple[float, Path]] = []
    for p in root.glob("*/*.jsonl"):
        if not p.is_file():
            continue
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        if (now - mt) <= 900.0:
            recent_all.append((mt, p))
    recent_all.sort(key=lambda item: item[0], reverse=True)
    for _, jf in recent_all[:10]:
        sid, title, branches = _extract_claude_jsonl_meta(jf)
        if branch and branch in branches:
            return sid, title
    return "", ""


def _is_ide_context(ctx: DetectionContext) -> bool:
    term_prog = (ctx.env.get("TERM_PROGRAM") or "").strip().lower()
    if term_prog in ("vscode", "cursor", "windsurf", "zed", "jetbrains"):
        return True
    if ctx.env.get("VSCODE_IPC_HOOK_CLI") or ctx.env.get("VSCODE_PID"):
        return True
    joined = " ".join(ctx.ancestry).lower()
    return any(tok in joined for tok in ("code helper", "cursor", "visual studio code"))


def _has_claude_signal(ctx: DetectionContext) -> bool:
    # Only match active runtime markers (not static ~/.zshrc config vars like CLAUDE_CODE_*).
    if ctx.env.get("CLAUDECODE") == "1" or ctx.env.get("CLAUDE_CODE_ENTRYPOINT"):
        return True
    joined = " ".join(ctx.ancestry).lower()
    return re.search(r"(?:^|/|\s)claude(?:\s|$)", joined) is not None


class ClaudeCliAdapter(SessionAdapter):
    """Detects and resumes Claude Code CLI sessions (`claude --resume`)."""

    client_id = "claude-cli"
    display_name = "Claude Code (CLI)"
    resumable = True
    priority = 10

    def __init__(self, projects_dir: Path = DEFAULT_CLAUDE_PROJECTS_DIR) -> None:
        self.projects_dir = projects_dir

    def detect(self, ctx: DetectionContext) -> DetectedSession | None:
        explicit = (ctx.env.get("CODING_BOT_CLIENT") or ctx.default_client).strip().lower()
        if explicit and explicit != self.client_id:
            return None
        if not explicit:
            if not _has_claude_signal(ctx) or _is_ide_context(ctx):
                return None

        sid, name = _find_latest_claude_session(ctx.cwd, ctx.branch, self.projects_dir)
        explicit_name = (ctx.env.get("CODING_BOT_SESSION_NAME") or "").strip()
        return DetectedSession(
            client_id=self.client_id,
            session_id=sid,
            session_name=explicit_name or name or ctx.commit_subject or ctx.branch,
            resumable=bool(sid),
            cwd=str(ctx.cwd.resolve()),
        )

    def prepare_worktree(
        self,
        session: BranchSession,
        target_cwd: Path,
        *,
        is_isolated_worktree: bool,
        shared_across_branches: bool,
    ) -> list[str]:
        if not session.session_id or not is_isolated_worktree:
            return []
        root = self.projects_dir.expanduser()
        if not root.is_dir():
            return []

        src_file: Path | None = None
        if session.cwd:
            src_dir = root / encode_claude_project_dir(Path(session.cwd))
            cand = src_dir / f"{session.session_id}.jsonl"
            if cand.is_file():
                src_file = cand
        if src_file is None:
            for found in root.rglob(f"{session.session_id}.jsonl"):
                if found.is_file():
                    src_file = found
                    break
        if src_file is None:
            return [f"Claude session JSONL {session.session_id}.jsonl not found for worktree copy."]

        dst_dir = root / encode_claude_project_dir(target_cwd)
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst_file = dst_dir / f"{session.session_id}.jsonl"
        if dst_file.resolve() != src_file.resolve():
            shutil.copy2(src_file, dst_file)
            return [
                f"Projected Claude session {session.session_id[:8]} into isolated worktree project dir (will fork)."
            ]
        return []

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
        cmd = ["claude", "--resume", session.session_id]
        if is_isolated_worktree or shared_across_branches:
            cmd.append("--fork-session")
        if initial_prompt:
            cmd.append(initial_prompt)
        return cmd


class ClaudeIdeAdapter(SessionAdapter):
    """Detects Claude Code IDE extension sessions and records readable `session_name`."""

    client_id = "claude-ide"
    display_name = "Claude Code (IDE)"
    resumable = False
    priority = 15

    def __init__(self, projects_dir: Path = DEFAULT_CLAUDE_PROJECTS_DIR) -> None:
        self.projects_dir = projects_dir

    def detect(self, ctx: DetectionContext) -> DetectedSession | None:
        explicit = (ctx.env.get("CODING_BOT_CLIENT") or ctx.default_client).strip().lower()
        if explicit and explicit != self.client_id:
            return None
        if not explicit:
            if not (_has_claude_signal(ctx) and _is_ide_context(ctx)):
                return None

        sid, name = _find_latest_claude_session(ctx.cwd, ctx.branch, self.projects_dir)
        explicit_name = (ctx.env.get("CODING_BOT_SESSION_NAME") or "").strip()
        return DetectedSession(
            client_id=self.client_id,
            session_id=sid,
            session_name=explicit_name or name or ctx.commit_subject or ctx.branch,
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
        # IDE extensions share Claude JSONL; allow explicit fallback to Claude CLI if session_id exists.
        if session.session_id:
            cmd = ["claude", "--resume", session.session_id]
            if is_isolated_worktree or shared_across_branches:
                cmd.append("--fork-session")
            if initial_prompt:
                cmd.append(initial_prompt)
            return cmd
        return None
