"""Claude Code CLI (`claude -p`) headless runner."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from coding_bot.runners.base import AgentRunner, ensure_empty_mcp_config


class ClaudeRunner(AgentRunner):
    """Drives `claude -p --output-format json` with session tracking, resume, and permission modes."""

    supports_resume: bool = True

    def build_env(self) -> dict[str, str] | None:
        env = super().build_env()
        if env is None:
            return None
        api_key = self.resolve_api_key()
        if api_key:
            env["ANTHROPIC_API_KEY"] = api_key
        if self.cfg.base_url:
            env["ANTHROPIC_BASE_URL"] = self.cfg.base_url
        return env

    def build_command(
        self,
        *,
        worktree_path: Path,
        prompt: str,
        mode: str,
        model_id: str,
        effort: str,
        output_file: Path,
        extra_dirs: tuple[Path, ...] = (),
        skip_permissions: bool = False,
        resume_session_id: str = "",
    ) -> tuple[list[str], str | None]:
        mcp_file = ensure_empty_mcp_config(self.work_root)
        cmd = [
            self.cfg.bin,
            "-p",
            "--output-format",
            "json",
            "--model",
            model_id,
            "--effort",
            effort,
            "--strict-mcp-config",
            "--mcp-config",
            str(mcp_file),
            "--disable-slash-commands",
        ]

        extra_set = set(self.cfg.extra_args)
        if resume_session_id:
            cmd.extend(["--resume", resume_session_id])
        elif "--no-session-persistence" not in extra_set and "--session-id" not in extra_set:
            cmd.extend(["--session-id", str(uuid.uuid4())])

        if skip_permissions:
            cmd.append("--dangerously-skip-permissions")
            if self.cfg.max_budget_usd is not None and mode in ("fix", "dev"):
                cmd.extend(["--max-budget-usd", str(self.cfg.max_budget_usd)])
        elif mode in ("ask", "review", "plan"):
            cmd.append("--restricted")
        elif mode == "debug":
            cmd.extend(["--allowedTools", "Read,Glob,Grep,Bash"])
        else:
            cmd.extend(["--permission-mode", "acceptEdits"])
            if self.cfg.max_budget_usd is not None:
                cmd.extend(["--max-budget-usd", str(self.cfg.max_budget_usd)])

        seen_dirs: set[str] = set()
        for d in extra_dirs:
            ds = str(Path(d).expanduser())
            if ds not in seen_dirs:
                seen_dirs.add(ds)
                cmd.extend(["--add-dir", ds])

        if self.cfg.extra_args:
            cmd.extend(self.cfg.extra_args)

        return cmd, prompt

    def extract_session_id(
        self,
        stdout: str,
        stderr: str,
        argv: list[str] | None = None,
    ) -> str:
        raw = stdout.strip()
        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, dict) and data.get("session_id"):
                    return str(data["session_id"]).strip()
            except json.JSONDecodeError:
                pass
        if argv:
            for flag in ("--session-id", "--resume"):
                if flag in argv:
                    idx = argv.index(flag)
                    if idx + 1 < len(argv):
                        return argv[idx + 1]
        return ""

    def extract_usage(self, stdout: str, stderr: str) -> tuple[int, int, int]:
        raw = stdout.strip()
        if not raw:
            return (0, 0, 0)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return (0, 0, 0)
        if isinstance(data, dict) and isinstance(data.get("usage"), dict):
            u = data["usage"]
            in_t = int(u.get("input_tokens") or 0)
            out_t = int(u.get("output_tokens") or 0)
            tot_t = int(u.get("total_tokens") or (in_t + out_t))
            return (in_t, out_t, tot_t)
        return (0, 0, 0)

    def parse_output(self, stdout: str, stderr: str, output_file: Path) -> str:
        raw = stdout.strip()
        if not raw:
            return stderr.strip()
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and "result" in data:
                return str(data["result"] or "").strip()
        except json.JSONDecodeError:
            pass
        return raw

    def check_result_error(self, stdout: str, stderr: str) -> str:
        raw = stdout.strip()
        if not raw:
            return ""
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return ""
        if isinstance(data, dict) and data.get("is_error") is True:
            detail = str(data.get("result") or data.get("error") or "unknown error").strip()
            return f"claude is_error=true: {detail[:500]}"
        return ""
