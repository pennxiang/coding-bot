"""Extensible registry of CLI/IDE session adapters."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Mapping

from coding_bot.platform_utils import collect_process_ancestry_windows, is_windows
from coding_bot.sessions.adapters.agy import AgyCliAdapter, AgyIdeAdapter
from coding_bot.sessions.adapters.base import DetectionContext, SessionAdapter
from coding_bot.sessions.adapters.claude import ClaudeCliAdapter, ClaudeIdeAdapter
from coding_bot.sessions.adapters.codex import CodexCliAdapter
from coding_bot.sessions.adapters.generic import GenericSessionAdapter
from coding_bot.sessions.models import DetectedSession

_ADAPTER_REGISTRY: dict[str, SessionAdapter] = {}


def register_session_adapter(adapter: SessionAdapter) -> None:
    """Register or replace a SessionAdapter plugin by its canonical `client_id`."""
    key = adapter.client_id.strip().lower()
    if not key:
        raise ValueError("SessionAdapter.client_id must be non-empty")
    _ADAPTER_REGISTRY[key] = adapter


def unregister_session_adapter(client_id: str) -> None:
    """Remove a SessionAdapter plugin from the registry."""
    _ADAPTER_REGISTRY.pop(client_id.strip().lower(), None)


def get_session_adapter(client_id: str) -> SessionAdapter | None:
    """Look up a registered SessionAdapter by canonical `client_id`."""
    return _ADAPTER_REGISTRY.get(client_id.strip().lower())


def registered_session_adapters() -> tuple[str, ...]:
    """Return canonical `client_id`s ordered by detection priority."""
    ordered = sorted(_ADAPTER_REGISTRY.values(), key=lambda a: (a.priority, a.client_id))
    return tuple(a.client_id for a in ordered)


def collect_process_ancestry(max_depth: int = 10) -> tuple[str, ...]:
    """Best-effort inspect parent process commands (POSIX `ps` or Windows PowerShell CIM)."""
    if is_windows():
        return collect_process_ancestry_windows(max_depth=max_depth)
    ancestry: list[str] = []
    pid = os.getppid()
    seen: set[int] = set()
    for _ in range(max_depth):
        if pid <= 1 or pid in seen:
            break
        seen.add(pid)
        try:
            proc = subprocess.run(
                ["ps", "-o", "ppid=,command=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            break
        line = proc.stdout.strip()
        if not line:
            break
        parts = line.split(None, 1)
        if not parts:
            break
        try:
            parent_pid = int(parts[0])
        except ValueError:
            break
        cmd = parts[1].strip() if len(parts) > 1 else ""
        if cmd:
            ancestry.append(cmd)
        pid = parent_pid
    return tuple(ancestry)


def detect_active_session(
    cwd: Path,
    branch: str,
    *,
    env: Mapping[str, str] | None = None,
    ancestry: tuple[str, ...] | None = None,
    commit_subject: str = "",
    default_client: str = "",
) -> DetectedSession:
    """Run registered SessionAdapters in priority order and return the matched session."""
    ctx = DetectionContext(
        cwd=cwd,
        branch=branch,
        env=env if env is not None else os.environ,
        ancestry=ancestry if ancestry is not None else collect_process_ancestry(),
        commit_subject=commit_subject,
        default_client=default_client,
    )
    ordered = sorted(_ADAPTER_REGISTRY.values(), key=lambda a: (a.priority, a.client_id))
    for adapter in ordered:
        detected = adapter.detect(ctx)
        if detected is not None:
            return detected
    return DetectedSession(
        client_id="manual",
        session_id="",
        session_name=commit_subject or branch,
        resumable=False,
        cwd=str(cwd.resolve()),
    )


# Register built-in generic adapters.
register_session_adapter(ClaudeCliAdapter())
register_session_adapter(ClaudeIdeAdapter())
register_session_adapter(AgyCliAdapter())
register_session_adapter(AgyIdeAdapter())
register_session_adapter(CodexCliAdapter())
register_session_adapter(GenericSessionAdapter())

__all__ = [
    "DetectionContext",
    "SessionAdapter",
    "collect_process_ancestry",
    "detect_active_session",
    "get_session_adapter",
    "register_session_adapter",
    "registered_session_adapters",
    "unregister_session_adapter",
]
