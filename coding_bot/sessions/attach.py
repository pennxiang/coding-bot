"""Worktree-safe local & cross-machine SSH session resume orchestrator."""

from __future__ import annotations

import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from coding_bot.sessions.adapters import get_session_adapter
from coding_bot.sessions.models import BranchSession, HookConfig, PreparedWorktree, TrackedBranch

DEFAULT_ATTACH_WORKTREES_DIR = Path("~/.coding-bot/attach-worktrees")


@dataclass(frozen=True)
class AttachPlan:
    """Resolved execution plan for `coding-bot attach` (either local exec or remote SSH)."""

    branch_record: TrackedBranch
    session: BranchSession
    is_remote: bool
    ssh_target: str
    target_cwd: Path
    is_isolated_worktree: bool
    shared_branches: tuple[str, ...]
    command: list[str] | None
    notes: tuple[str, ...] = ()


def _safe_slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text.strip()).strip("-") or "item"


def _git_output(
    repo_dir: Path,
    args: list[str],
    *,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[int, str]:
    try:
        proc = run_cmd(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        return proc.returncode, proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def prepare_safe_worktree(
    *,
    original_cwd: Path,
    repo_slug: str,
    branch: str,
    pr_number: int | None = None,
    worktrees_root: Path = DEFAULT_ATTACH_WORKTREES_DIR,
    force_worktree: bool = False,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> PreparedWorktree:
    """Avoid mutating an active repo directory if it has moved to another branch or is dirty.

    - If `original_cwd` is currently on `branch` and has a clean working tree (and not forced),
      reuse `original_cwd` directly.
    - Otherwise, create or reuse an isolated git worktree under `~/.coding-bot/attach-worktrees/`
      so ongoing work on another PR in `original_cwd` is never disturbed.
    """
    src = Path(original_cwd).expanduser()
    if not src.is_dir():
        return PreparedWorktree(
            target_cwd=src,
            is_isolated_worktree=False,
            branch=branch,
            note=f"Original directory not found locally: {src}",
        )

    rc_br, cur_branch = _git_output(src, ["branch", "--show-current"], run_cmd=run_cmd)
    rc_st, status_out = _git_output(src, ["status", "--porcelain"], run_cmd=run_cmd)
    is_clean = rc_st == 0 and not status_out

    if not force_worktree and rc_br == 0 and cur_branch == branch and is_clean:
        return PreparedWorktree(
            target_cwd=src.resolve(),
            is_isolated_worktree=False,
            branch=branch,
            note=f"Reusing clean working directory on branch '{branch}'.",
        )

    wt_root = Path(worktrees_root).expanduser()
    wt_root.mkdir(parents=True, exist_ok=True)
    suffix = f"pr-{pr_number}" if pr_number is not None else _safe_slug(branch)
    wt_name = f"{_safe_slug(repo_slug.rsplit('/', 1)[-1])}-{suffix}"
    wt_path = (wt_root / wt_name).resolve()

    reason = (
        f"main directory is on '{cur_branch or 'detached'}'"
        if cur_branch != branch
        else "main directory has uncommitted changes"
    )
    if force_worktree:
        reason = "isolated worktree requested"

    # Reuse existing isolated worktree if already attached to the same branch.
    if wt_path.is_dir() and (wt_path / ".git").exists():
        _git_output(wt_path, ["fetch", "origin", branch], run_cmd=run_cmd)
        return PreparedWorktree(
            target_cwd=wt_path,
            is_isolated_worktree=True,
            branch=branch,
            note=f"Reusing isolated worktree {wt_path} ({reason}).",
        )

    # Best-effort fetch so local or remote ref exists, then attach detached worktree on the branch.
    _git_output(src, ["fetch", "origin", branch], run_cmd=run_cmd)
    rc_local, _ = _git_output(src, ["rev-parse", "--verify", f"refs/heads/{branch}"], run_cmd=run_cmd)
    rc_remote, _ = _git_output(
        src, ["rev-parse", "--verify", f"refs/remotes/origin/{branch}"], run_cmd=run_cmd
    )

    if rc_local == 0 and cur_branch != branch:
        rc_add, _ = _git_output(src, ["worktree", "add", str(wt_path), branch], run_cmd=run_cmd)
    elif rc_remote == 0:
        rc_add, _ = _git_output(
            src,
            ["worktree", "add", "--detach", str(wt_path), f"origin/{branch}"],
            run_cmd=run_cmd,
        )
    elif rc_local == 0:
        rc_add, _ = _git_output(
            src,
            ["worktree", "add", "--detach", str(wt_path), f"refs/heads/{branch}"],
            run_cmd=run_cmd,
        )
    else:
        rc_add = 1

    if rc_add != 0:
        return PreparedWorktree(
            target_cwd=src.resolve(),
            is_isolated_worktree=False,
            branch=branch,
            note=f"Could not create isolated worktree for '{branch}'; staying in {src} (inspect git status first).",
        )

    return PreparedWorktree(
        target_cwd=wt_path,
        is_isolated_worktree=True,
        branch=branch,
        note=f"Created isolated worktree {wt_path} ({reason}; original dir untouched).",
    )


def build_attach_plan(
    *,
    branch_record: TrackedBranch,
    session: BranchSession,
    local_host_id: str,
    shared_branches: tuple[str, ...] = (),
    initial_prompt: str = "",
    force_worktree: bool = False,
    worktrees_root: Path = DEFAULT_ATTACH_WORKTREES_DIR,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> AttachPlan:
    """Prepare either a local resume plan or an SSH hop plan to the session's origin host."""
    is_remote = bool(
        session.host_id
        and local_host_id
        and session.host_id.strip().lower() != local_host_id.strip().lower()
    )
    notes: list[str] = []
    if len(shared_branches) > 1:
        notes.append(
            f"Session {session.session_id[:12]} is shared across multiple branches: {', '.join(shared_branches)}."
        )

    if is_remote:
        ssh_target = session.ssh_target or session.host_id
        # Delegate actual worktree creation + adapter preparation to `coding-bot session attach` on origin host.
        remote_cmd = [
            "ssh",
            "-t",
            ssh_target,
            (
                f"python3 -m coding_bot session attach {shlex.quote(branch_record.display_ref)} "
                f"--local-only"
                + (f" --session-id {shlex.quote(session.session_id)}" if session.session_id else "")
                + (" --worktree" if force_worktree else "")
                + (f" --prompt {shlex.quote(initial_prompt)}" if initial_prompt else "")
            ),
        ]
        notes.append(
            f"Session lives on remote host '{session.host_id}' ({ssh_target}); will hop via SSH."
        )
        return AttachPlan(
            branch_record=branch_record,
            session=session,
            is_remote=True,
            ssh_target=ssh_target,
            target_cwd=Path(session.cwd) if session.cwd else Path("."),
            is_isolated_worktree=False,
            shared_branches=shared_branches,
            command=remote_cmd,
            notes=tuple(notes),
        )

    prepared = prepare_safe_worktree(
        original_cwd=Path(session.cwd) if session.cwd else Path.cwd(),
        repo_slug=branch_record.repo_slug,
        branch=branch_record.branch,
        pr_number=branch_record.pr_number,
        worktrees_root=worktrees_root,
        force_worktree=force_worktree,
        run_cmd=run_cmd,
    )
    if prepared.note:
        notes.append(prepared.note)

    adapter = get_session_adapter(session.client_id)
    if adapter is None:
        notes.append(f"No SessionAdapter registered for '{session.client_id}'.")
        return AttachPlan(
            branch_record=branch_record,
            session=session,
            is_remote=False,
            ssh_target="",
            target_cwd=prepared.target_cwd,
            is_isolated_worktree=prepared.is_isolated_worktree,
            shared_branches=shared_branches,
            command=None,
            notes=tuple(notes),
        )

    shared_flag = len(shared_branches) > 1
    prep_notes = adapter.prepare_worktree(
        session,
        prepared.target_cwd,
        is_isolated_worktree=prepared.is_isolated_worktree,
        shared_across_branches=shared_flag,
    )
    notes.extend(prep_notes)

    prompt = initial_prompt
    if prepared.is_isolated_worktree and not prompt and session.client_id in ("agy-cli", "codex-cli"):
        prompt = (
            f"Switched to isolated worktree {prepared.target_cwd} on branch "
            f"{branch_record.branch} for {branch_record.display_ref}. "
            "Please apply any fixes in this worktree."
        )

    cmd = adapter.build_resume_command(
        session,
        prepared.target_cwd,
        is_isolated_worktree=prepared.is_isolated_worktree,
        shared_across_branches=shared_flag,
        initial_prompt=prompt,
    )
    if cmd is None:
        notes.append(
            f"Client '{session.client_id}' is non-CLI/non-resumable; open your IDE and search "
            f"session title: 「{session.session_name or branch_record.branch}」 in {prepared.target_cwd}."
        )
    return AttachPlan(
        branch_record=branch_record,
        session=session,
        is_remote=False,
        ssh_target="",
        target_cwd=prepared.target_cwd,
        is_isolated_worktree=prepared.is_isolated_worktree,
        shared_branches=shared_branches,
        command=cmd,
        notes=tuple(notes),
    )


def resolve_local_host_id(hook_cfg: HookConfig | None) -> str:
    if hook_cfg is not None and hook_cfg.host_id:
        return hook_cfg.host_id
    import socket

    return socket.gethostname()
