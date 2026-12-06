"""Global chained Git `pre-push` hook installer, `~/.coding-bot/hook.toml` I/O, and SSH checks."""

from __future__ import annotations

import os
import shlex
import socket
import stat
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Callable

from coding_bot.sessions.models import HookConfig
from coding_bot.sessions.transport import SshTransport

DEFAULT_HOOK_CONFIG_PATH = Path("~/.coding-bot/hook.toml")
DEFAULT_HOOKS_DIR = Path("~/.coding-bot/hooks")


def _toml_quote(val: str) -> str:
    escaped = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def load_hook_config(path: Path = DEFAULT_HOOK_CONFIG_PATH) -> HookConfig | None:
    """Load per-machine hook configuration from `~/.coding-bot/hook.toml`."""
    target = Path(path).expanduser()
    try:
        if not target.is_file():
            return None
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    except OSError:
        return None
    host_id = str(raw.get("host_id") or socket.gethostname()).strip()
    return HookConfig(
        host_id=host_id,
        ssh_target=str(raw.get("ssh_target") or "").strip(),
        report_mode=str(raw.get("report_mode") or "local").strip().lower(),
        local_db_path=Path(
            str(raw.get("local_db_path") or "~/.coding-bot/local-sessions.db")
        ).expanduser(),
        central_db_path=Path(
            str(raw.get("central_db_path") or "~/.coding-bot/state.db")
        ).expanduser(),
        bot_ssh_target=str(raw.get("bot_ssh_target") or "").strip(),
        bot_cli_cmd=str(raw.get("bot_cli_cmd") or "python3 -m coding_bot").strip(),
        default_client=str(raw.get("default_client") or "").strip(),
        timeout_sec=max(2, int(raw.get("timeout_sec") or 5)),
    )


def save_hook_config(cfg: HookConfig, path: Path = DEFAULT_HOOK_CONFIG_PATH) -> Path:
    """Persist `~/.coding-bot/hook.toml` with 0600 permissions."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# coding-bot per-machine Git hook & session ledger configuration",
        f"host_id = {_toml_quote(cfg.host_id)}",
        f"ssh_target = {_toml_quote(cfg.ssh_target)}",
        f"report_mode = {_toml_quote(cfg.report_mode)}",
        f"local_db_path = {_toml_quote(str(cfg.local_db_path))}",
        f"central_db_path = {_toml_quote(str(cfg.central_db_path))}",
        f"bot_ssh_target = {_toml_quote(cfg.bot_ssh_target)}",
        f"bot_cli_cmd = {_toml_quote(cfg.bot_cli_cmd)}",
        f"default_client = {_toml_quote(cfg.default_client)}",
        f"timeout_sec = {cfg.timeout_sec}",
        "",
    ]
    target.write_text("\n".join(lines), encoding="utf-8")
    os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
    return target


def verify_bidirectional_ssh(
    cfg: HookConfig,
    *,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[bool, bool, list[str]]:
    """Verify forward (edge -> bot host) and reverse (bot host -> edge) SSH connectivity.

    Returns `(forward_ok, reverse_ok, messages)`.
    """
    messages: list[str] = []
    if cfg.is_local_central:
        messages.append(f"Local central mode ({cfg.central_db_path}): SSH check not required.")
        return True, True, messages

    transport = SshTransport(
        cfg.bot_ssh_target,
        bot_cli_cmd=cfg.bot_cli_cmd,
        central_db_path=str(cfg.central_db_path),
        timeout_sec=cfg.timeout_sec,
        run_cmd=run_cmd,
    )
    fwd_ok, fwd_detail = transport.ping()
    if fwd_ok:
        messages.append(f"Forward SSH ({cfg.host_id} -> {cfg.bot_ssh_target}): OK ({fwd_detail})")
    else:
        messages.append(f"Forward SSH ({cfg.host_id} -> {cfg.bot_ssh_target}): FAILED ({fwd_detail})")
        return False, False, messages

    if not cfg.ssh_target:
        messages.append(
            "Reverse SSH skipped: --ssh-target not set (remote hosts cannot auto-attach back here)."
        )
        return True, False, messages

    rev_cmd = (
        f"ssh -o BatchMode=yes -o ConnectTimeout={cfg.timeout_sec} "
        f"{shlex.quote(cfg.ssh_target)} true"
    )
    try:
        proc = run_cmd(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                f"ConnectTimeout={cfg.timeout_sec}",
                cfg.bot_ssh_target,
                rev_cmd,
            ],
            capture_output=True,
            text=True,
            timeout=cfg.timeout_sec + 5,
            check=False,
        )
        rev_ok = proc.returncode == 0
        rev_detail = (proc.stderr or proc.stdout).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        rev_ok = False
        rev_detail = str(exc)

    if rev_ok:
        messages.append(f"Reverse SSH ({cfg.bot_ssh_target} -> {cfg.ssh_target}): OK")
    else:
        messages.append(
            f"Reverse SSH ({cfg.bot_ssh_target} -> {cfg.ssh_target}): FAILED ({rev_detail or 'unreachable'})"
        )
    return True, rev_ok, messages


def render_chained_pre_push_script(
    *,
    python_bin: str,
    repo_root: Path,
    hook_config_path: Path,
) -> str:
    """Render a POSIX `pre-push` hook that records push sessions AND chains to repo-local hooks."""
    py_q = shlex.quote(python_bin)
    root_q = shlex.quote(str(repo_root))
    cfg_q = shlex.quote(str(hook_config_path))
    return f"""#!/usr/bin/env sh
# Managed by coding-bot (`coding-bot session install-hook`).
# Records pushed branches & active CLI/IDE sessions locally + syncs to coding-bot,
# then chains to any repository-local `.git/hooks/pre-push` hook without overriding it.

REMOTE_NAME="$1"
REMOTE_URL="$2"
STDIN_DATA="$(cat)"

# 1. Best-effort session tracking (never blocks `git push` on error or offline state).
# Compatible with macOS, Linux, and Windows Git Bash (auto-selects `;` vs `:` PYTHONPATH sep).
if [ -n "$STDIN_DATA" ]; then
  PY_SEP=":"
  case "$(uname -s 2>/dev/null || true)" in
    MINGW*|MSYS*|CYGWIN*) PY_SEP=";" ;;
  esac
  if [ -n "${{PYTHONPATH:-}}" ]; then
    CB_PYTHONPATH={root_q}"$PY_SEP""$PYTHONPATH"
  else
    CB_PYTHONPATH={root_q}
  fi
  printf '%s\\n' "$STDIN_DATA" | PYTHONPATH="$CB_PYTHONPATH" {py_q} -m coding_bot \\
    session record \\
    --hook-config {cfg_q} \\
    --remote-name "$REMOTE_NAME" \\
    --remote-url "$REMOTE_URL" >/dev/null 2>&1 || true
fi

# 2. Chain to repository-local pre-push hook (preserves husky/pre-commit/custom guards).
GIT_DIR_PATH="$(git rev-parse --git-dir 2>/dev/null || true)"
if [ -n "$GIT_DIR_PATH" ]; then
  LOCAL_HOOK="$GIT_DIR_PATH/hooks/pre-push"
  SELF_PATH="$0"
  if [ -x "$LOCAL_HOOK" ] && [ "$LOCAL_HOOK" != "$SELF_PATH" ]; then
    printf '%s\\n' "$STDIN_DATA" | "$LOCAL_HOOK" "$REMOTE_NAME" "$REMOTE_URL"
    exit $?
  fi
fi

exit 0
"""


def install_global_pre_push_hook(
    *,
    hook_config_path: Path = DEFAULT_HOOK_CONFIG_PATH,
    hooks_dir: Path = DEFAULT_HOOKS_DIR,
    configure_git_global: bool = True,
    python_bin: str = "",
    repo_root: Path | None = None,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> Path:
    """Write `~/.coding-bot/hooks/pre-push` and optionally set `git config --global core.hooksPath`."""
    resolved_hooks_dir = Path(hooks_dir).expanduser()
    resolved_hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = resolved_hooks_dir / "pre-push"
    py = python_bin or sys.executable
    pkg_root = repo_root or Path(__file__).resolve().parent.parent.parent

    script = render_chained_pre_push_script(
        python_bin=py,
        repo_root=pkg_root,
        hook_config_path=Path(hook_config_path).expanduser(),
    )
    hook_path.write_text(script, encoding="utf-8")
    os.chmod(hook_path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)

    if configure_git_global:
        proc = run_cmd(
            ["git", "config", "--global", "core.hooksPath", str(resolved_hooks_dir)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to set git global core.hooksPath: {(proc.stderr or proc.stdout).strip()}"
            )
    return hook_path
