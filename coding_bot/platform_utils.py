"""Cross-platform OS helpers isolating Windows vs POSIX process & environment mechanics."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from typing import Any


def is_windows() -> bool:
    """Return True when running on native Windows (`nt` / `win32`)."""
    return sys.platform == "win32" or os.name == "nt"


def popen_group_kwargs() -> dict[str, Any]:
    """Return `subprocess.Popen` kwargs that isolate the child in its own process group."""
    if is_windows():
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        return {"creationflags": flags}
    return {"start_new_session": True}


def terminate_process_group(pid: int, grace_sec: float = 0.8) -> None:
    """Gracefully terminate, then force-kill a subprocess and its entire process tree."""
    if pid <= 0:
        return
    if is_windows():
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        return

    # POSIX: signal the dedicated process group created via `start_new_session=True`.
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + max(0.1, grace_sec)
    while time.monotonic() < deadline:
        try:
            os.killpg(pid, 0)
        except OSError:
            return
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def collect_process_ancestry_windows(max_depth: int = 8) -> tuple[str, ...]:
    """Best-effort inspect parent process command lines on native Windows via PowerShell CIM."""
    if not is_windows():
        return ()
    ps_script = (
        "$p = [int]$PID; $out = @(); "
        f"for ($i=0; $i -lt {max(1, max_depth)}; $i++) {{ "
        "$proc = Get-CimInstance Win32_Process -Filter \"ProcessId=$p\" -ErrorAction SilentlyContinue; "
        "if (-not $proc) { break }; "
        "$p = [int]$proc.ParentProcessId; "
        "if ($p -le 0) { break }; "
        "$parent = Get-CimInstance Win32_Process -Filter \"ProcessId=$p\" -ErrorAction SilentlyContinue; "
        "if (-not $parent) { break }; "
        "$cmd = if ($parent.CommandLine) { $parent.CommandLine } else { $parent.Name }; "
        "if ($cmd) { $out += $cmd } "
        "}; $out -join \"`n\""
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode != 0:
            return ()
        return tuple(ln.strip() for ln in proc.stdout.splitlines() if ln.strip())
    except (OSError, subprocess.SubprocessError):
        return ()
