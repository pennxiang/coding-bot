"""Base headless CLI runner with real-time streaming logs, idle-stall detection, and resume."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

from coding_bot.config import AgentConfig, ConfigError, resolve_secret
from coding_bot.models import AgentResult
from coding_bot.platform_utils import popen_group_kwargs, terminate_process_group

_RETRY_AFTER_MS_RE = re.compile(r"retry[_-]?after[_-]?ms[\"'\s:=]+(\d+)", re.IGNORECASE)
_RETRY_AFTER_SEC_RE = re.compile(
    r"(?:retry[-_\s]?after|try again in|retry in|wait|reset in)[\s:=]+(\d+(?:\.\d+)?)\s*(ms|milliseconds?|s|sec|seconds?|m|min|minutes?|h|hr|hours?)?",
    re.IGNORECASE,
)
_AUTH_MARKERS = (
    "unauthorized",
    "401",
    "403 forbidden",
    "invalid api key",
    "invalid_api_key",
    "authentication failed",
    "not logged in",
    "login required",
    "account suspended",
    "permission denied",
)
_INVALID_REQ_MARKERS = (
    "invalid model",
    "model not found",
    "unknown model",
    "conflicts with",
    "unrecognized arguments",
    "context length exceeded",
    "prompt is too long",
)
_HARD_QUOTA_MARKERS = (
    "insufficient_quota",
    "credit balance",
    "account_quota",
    "out of credits",
    "billing hard limit",
    "weekly limit reached",
    "weekly quota",
    "daily quota exceeded",
)
_RATE_LIMIT_MARKERS = (
    "429",
    "rate limit",
    "rate_limit",
    "ratelimit",
    "too many requests",
    "resource_exhausted",
    "resource exhausted",
    "quota exceeded",
    "overloaded",
    "529",
    "try again in",
    "capacity exhausted",
)
_TRANSIENT_MARKERS = (
    "500 internal",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "unexpected_eof",
    "unexpected eof",
    "eof occurred",
    "connection reset",
    "connection refused",
    "tls handshake timeout",
    "timed out",
    "stream closed",
    "broken pipe",
    "econnreset",
    "etimedout",
    "network error",
    "temporarily unavailable",
)


def parse_retry_after_sec(text: str) -> float | None:
    """Extract a server-suggested wait duration in seconds from error text, if present."""
    if not text:
        return None
    m_ms = _RETRY_AFTER_MS_RE.search(text)
    if m_ms:
        return max(1.0, int(m_ms.group(1)) / 1000.0)
    m = _RETRY_AFTER_SEC_RE.search(text)
    if not m:
        return None
    val = float(m.group(1))
    unit = (m.group(2) or "s").lower()
    if unit.startswith("ms") or unit.startswith("milli"):
        return max(1.0, val / 1000.0)
    if unit.startswith("h"):
        return val * 3600.0
    if unit.startswith("m"):
        return val * 60.0
    return val


def classify_cli_error(error_text: str) -> tuple[str, float | None]:
    """Classify CLI/model error into a category and optional retry-after duration (seconds).

    Categories:
    - ``rate_limit``: retryable (triggers backend-wide cooldown)
    - ``transient``: retryable (network/5xx/stream EOF)
    - ``quota``: non-retryable long-window or billing quota exhaustion
    - ``auth``: non-retryable authentication/permission failure
    - ``invalid_request``: non-retryable bad flag/model/context length
    - ``unknown``: non-retryable generic failure
    """
    low = (error_text or "").lower()
    retry_after = parse_retry_after_sec(error_text)

    if any(m in low for m in _AUTH_MARKERS):
        return "auth", None
    if any(m in low for m in _INVALID_REQ_MARKERS):
        return "invalid_request", None
    if any(m in low for m in _HARD_QUOTA_MARKERS):
        return "quota", retry_after
    if any(m in low for m in _RATE_LIMIT_MARKERS):
        if retry_after is not None and retry_after > 300.0:
            return "quota", retry_after
        clamped = min(max(retry_after, 5.0), 180.0) if retry_after is not None else None
        return "rate_limit", clamped
    if any(m in low for m in _TRANSIENT_MARKERS):
        clamped = min(max(retry_after, 2.0), 60.0) if retry_after is not None else None
        return "transient", clamped
    return "unknown", None


def ensure_empty_mcp_config(work_root: Path) -> Path:
    """Create a bot-managed empty MCP config file to block untrusted repo .mcp.json."""
    work_root.mkdir(parents=True, exist_ok=True)
    mcp_path = work_root / "empty-mcp.json"
    if not mcp_path.is_file():
        mcp_path.write_text('{"mcpServers": {}}\n', encoding="utf-8")
    return mcp_path


class AgentRunner(ABC):
    """Abstract base class for invoking headless coding-agent CLIs."""

    supports_resume: bool = False

    def __init__(self, cfg: AgentConfig, work_root: Path) -> None:
        self.cfg = cfg
        self.work_root = Path(work_root).expanduser()
        self.logs_dir = self.work_root / "logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)

    def check_available(self) -> str | None:
        """Return resolved binary path if installed on PATH, else None."""
        return shutil.which(self.cfg.bin)

    def build_env(self) -> dict[str, str] | None:
        """Return optional subprocess environment overrides (custom env / API key / base_url)."""
        if not self.cfg.env and not self.cfg.api_key_env and not self.cfg.api_key_keychain and not self.cfg.base_url:
            return None
        env = dict(os.environ)
        env.update(self.cfg.env)
        return env

    def resolve_api_key(self) -> str:
        """Resolve configured API key from env or macOS Keychain (returns '' if none configured)."""
        if not self.cfg.api_key_env and not self.cfg.api_key_keychain:
            return ""
        return resolve_secret(
            env_var=self.cfg.api_key_env,
            keychain_service=self.cfg.api_key_keychain,
            label=f"agent '{self.cfg.name}'",
        )

    @abstractmethod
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
        """Return (argv, optional_stdin_text) for the headless CLI invocation."""

    @abstractmethod
    def parse_output(self, stdout: str, stderr: str, output_file: Path) -> str:
        """Extract the final human/JSON text from CLI stdout or output_file."""

    def parse_stream_event(self, line: str) -> dict[str, Any] | None:
        """Optionally parse one streamed stdout line into live progress fields."""
        return None

    def check_result_error(self, stdout: str, stderr: str) -> str:
        """Optional hook to detect structured failure even when CLI exits with code 0."""
        return ""

    def extract_session_id(
        self,
        stdout: str,
        stderr: str,
        argv: list[str] | None = None,
    ) -> str:
        """Extract CLI conversation/session ID for resume and lifecycle GC."""
        return ""

    def extract_usage(self, stdout: str, stderr: str) -> tuple[int, int, int]:
        """Extract (input_tokens, output_tokens, total_tokens) from CLI output."""
        return (0, 0, 0)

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
        """Run the headless CLI with real-time log streaming, wall/idle timeouts, and cancellation."""
        output_file = self.logs_dir / f"{job_id}.last.txt"
        log_path = self.logs_dir / f"{job_id}.log"
        argv, stdin_text = self.build_command(
            worktree_path=worktree_path,
            prompt=prompt,
            mode=mode,
            model_id=model_id,
            effort=effort,
            output_file=output_file,
            extra_dirs=extra_dirs,
            skip_permissions=skip_permissions,
            resume_session_id=resume_session_id,
        )

        started = time.monotonic()
        try:
            proc_env = self.build_env()
        except ConfigError as exc:
            elapsed = time.monotonic() - started
            return AgentResult(
                success=False,
                text="",
                structured_json=None,
                exit_code=-1,
                elapsed_sec=elapsed,
                raw_log_path=str(log_path),
                error_message=str(exc),
                backend=self.cfg.name,
                model_id=model_id,
                effort=effort,
                error_category="auth",
            )
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(worktree_path),
                env=proc_env,
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                **popen_group_kwargs(),
            )
        except FileNotFoundError:
            elapsed = time.monotonic() - started
            return AgentResult(
                success=False,
                text="",
                structured_json=None,
                exit_code=127,
                elapsed_sec=elapsed,
                raw_log_path=str(log_path),
                error_message=f"CLI binary '{self.cfg.bin}' not found in PATH.",
                backend=self.cfg.name,
                model_id=model_id,
                effort=effort,
            )

        log_lock = threading.Lock()
        state_lock = threading.Lock()
        stdout_lines: list[str] = []
        stderr_lines: list[str] = []
        live_state: dict[str, Any] = {
            "last_activity": started,
            "session_id": resume_session_id,
            "step_count": 0,
            "last_event": "starting",
            "total_tokens": 0,
        }

        log_fp = log_path.open("w", encoding="utf-8")
        log_fp.write(f"COMMAND: {' '.join(argv)}\n--- LIVE STREAM ---\n")
        log_fp.flush()

        def _feed_stdin() -> None:
            if proc.stdin is None:
                return
            try:
                if stdin_text is not None:
                    proc.stdin.write(stdin_text)
                proc.stdin.close()
            except OSError:
                pass

        def _read_stdout() -> None:
            if proc.stdout is None:
                return
            for line in proc.stdout:
                stdout_lines.append(line)
                now = time.monotonic()
                parsed_ev = self.parse_stream_event(line)
                snap_ev: dict[str, Any] | None = None
                with state_lock:
                    live_state["last_activity"] = now
                    if parsed_ev:
                        if parsed_ev.get("session_id"):
                            live_state["session_id"] = parsed_ev["session_id"]
                        if parsed_ev.get("step_inc"):
                            live_state["step_count"] += 1
                        if parsed_ev.get("summary"):
                            live_state["last_event"] = str(parsed_ev["summary"])
                        if parsed_ev.get("total_tokens"):
                            live_state["total_tokens"] = max(
                                int(live_state["total_tokens"]),
                                int(parsed_ev["total_tokens"]),
                            )
                        snap_ev = {
                            "elapsed_sec": now - started,
                            "last_activity_age_sec": 0.0,
                            "session_id": live_state["session_id"],
                            "step_count": live_state["step_count"],
                            "last_event": live_state["last_event"],
                            "total_tokens": live_state["total_tokens"],
                        }
                with log_lock:
                    log_fp.write(line)
                    log_fp.flush()
                if snap_ev is not None and on_progress is not None:
                    try:
                        on_progress(snap_ev)
                    except Exception:
                        pass

        def _read_stderr() -> None:
            if proc.stderr is None:
                return
            for line in proc.stderr:
                stderr_lines.append(line)
                with state_lock:
                    live_state["last_activity"] = time.monotonic()
                with log_lock:
                    log_fp.write(f"[stderr] {line}")
                    log_fp.flush()

        stdin_thread = threading.Thread(target=_feed_stdin, daemon=True)
        stdout_thread = threading.Thread(target=_read_stdout, daemon=True)
        stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
        if stdin_text is not None:
            stdin_thread.start()
        stdout_thread.start()
        stderr_thread.start()

        cancelled = False
        timed_out = False
        stalled = False
        deadline = (started + timeout_sec) if timeout_sec > 0 else None
        last_heartbeat = started

        try:
            while proc.poll() is None:
                now = time.monotonic()
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    self._terminate_process_group(proc.pid)
                    break
                if deadline is not None and now >= deadline:
                    timed_out = True
                    self._terminate_process_group(proc.pid)
                    break
                with state_lock:
                    idle_age = now - float(live_state["last_activity"])
                    hb_snap = {
                        "elapsed_sec": now - started,
                        "last_activity_age_sec": idle_age,
                        "session_id": live_state["session_id"],
                        "step_count": live_state["step_count"],
                        "last_event": live_state["last_event"],
                        "total_tokens": live_state["total_tokens"],
                    }
                if idle_timeout_sec > 0 and idle_age >= idle_timeout_sec:
                    stalled = True
                    self._terminate_process_group(proc.pid)
                    break
                if on_progress is not None and (now - last_heartbeat) >= 15.0:
                    last_heartbeat = now
                    try:
                        on_progress(hb_snap)
                    except Exception:
                        pass
                time.sleep(0.2)

            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self._terminate_process_group(proc.pid)
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass

            stdout_thread.join(timeout=5.0)
            stderr_thread.join(timeout=5.0)
            if stdin_text is not None:
                stdin_thread.join(timeout=2.0)

            for stream in (proc.stdout, proc.stderr, proc.stdin):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

            elapsed = time.monotonic() - started
            stdout = "".join(stdout_lines)
            stderr = "".join(stderr_lines)
            exit_code = proc.returncode if proc.returncode is not None else -1
            session_id = (
                self.extract_session_id(stdout, stderr, argv=argv)
                or str(live_state.get("session_id") or "")
            )
            in_tok, out_tok, tot_tok = self.extract_usage(stdout, stderr)
            if tot_tok == 0 and live_state.get("total_tokens"):
                tot_tok = int(live_state["total_tokens"])

            with log_lock:
                log_fp.write(
                    f"\n--- SUMMARY ---\n"
                    f"EXIT_CODE: {exit_code}\n"
                    f"ELAPSED_SEC: {elapsed:.2f}\n"
                    f"SESSION_ID: {session_id}\n"
                    f"TOKENS: input={in_tok} output={out_tok} total={tot_tok}\n"
                )
                log_fp.flush()
        finally:
            log_fp.close()

        if cancelled:
            return AgentResult(
                success=False,
                text="",
                structured_json=None,
                exit_code=exit_code,
                elapsed_sec=elapsed,
                raw_log_path=str(log_path),
                error_message="Task was cancelled.",
                backend=self.cfg.name,
                model_id=model_id,
                effort=effort,
                session_id=session_id,
                input_tokens=in_tok,
                output_tokens=out_tok,
                total_tokens=tot_tok,
                error_category="cancelled",
            )

        if stalled:
            return AgentResult(
                success=False,
                text="",
                structured_json=None,
                exit_code=exit_code,
                elapsed_sec=elapsed,
                raw_log_path=str(log_path),
                error_message=(
                    f"CLI execution stalled with no output for {idle_timeout_sec}s "
                    f"(elapsed {elapsed:.0f}s)."
                ),
                backend=self.cfg.name,
                model_id=model_id,
                effort=effort,
                session_id=session_id,
                input_tokens=in_tok,
                output_tokens=out_tok,
                total_tokens=tot_tok,
                stalled=True,
                error_category="stalled",
            )

        if timed_out:
            return AgentResult(
                success=False,
                text="",
                structured_json=None,
                exit_code=exit_code,
                elapsed_sec=elapsed,
                raw_log_path=str(log_path),
                error_message=f"CLI execution timed out after {timeout_sec}s.",
                backend=self.cfg.name,
                model_id=model_id,
                effort=effort,
                session_id=session_id,
                input_tokens=in_tok,
                output_tokens=out_tok,
                total_tokens=tot_tok,
                error_category="timeout",
            )

        parsed_text = self.parse_output(stdout, stderr, output_file)
        if exit_code != 0:
            err_tail = (stderr or parsed_text or stdout).strip()[-800:]
            err_cat, retry_after = classify_cli_error(f"{stderr}\n{parsed_text}")
            return AgentResult(
                success=False,
                text=parsed_text,
                structured_json=None,
                exit_code=exit_code,
                elapsed_sec=elapsed,
                raw_log_path=str(log_path),
                error_message=f"CLI exited with code {exit_code}: {err_tail}",
                backend=self.cfg.name,
                model_id=model_id,
                effort=effort,
                session_id=session_id,
                input_tokens=in_tok,
                output_tokens=out_tok,
                total_tokens=tot_tok,
                error_category=err_cat,
                retry_after_sec=retry_after,
            )

        structured_err = self.check_result_error(stdout, stderr)
        if structured_err:
            err_cat, retry_after = classify_cli_error(f"{structured_err}\n{stderr}")
            return AgentResult(
                success=False,
                text=parsed_text,
                structured_json=None,
                exit_code=exit_code,
                elapsed_sec=elapsed,
                raw_log_path=str(log_path),
                error_message=structured_err[:800],
                backend=self.cfg.name,
                model_id=model_id,
                effort=effort,
                session_id=session_id,
                input_tokens=in_tok,
                output_tokens=out_tok,
                total_tokens=tot_tok,
                error_category=err_cat,
                retry_after_sec=retry_after,
            )

        return AgentResult(
            success=True,
            text=parsed_text,
            structured_json=_try_parse_json_dict(parsed_text),
            exit_code=exit_code,
            elapsed_sec=elapsed,
            raw_log_path=str(log_path),
            backend=self.cfg.name,
            model_id=model_id,
            effort=effort,
            session_id=session_id,
            input_tokens=in_tok,
            output_tokens=out_tok,
            total_tokens=tot_tok,
        )

    @staticmethod
    def _terminate_process_group(pid: int) -> None:
        terminate_process_group(pid)


def _try_parse_json_dict(text: str) -> dict | None:
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            val = json.loads(stripped)
            if isinstance(val, dict):
                return val
        except json.JSONDecodeError:
            pass
    return None
