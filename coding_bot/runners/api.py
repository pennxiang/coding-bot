"""Zero-dependency HTTP API agent runners (OpenAI-compatible & Anthropic Messages) with sandboxed tool loop."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from abc import abstractmethod
from pathlib import Path
from typing import Any, Callable

from coding_bot.config import AgentConfig, ConfigError
from coding_bot.models import AgentResult
from coding_bot.platform_utils import is_windows, popen_group_kwargs
from coding_bot.runners.base import AgentRunner, _try_parse_json_dict, classify_cli_error

_SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache"})
_MAX_READ_BYTES = 32_768
_MAX_CMD_OUTPUT_CHARS = 16_000
_MAX_GREP_MATCHES = 80
_MAX_LIST_ENTRIES = 200


class _WorkspaceToolkit:
    """Sandboxed file/search/command tools scoped strictly to worktree_path (+ read-only extra_dirs)."""

    def __init__(
        self,
        *,
        worktree_path: Path,
        extra_dirs: tuple[Path, ...] = (),
        allow_write: bool = False,
        command_timeout_sec: int = 120,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.worktree_root = worktree_path.resolve()
        self.extra_roots = tuple(Path(d).expanduser().resolve() for d in extra_dirs if Path(d).expanduser().exists())
        self.allow_write = allow_write
        self.command_timeout_sec = max(1, command_timeout_sec)
        self.cancel_event = cancel_event

    def _is_within(self, target: Path, root: Path) -> bool:
        try:
            target.relative_to(root)
            return True
        except ValueError:
            return False

    def _resolve_read_path(self, raw_path: str) -> Path:
        candidate = Path(raw_path).expanduser()
        resolved = candidate.resolve() if candidate.is_absolute() else (self.worktree_root / candidate).resolve()
        if self._is_within(resolved, self.worktree_root):
            return resolved
        for extra in self.extra_roots:
            if self._is_within(resolved, extra):
                return resolved
        raise PermissionError(f"Access denied: path '{raw_path}' is outside allowed workspace directories.")

    def _resolve_write_path(self, raw_path: str) -> Path:
        if not self.allow_write:
            raise PermissionError("Write tools are disabled in read-only mode.")
        candidate = Path(raw_path).expanduser()
        resolved = candidate.resolve() if candidate.is_absolute() else (self.worktree_root / candidate).resolve()
        if not self._is_within(resolved, self.worktree_root):
            raise PermissionError(f"Write denied: path '{raw_path}' is outside the isolated worktree.")
        return resolved

    def tool_specs(self) -> list[dict[str, Any]]:
        """Return canonical tool definitions (name, description, parameters JSON schema)."""
        specs: list[dict[str, Any]] = [
            {
                "name": "read_file",
                "description": "Read lines from a text file inside the repository worktree or mounted read-only extra directories.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Relative path in worktree or absolute path in allowed extra_dirs."},
                        "start_line": {"type": "integer", "description": "1-based start line (default 1)."},
                        "end_line": {"type": "integer", "description": "1-based inclusive end line (default start_line + 399)."},
                    },
                    "required": ["path"],
                },
            },
            {
                "name": "list_dir",
                "description": "List files and subdirectories under a workspace path.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Directory path (default '.')."},
                        "max_depth": {"type": "integer", "description": "Traversal depth 1..4 (default 2)."},
                    },
                },
            },
            {
                "name": "grep_search",
                "description": "Search for a regex pattern across text files in the workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string", "description": "Regular expression pattern to search for."},
                        "path": {"type": "string", "description": "Subdirectory or file path (default '.')."},
                        "glob": {"type": "string", "description": "Optional filename glob filter (e.g. '*.py')."},
                    },
                    "required": ["pattern"],
                },
            },
        ]
        if self.allow_write:
            specs.extend(
                [
                    {
                        "name": "write_file",
                        "description": "Create or overwrite a text file inside the isolated worktree.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "File path inside worktree."},
                                "content": {"type": "string", "description": "Complete file contents."},
                            },
                            "required": ["path", "content"],
                        },
                    },
                    {
                        "name": "edit_file",
                        "description": "Replace exact text in an existing file inside the isolated worktree.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "File path inside worktree."},
                                "old_text": {"type": "string", "description": "Exact target text to replace."},
                                "new_text": {"type": "string", "description": "Replacement text."},
                                "replace_all": {"type": "boolean", "description": "Replace all occurrences (default false)."},
                            },
                            "required": ["path", "old_text", "new_text"],
                        },
                    },
                    {
                        "name": "run_command",
                        "description": "Execute a shell command inside the isolated worktree (e.g. run tests, linters, git diff).",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "command": {"type": "string", "description": "Shell command to execute."},
                                "timeout_sec": {"type": "integer", "description": "Optional timeout in seconds."},
                            },
                            "required": ["command"],
                        },
                    },
                ]
            )
        return specs

    def execute_tool(self, name: str, args: dict[str, Any]) -> str:
        """Dispatch one tool invocation, returning a textual result (never raising on tool errors)."""
        try:
            if name == "read_file":
                return self._tool_read_file(args)
            if name == "list_dir":
                return self._tool_list_dir(args)
            if name == "grep_search":
                return self._tool_grep_search(args)
            if name == "write_file":
                return self._tool_write_file(args)
            if name == "edit_file":
                return self._tool_edit_file(args)
            if name == "run_command":
                return self._tool_run_command(args)
            return f"Error: unknown tool '{name}'."
        except Exception as exc:
            return f"Error: {exc}"

    def _tool_read_file(self, args: dict[str, Any]) -> str:
        raw_path = str(args.get("path") or "").strip()
        if not raw_path:
            return "Error: 'path' is required."
        target = self._resolve_read_path(raw_path)
        if not target.is_file():
            return f"Error: file not found: {raw_path}"
        start_line = max(1, int(args.get("start_line") or 1))
        end_line = int(args.get("end_line") or (start_line + 399))
        if end_line < start_line:
            end_line = start_line
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        selected = lines[start_line - 1 : min(end_line, total)]
        out_lines = [f"{start_line + idx}: {ln}" for idx, ln in enumerate(selected)]
        body = "\n".join(out_lines)
        if len(body.encode("utf-8")) > _MAX_READ_BYTES:
            body = body[:_MAX_READ_BYTES] + "\n... [truncated]"
        header = f"File: {raw_path} (lines {start_line}-{min(end_line, total)} of {total})"
        return f"{header}\n{body}"

    def _tool_list_dir(self, args: dict[str, Any]) -> str:
        raw_path = str(args.get("path") or ".").strip() or "."
        max_depth = max(1, min(int(args.get("max_depth") or 2), 4))
        base = self._resolve_read_path(raw_path)
        if not base.is_dir():
            return f"Error: directory not found: {raw_path}"

        entries: list[str] = []

        def _walk(curr: Path, depth: int) -> None:
            if depth > max_depth or len(entries) >= _MAX_LIST_ENTRIES:
                return
            try:
                children = sorted(curr.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
            except OSError:
                return
            for child in children:
                if child.name in _SKIP_DIRS:
                    continue
                rel = child.relative_to(base)
                suffix = "/" if child.is_dir() else ""
                entries.append(f"{rel}{suffix}")
                if len(entries) >= _MAX_LIST_ENTRIES:
                    return
                if child.is_dir() and depth < max_depth:
                    _walk(child, depth + 1)

        _walk(base, 1)
        if not entries:
            return "(empty directory)"
        extra = "\n... [truncated]" if len(entries) >= _MAX_LIST_ENTRIES else ""
        return "\n".join(entries) + extra

    def _tool_grep_search(self, args: dict[str, Any]) -> str:
        pattern = str(args.get("pattern") or "")
        if not pattern:
            return "Error: 'pattern' is required."
        raw_path = str(args.get("path") or ".").strip() or "."
        file_glob = str(args.get("glob") or "").strip()
        target = self._resolve_read_path(raw_path)
        if not target.exists():
            return f"Error: path not found: {raw_path}"

        rg_bin = shutil.which("rg")
        if rg_bin:
            cmd = [rg_bin, "--no-heading", "--line-number", "--color", "never", "--max-count", "5"]
            if file_glob:
                cmd.extend(["--glob", file_glob])
            cmd.extend([pattern, str(target)])
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
                if proc.returncode in (0, 1):
                    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()][:_MAX_GREP_MATCHES]
                    if not lines:
                        return "No matches found."
                    return "\n".join(lines)
            except subprocess.SubprocessError:
                pass

        try:
            rx = re.compile(pattern)
        except re.error as exc:
            return f"Error: invalid regex '{pattern}': {exc}"

        matches: list[str] = []
        files = [target] if target.is_file() else list(target.rglob("*"))
        for fpath in files:
            if len(matches) >= _MAX_GREP_MATCHES:
                break
            if not fpath.is_file():
                continue
            if any(part in _SKIP_DIRS for part in fpath.parts):
                continue
            if file_glob and not fnmatch.fnmatch(fpath.name, file_glob):
                continue
            try:
                if fpath.stat().st_size > 1_048_576:
                    continue
                text = fpath.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            rel = str(fpath.relative_to(target)) if target.is_dir() else fpath.name
            for lno, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    matches.append(f"{rel}:{lno}:{line[:240]}")
                    if len(matches) >= _MAX_GREP_MATCHES:
                        break
        return "\n".join(matches) if matches else "No matches found."

    def _tool_write_file(self, args: dict[str, Any]) -> str:
        raw_path = str(args.get("path") or "").strip()
        content = args.get("content")
        if not raw_path or not isinstance(content, str):
            return "Error: 'path' and string 'content' are required."
        target = self._resolve_write_path(raw_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"OK: wrote {len(content)} chars to {raw_path}."

    def _tool_edit_file(self, args: dict[str, Any]) -> str:
        raw_path = str(args.get("path") or "").strip()
        old_text = args.get("old_text")
        new_text = args.get("new_text")
        replace_all = bool(args.get("replace_all", False))
        if not raw_path or not isinstance(old_text, str) or not isinstance(new_text, str):
            return "Error: 'path', 'old_text', and 'new_text' are required."
        target = self._resolve_write_path(raw_path)
        if not target.is_file():
            return f"Error: file not found: {raw_path}"
        current = target.read_text(encoding="utf-8")
        count = current.count(old_text)
        if count == 0:
            return f"Error: old_text not found in {raw_path}."
        if count > 1 and not replace_all:
            return f"Error: old_text matched {count} times in {raw_path}; provide more context or set replace_all=true."
        updated = current.replace(old_text, new_text) if replace_all else current.replace(old_text, new_text, 1)
        target.write_text(updated, encoding="utf-8")
        return f"OK: updated {raw_path} ({count if replace_all else 1} replacement(s))."

    def _tool_run_command(self, args: dict[str, Any]) -> str:
        if not self.allow_write:
            return "Error: run_command is disabled in read-only mode."
        command = str(args.get("command") or "").strip()
        if not command:
            return "Error: 'command' is required."
        timeout = min(
            max(1, int(args.get("timeout_sec") or self.command_timeout_sec)),
            self.command_timeout_sec,
        )
        shell_argv = ["cmd", "/c", command] if is_windows() else ["/bin/sh", "-c", command]
        proc = subprocess.Popen(
            shell_argv,
            cwd=str(self.worktree_root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            **popen_group_kwargs(),
        )
        deadline = time.monotonic() + timeout
        timed_out = False
        cancelled = False
        while proc.poll() is None:
            if self.cancel_event is not None and self.cancel_event.is_set():
                cancelled = True
                AgentRunner._terminate_process_group(proc.pid)
                break
            if time.monotonic() >= deadline:
                timed_out = True
                AgentRunner._terminate_process_group(proc.pid)
                break
            time.sleep(0.1)
        stdout, stderr = proc.communicate(timeout=5)
        if cancelled:
            return "Error: command cancelled."
        if timed_out:
            return f"Error: command timed out after {timeout}s.\n{(stdout + stderr)[-2000:]}"
        combined = f"EXIT_CODE: {proc.returncode}\n"
        if stdout:
            combined += f"STDOUT:\n{stdout}\n"
        if stderr:
            combined += f"STDERR:\n{stderr}\n"
        if len(combined) > _MAX_CMD_OUTPUT_CHARS:
            combined = combined[:_MAX_CMD_OUTPUT_CHARS] + "\n... [output truncated]"
        return combined.strip()


class BaseAPIRunner(AgentRunner):
    """Base zero-dependency HTTP API agent runner with tool loop, session persistence, and 429 handling."""

    supports_resume: bool = True

    def __init__(
        self,
        cfg: AgentConfig,
        work_root: Path,
        *,
        urlopen: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        super().__init__(cfg, work_root)
        self._urlopen = urlopen
        self.sessions_dir = self.work_root / "api-sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)

    def check_available(self) -> str | None:
        try:
            self.resolve_api_key()
        except ConfigError:
            return None
        return f"{self.cfg.effective_type}@{self.cfg.base_url}"

    def build_command(self, **kwargs: Any) -> tuple[list[str], str | None]:
        return [], None

    def parse_output(self, stdout: str, stderr: str, output_file: Path) -> str:
        return stdout.strip()

    def _session_path(self, session_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", session_id)
        return self.sessions_dir / f"{safe}.json"

    def _load_session(self, session_id: str) -> list[dict[str, Any]]:
        if not session_id:
            return []
        path = self._session_path(session_id)
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("messages"), list):
                return list(data["messages"])
        except (OSError, json.JSONDecodeError):
            pass
        return []

    def _save_session(self, session_id: str, messages: list[dict[str, Any]]) -> None:
        if not session_id:
            return
        path = self._session_path(session_id)
        payload = {"format": self.cfg.effective_type, "messages": messages}
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass

    def _http_post_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload: dict[str, Any],
        timeout_sec: float,
    ) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers = {"Content-Type": "application/json", "User-Agent": "coding-bot/0.2", **headers}
        req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
        with self._urlopen(req, timeout=max(5.0, timeout_sec)) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _system_prompt(worktree_path: Path, mode: str, allow_write: bool) -> str:
        perm_note = (
            "You MAY inspect files, edit/create files inside the worktree, and run tests/commands."
            if allow_write
            else "You are in STRICT READ-ONLY mode. Only inspect files and answer concisely without modifying any files."
        )
        return (
            "You are a coding agent operating inside an isolated Git worktree.\n"
            f"Worktree root: {worktree_path}\n"
            f"Execution mode: {mode}\n"
            f"{perm_note}\n"
            "Use the provided tools to verify facts directly from the codebase before answering."
        )

    @abstractmethod
    def _run_turn(
        self,
        *,
        api_key: str,
        model_id: str,
        effort: str,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tool_specs: list[dict[str, Any]],
        timeout_sec: float,
    ) -> tuple[str, list[dict[str, Any]], dict[str, Any], tuple[int, int, int]]:
        """Execute one LLM turn.

        Returns ``(assistant_text, tool_calls, assistant_message_to_append, (in_tok, out_tok, tot_tok))``.
        Each tool_call dict has ``{"id": str, "name": str, "arguments": dict}``.
        """

    @abstractmethod
    def _append_tool_results(
        self,
        messages: list[dict[str, Any]],
        results: list[tuple[str, str, str]],
    ) -> None:
        """Append tool execution results ``[(call_id, tool_name, output_text), ...]`` to `messages`."""

    def execute(
        self,
        *,
        job_id: str,
        worktree_path: Path,
        prompt: str,
        mode: str,
        model_id: str,
        effort: str,
        timeout_sec: int,
        cancel_event: threading.Event | None = None,
        extra_dirs: tuple[Path, ...] = (),
        skip_permissions: bool = False,
        idle_timeout_sec: int = 0,
        resume_session_id: str = "",
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> AgentResult:
        log_path = self.logs_dir / f"{job_id}.log"
        started = time.monotonic()
        session_id = resume_session_id or f"api-{uuid.uuid4().hex[:12]}"

        try:
            api_key = self.resolve_api_key()
        except ConfigError as exc:
            return AgentResult(
                success=False,
                text="",
                structured_json=None,
                exit_code=-1,
                elapsed_sec=time.monotonic() - started,
                raw_log_path=str(log_path),
                error_message=str(exc),
                backend=self.cfg.name,
                model_id=model_id,
                effort=effort,
                session_id=session_id,
                error_category="auth",
            )

        allow_write = mode in ("fix", "dev") or bool(skip_permissions)
        toolkit = _WorkspaceToolkit(
            worktree_path=worktree_path,
            extra_dirs=extra_dirs,
            allow_write=allow_write,
            command_timeout_sec=self.cfg.command_timeout_sec,
            cancel_event=cancel_event,
        )
        tool_specs = toolkit.tool_specs()
        system_prompt = self._system_prompt(worktree_path, mode, allow_write)
        messages = self._load_session(resume_session_id)
        messages.append({"role": "user", "content": prompt})

        total_in = 0
        total_out = 0
        total_tok = 0
        step_count = 0
        final_text = ""
        deadline = (started + max(10, timeout_sec)) if timeout_sec > 0 else None

        with log_path.open("w", encoding="utf-8") as log_fp:
            log_fp.write(
                f"API_BACKEND: {self.cfg.name} ({self.cfg.effective_type})\n"
                f"BASE_URL: {self.cfg.base_url}\n"
                f"MODEL: {model_id} | MODE: {mode} | ALLOW_WRITE: {allow_write}\n"
                f"SESSION_ID: {session_id}\n--- LIVE STREAM ---\n"
            )
            log_fp.flush()

            for turn in range(1, self.cfg.max_turns + 1):
                if cancel_event is not None and cancel_event.is_set():
                    self._save_session(session_id, messages)
                    return AgentResult(
                        success=False,
                        text=final_text,
                        structured_json=None,
                        exit_code=-1,
                        elapsed_sec=time.monotonic() - started,
                        raw_log_path=str(log_path),
                        error_message="Task was cancelled.",
                        backend=self.cfg.name,
                        model_id=model_id,
                        effort=effort,
                        session_id=session_id,
                        input_tokens=total_in,
                        output_tokens=total_out,
                        total_tokens=total_tok,
                        error_category="cancelled",
                    )
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._save_session(session_id, messages)
                        return AgentResult(
                            success=False,
                            text=final_text,
                            structured_json=None,
                            exit_code=-1,
                            elapsed_sec=time.monotonic() - started,
                            raw_log_path=str(log_path),
                            error_message=f"API execution timed out after {timeout_sec}s.",
                            backend=self.cfg.name,
                            model_id=model_id,
                            effort=effort,
                            session_id=session_id,
                            input_tokens=total_in,
                            output_tokens=total_out,
                            total_tokens=total_tok,
                            error_category="timeout",
                        )
                    per_call_timeout = min(remaining, float(idle_timeout_sec or 300))
                else:
                    per_call_timeout = float(idle_timeout_sec or 300)
                log_fp.write(f"[turn {turn}] calling {model_id}...\n")
                log_fp.flush()
                try:
                    text, tool_calls, assistant_msg, (in_t, out_t, tot_t) = self._run_turn(
                        api_key=api_key,
                        model_id=model_id,
                        effort=effort,
                        system_prompt=system_prompt,
                        messages=messages,
                        tool_specs=tool_specs,
                        timeout_sec=per_call_timeout,
                    )
                except urllib.error.HTTPError as exc:
                    err_body = exc.read().decode("utf-8", errors="replace")[:800]
                    ra_hdr = exc.headers.get("Retry-After", "") if exc.headers else ""
                    ra_note = f" retry-after={ra_hdr}" if ra_hdr else ""
                    err_msg = f"HTTP {exc.code}{ra_note}: {err_body}"
                    cat, retry_after = classify_cli_error(err_msg)
                    log_fp.write(f"[error] {err_msg}\n")
                    self._save_session(session_id, messages)
                    return AgentResult(
                        success=False,
                        text=final_text,
                        structured_json=None,
                        exit_code=exc.code,
                        elapsed_sec=time.monotonic() - started,
                        raw_log_path=str(log_path),
                        error_message=err_msg,
                        backend=self.cfg.name,
                        model_id=model_id,
                        effort=effort,
                        session_id=session_id,
                        input_tokens=total_in,
                        output_tokens=total_out,
                        total_tokens=total_tok,
                        error_category=cat,
                        retry_after_sec=retry_after,
                    )
                except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
                    err_msg = f"API request error: {exc}"
                    cat, retry_after = classify_cli_error(err_msg)
                    log_fp.write(f"[error] {err_msg}\n")
                    self._save_session(session_id, messages)
                    return AgentResult(
                        success=False,
                        text=final_text,
                        structured_json=None,
                        exit_code=-1,
                        elapsed_sec=time.monotonic() - started,
                        raw_log_path=str(log_path),
                        error_message=err_msg,
                        backend=self.cfg.name,
                        model_id=model_id,
                        effort=effort,
                        session_id=session_id,
                        input_tokens=total_in,
                        output_tokens=total_out,
                        total_tokens=total_tok,
                        error_category=cat,
                        retry_after_sec=retry_after,
                    )

                total_in += in_t
                total_out += out_t
                total_tok += tot_t or (in_t + out_t)
                step_count += 1
                messages.append(assistant_msg)
                if text:
                    final_text = text

                if on_progress is not None:
                    ev_summary = (
                        f"turn {turn}: {', '.join(tc['name'] for tc in tool_calls[:3])}"
                        if tool_calls
                        else f"turn {turn}: final response"
                    )
                    try:
                        on_progress(
                            {
                                "elapsed_sec": time.monotonic() - started,
                                "last_activity_age_sec": 0.0,
                                "session_id": session_id,
                                "step_count": step_count,
                                "last_event": ev_summary,
                                "total_tokens": total_tok,
                            }
                        )
                    except Exception:
                        pass

                if not tool_calls:
                    self._save_session(session_id, messages)
                    elapsed = time.monotonic() - started
                    log_fp.write(
                        f"\n--- SUMMARY ---\nEXIT_CODE: 0\nELAPSED_SEC: {elapsed:.2f}\n"
                        f"SESSION_ID: {session_id}\n"
                        f"TOKENS: input={total_in} output={total_out} total={total_tok}\n"
                    )
                    return AgentResult(
                        success=True,
                        text=final_text.strip(),
                        structured_json=_try_parse_json_dict(final_text),
                        exit_code=0,
                        elapsed_sec=elapsed,
                        raw_log_path=str(log_path),
                        backend=self.cfg.name,
                        model_id=model_id,
                        effort=effort,
                        session_id=session_id,
                        input_tokens=total_in,
                        output_tokens=total_out,
                        total_tokens=total_tok,
                    )

                tool_results: list[tuple[str, str, str]] = []
                for tc in tool_calls:
                    tname = tc["name"]
                    targs = tc.get("arguments") or {}
                    log_fp.write(f"[tool] {tname}({json.dumps(targs, ensure_ascii=False)[:240]})\n")
                    log_fp.flush()
                    out = toolkit.execute_tool(tname, targs)
                    tool_results.append((tc["id"], tname, out))
                self._append_tool_results(messages, tool_results)

            self._save_session(session_id, messages)
            elapsed = time.monotonic() - started
            return AgentResult(
                success=False,
                text=final_text.strip(),
                structured_json=None,
                exit_code=-1,
                elapsed_sec=elapsed,
                raw_log_path=str(log_path),
                error_message=f"API agent reached max_turns ({self.cfg.max_turns}) without completing.",
                backend=self.cfg.name,
                model_id=model_id,
                effort=effort,
                session_id=session_id,
                input_tokens=total_in,
                output_tokens=total_out,
                total_tokens=total_tok,
                error_category="unknown",
            )


class OpenAIAPIRunner(BaseAPIRunner):
    """OpenAI-compatible `/chat/completions` runner (OpenAI / DeepSeek / Qwen / OpenRouter / LiteLLM / vLLM)."""

    def _endpoint_url(self) -> str:
        base = self.cfg.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    def _run_turn(
        self,
        *,
        api_key: str,
        model_id: str,
        effort: str,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tool_specs: list[dict[str, Any]],
        timeout_sec: float,
    ) -> tuple[str, list[dict[str, Any]], dict[str, Any], tuple[int, int, int]]:
        headers = dict(self.cfg.extra_headers)
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        oai_tools = [
            {
                "type": "function",
                "function": {
                    "name": s["name"],
                    "description": s["description"],
                    "parameters": s["parameters"],
                },
            }
            for s in tool_specs
        ]
        payload: dict[str, Any] = {
            "model": model_id,
            "messages": [{"role": "system", "content": system_prompt}, *messages],
            "max_tokens": self.cfg.max_tokens,
        }
        if oai_tools:
            payload["tools"] = oai_tools
            payload["tool_choice"] = "auto"

        resp = self._http_post_json(
            self._endpoint_url(),
            headers=headers,
            payload=payload,
            timeout_sec=timeout_sec,
        )
        choices = resp.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise ValueError(f"OpenAI API returned unexpected response without choices: {str(resp)[:300]}")
        msg = choices[0].get("message") or {}
        text = str(msg.get("content") or "").strip()
        raw_tcs = msg.get("tool_calls") or []
        parsed_tcs: list[dict[str, Any]] = []
        for idx, tc in enumerate(raw_tcs):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments")
            args_dict: dict[str, Any] = {}
            if isinstance(raw_args, dict):
                args_dict = raw_args
            elif isinstance(raw_args, str) and raw_args.strip():
                try:
                    loaded = json.loads(raw_args)
                    if isinstance(loaded, dict):
                        args_dict = loaded
                except json.JSONDecodeError:
                    args_dict = {}
            parsed_tcs.append(
                {
                    "id": str(tc.get("id") or f"call_{idx}"),
                    "name": str(fn.get("name") or ""),
                    "arguments": args_dict,
                }
            )

        assistant_msg: dict[str, Any] = {"role": "assistant", "content": msg.get("content") or ""}
        if raw_tcs:
            assistant_msg["tool_calls"] = raw_tcs

        usage = resp.get("usage") if isinstance(resp.get("usage"), dict) else {}
        in_t = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        out_t = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        tot_t = int(usage.get("total_tokens") or (in_t + out_t))
        return text, parsed_tcs, assistant_msg, (in_t, out_t, tot_t)

    def _append_tool_results(
        self,
        messages: list[dict[str, Any]],
        results: list[tuple[str, str, str]],
    ) -> None:
        for call_id, _name, output in results:
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": output,
                }
            )


class AnthropicAPIRunner(BaseAPIRunner):
    """Anthropic Messages API (`/v1/messages`) runner with native tool_use loop."""

    def _endpoint_url(self) -> str:
        base = self.cfg.base_url.rstrip("/")
        if base.endswith("/messages"):
            return base
        if base.endswith("/v1"):
            return f"{base}/messages"
        return f"{base}/v1/messages"

    def _run_turn(
        self,
        *,
        api_key: str,
        model_id: str,
        effort: str,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tool_specs: list[dict[str, Any]],
        timeout_sec: float,
    ) -> tuple[str, list[dict[str, Any]], dict[str, Any], tuple[int, int, int]]:
        headers = {
            "anthropic-version": "2023-06-01",
            **self.cfg.extra_headers,
        }
        if api_key:
            headers["x-api-key"] = api_key

        ant_tools = [
            {
                "name": s["name"],
                "description": s["description"],
                "input_schema": s["parameters"],
            }
            for s in tool_specs
        ]
        payload: dict[str, Any] = {
            "model": model_id,
            "system": system_prompt,
            "messages": messages,
            "max_tokens": self.cfg.max_tokens,
        }
        if ant_tools:
            payload["tools"] = ant_tools

        resp = self._http_post_json(
            self._endpoint_url(),
            headers=headers,
            payload=payload,
            timeout_sec=timeout_sec,
        )
        content_blocks = resp.get("content")
        if not isinstance(content_blocks, list):
            raise ValueError(f"Anthropic API returned unexpected response: {str(resp)[:300]}")

        text_parts: list[str] = []
        parsed_tcs: list[dict[str, Any]] = []
        for idx, block in enumerate(content_blocks):
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and block.get("text"):
                text_parts.append(str(block["text"]))
            elif btype == "tool_use":
                inp = block.get("input")
                parsed_tcs.append(
                    {
                        "id": str(block.get("id") or f"toolu_{idx}"),
                        "name": str(block.get("name") or ""),
                        "arguments": inp if isinstance(inp, dict) else {},
                    }
                )

        assistant_msg: dict[str, Any] = {"role": "assistant", "content": content_blocks}
        usage = resp.get("usage") if isinstance(resp.get("usage"), dict) else {}
        in_t = int(usage.get("input_tokens") or 0)
        out_t = int(usage.get("output_tokens") or 0)
        tot_t = in_t + out_t
        return "\n".join(text_parts).strip(), parsed_tcs, assistant_msg, (in_t, out_t, tot_t)

    def _append_tool_results(
        self,
        messages: list[dict[str, Any]],
        results: list[tuple[str, str, str]],
    ) -> None:
        blocks = [
            {
                "type": "tool_result",
                "tool_use_id": call_id,
                "content": output,
            }
            for call_id, _name, output in results
        ]
        messages.append({"role": "user", "content": blocks})
