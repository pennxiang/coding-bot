"""OpenAI Codex CLI (`codex exec`) headless runner."""

from __future__ import annotations

import json
from pathlib import Path

from coding_bot.runners.base import AgentRunner


class CodexRunner(AgentRunner):
    """Drives `codex exec` with native sandbox, --add-dir, and reasoning effort override."""

    def build_env(self) -> dict[str, str] | None:
        env = super().build_env()
        if env is None:
            return None
        api_key = self.resolve_api_key()
        if api_key:
            env["OPENAI_API_KEY"] = api_key
        if self.cfg.base_url:
            env["OPENAI_BASE_URL"] = self.cfg.base_url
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
        cmd = [
            self.cfg.bin,
            "exec",
            "-m",
            model_id,
            "-c",
            f'model_reasoning_effort="{effort}"',
            "-C",
            str(worktree_path),
            "--ephemeral",
            "--json",
            "-o",
            str(output_file),
        ]

        if skip_permissions:
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        elif mode in ("fix", "dev"):
            cmd.extend(["-s", "workspace-write", "--approve-for-me"])
        else:
            cmd.extend(["-s", "read-only"])

        seen_dirs: set[str] = set()
        for d in extra_dirs:
            ds = str(Path(d).expanduser())
            if ds not in seen_dirs:
                seen_dirs.add(ds)
                cmd.extend(["--add-dir", ds])

        if self.cfg.extra_args:
            cmd.extend(self.cfg.extra_args)

        # Read prompt from stdin to avoid ARG_MAX limits.
        cmd.append("-")
        return cmd, prompt

    def parse_output(self, stdout: str, stderr: str, output_file: Path) -> str:
        if output_file.is_file():
            content = output_file.read_text(encoding="utf-8", errors="replace").strip()
            if content:
                return content

        last_msg = ""
        for line in stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    text = str(item.get("text") or "").strip()
                    if text:
                        last_msg = text
                elif isinstance(event.get("message"), str):
                    last_msg = event["message"].strip()
        return last_msg or stdout.strip()
